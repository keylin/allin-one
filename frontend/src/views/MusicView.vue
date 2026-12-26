<script setup>
import { ref, computed, watch, onMounted, onUnmounted, toRef } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { Music, Search, Heart, RefreshCw, SlidersHorizontal, X, Disc3, Plus, ListMusic, ArrowLeft, Radio, ExternalLink, CheckSquare, Trash2, Check } from 'lucide-vue-next'
import { listMusic, getMusicFacets, getMusicStats, markMusic, coverUrl, MUSIC_SORT_OPTIONS,
         listMusicPlaylists, getPlaylistSongs, createManualMusic, batchRemoveMusic, formatDuration } from '@/api/music'
import { useSyncRun } from '@/composables/useSyncRun'
import { useToast } from '@/composables/useToast'
import { useScrollLock } from '@/composables/useScrollLock'
import { formatTimeShort } from '@/utils/time'
import MusicDetailDrawer from '@/components/music-detail-drawer.vue'

const route = useRoute()
const router = useRouter()
const { success, error: showError } = useToast()
const { states: syncStates, run: runSync } = useSyncRun()

// ---- state ----
const loading = ref(false)
const loadingMore = ref(false)
const tracks = ref([])
const totalCount = ref(0)
const page = ref(1)
const pageSize = 60
const stats = ref(null)
const facets = ref(null)
const sentinelRef = ref(null)
let observer = null

const searchQuery = ref(route.query.q || '')
const filterArtist = ref(route.query.artist || '')
const filterAlbum = ref(route.query.album || '')
const filterGenre = ref(route.query.genre || '')
const filterDecade = ref(route.query.decade || '')
const filterTag = ref(route.query.tag || '')
const filterMinRating = ref(route.query.min_rating || '')
const filterScope = ref(route.query.scope || '')
const filterFavorited = ref(route.query.favorited === '1')
const sortBy = ref(route.query.sort || 'last_played')
const showFilters = ref(false)

// ---- 批量管理（D48 批量移除在库曲目，保留物理文件与收听历史）----
const selectMode = ref(false)
const selectedIds = ref(new Set())
const confirmBatchRemove = ref(false)
const batchRemoving = ref(false)

const selectedId = ref(null)
const drawerVisible = ref(false)
const busyId = ref(null)
let searchTimer = null

// ---- 页签：曲目 / 歌单（D48 只读视图）----
const activeTab = ref(route.query.tab === 'playlists' ? 'playlists' : 'tracks')
const playlists = ref([])
const playlistsLoading = ref(false)
const selectedPlaylist = ref(null)
const playlistSongs = ref([])
const playlistSongsLoading = ref(false)

// ---- 手工添加（D48 记录层）----
const addVisible = ref(false)
const addDraft = ref({ title: '', artist: '', album: '', year: null, genre: '' })
const savingAdd = ref(false)
useScrollLock(toRef(addVisible))

async function fetchPlaylists() {
  playlistsLoading.value = true
  try {
    const res = await listMusicPlaylists()
    if (res.code === 0) playlists.value = res.data
    else showError(res.message || '歌单拉取失败')
  } catch {
    showError('歌单拉取失败（Songloft 不可达？）')
  } finally {
    playlistsLoading.value = false
  }
}

async function openPlaylist(p) {
  selectedPlaylist.value = p
  playlistSongs.value = []
  playlistSongsLoading.value = true
  try {
    const res = await getPlaylistSongs(p.id)
    if (res.code === 0) playlistSongs.value = res.data
  } finally {
    playlistSongsLoading.value = false
  }
}

function switchTab(t) {
  activeTab.value = t
  selectedPlaylist.value = null
  if (t !== 'tracks') exitSelectMode()
  syncQueryParams()
  if (t === 'playlists' && !playlists.value.length) fetchPlaylists()
}

function canBatchSelect(track) {
  return track.in_library && track.source !== 'manual'
}

function toggleSelectMode() {
  if (selectMode.value) exitSelectMode()
  else {
    selectMode.value = true
    selectedIds.value = new Set()
    confirmBatchRemove.value = false
  }
}

function exitSelectMode() {
  selectMode.value = false
  selectedIds.value = new Set()
  confirmBatchRemove.value = false
}

function toggleSelectTrack(track) {
  if (!canBatchSelect(track)) return
  const next = new Set(selectedIds.value)
  if (next.has(track.content_id)) next.delete(track.content_id)
  else next.add(track.content_id)
  selectedIds.value = next
  confirmBatchRemove.value = false
}

function selectAllVisibleInLibrary() {
  const next = new Set(selectedIds.value)
  for (const t of tracks.value) {
    if (canBatchSelect(t)) next.add(t.content_id)
  }
  selectedIds.value = next
}

async function doBatchRemove() {
  if (batchRemoving.value || !selectedIds.value.size) return
  batchRemoving.value = true
  try {
    const res = await batchRemoveMusic([...selectedIds.value])
    if (res.code === 0) {
      success(`已从曲库移除 ${res.data?.removed ?? selectedIds.value.size} 首（物理文件与历史保留）`)
      exitSelectMode()
      reloadList()
      fetchMeta()
    } else {
      showError(res.message || '批量移除失败')
    }
  } catch {
    showError('批量移除失败（Songloft 不可达？）')
  } finally {
    batchRemoving.value = false
  }
}

async function submitManual() {
  if (savingAdd.value || !addDraft.value.title.trim()) return
  savingAdd.value = true
  try {
    const payload = { ...addDraft.value }
    if (payload.year === '' || payload.year == null) delete payload.year
    else payload.year = Number(payload.year)
    const res = await createManualMusic(payload)
    if (res.code === 0) {
      success('已添加手工记录')
      addVisible.value = false
      addDraft.value = { title: '', artist: '', album: '', year: null, genre: '' }
      reloadList()
      fetchMeta()
    } else showError(res.message || '添加失败')
  } finally {
    savingAdd.value = false
  }
}

const hasMore = computed(() => tracks.value.length < totalCount.value)
const activeFilterCount = computed(() =>
  [filterArtist.value, filterAlbum.value, filterGenre.value, filterDecade.value,
   filterTag.value, filterMinRating.value, filterScope.value].filter(Boolean).length
  + (filterFavorited.value ? 1 : 0),
)
const syncState = computed(() => syncStates.value['sync.songloft'])

function buildParams() {
  const params = { page: page.value, page_size: pageSize, sort: sortBy.value }
  if (searchQuery.value.trim()) params.q = searchQuery.value.trim()
  if (filterArtist.value) params.artist = filterArtist.value
  if (filterAlbum.value) params.album = filterAlbum.value
  if (filterGenre.value) params.genre = filterGenre.value
  if (filterDecade.value) params.decade = Number(filterDecade.value)
  if (filterTag.value) params.tag = filterTag.value
  if (filterMinRating.value) params.min_rating = Number(filterMinRating.value)
  if (filterScope.value) params.scope = filterScope.value
  if (filterFavorited.value) params.favorited = true
  return params
}

// 请求代际：筛选/排序变更（reloadList）使在途的追加请求作废，
// 防止旧排序的 page N 响应晚到后拼进新列表（重复/串页）
let reqGen = 0

async function fetchTracks(append = false) {
  const gen = reqGen
  if (append) loadingMore.value = true
  else loading.value = true
  try {
    const res = await listMusic(buildParams())
    if (gen !== reqGen) return
    if (res.code === 0) {
      tracks.value = append ? [...tracks.value, ...res.data] : res.data
      totalCount.value = res.total
    }
  } finally {
    if (gen === reqGen) {
      loading.value = false
      loadingMore.value = false
    }
  }
}

async function fetchMeta() {
  try {
    const [s, f] = await Promise.all([getMusicStats(), getMusicFacets()])
    if (s.code === 0) stats.value = s.data
    if (f.code === 0) facets.value = f.data
  } catch { /* ignore */ }
}

function reloadList() {
  page.value = 1
  reqGen += 1
  fetchTracks(false)
}

function syncQueryParams() {
  const query = {}
  if (activeTab.value === 'playlists') query.tab = 'playlists'
  if (searchQuery.value.trim()) query.q = searchQuery.value.trim()
  if (filterArtist.value) query.artist = filterArtist.value
  if (filterAlbum.value) query.album = filterAlbum.value
  if (filterGenre.value) query.genre = filterGenre.value
  if (filterDecade.value) query.decade = filterDecade.value
  if (filterTag.value) query.tag = filterTag.value
  if (filterMinRating.value) query.min_rating = filterMinRating.value
  if (filterScope.value) query.scope = filterScope.value
  if (filterFavorited.value) query.favorited = '1'
  if (sortBy.value !== 'last_played') query.sort = sortBy.value
  router.replace({ query }).catch(() => {})
}

function onSearchInput() {
  clearTimeout(searchTimer)
  searchTimer = setTimeout(() => { syncQueryParams(); reloadList() }, 350)
}

watch([filterArtist, filterAlbum, filterGenre, filterDecade, filterTag, filterMinRating, filterScope, filterFavorited, sortBy], () => {
  syncQueryParams()
  reloadList()
})

function clearFilters() {
  filterArtist.value = ''
  filterAlbum.value = ''
  filterGenre.value = ''
  filterDecade.value = ''
  filterTag.value = ''
  filterMinRating.value = ''
  filterScope.value = ''
  filterFavorited.value = false
}

function openDetail(track) {
  if (!track?.content_id) return
  if (selectMode.value && activeTab.value === 'tracks') {
    toggleSelectTrack(track)
    return
  }
  selectedId.value = track.content_id
  drawerVisible.value = true
}

async function quickFavorite(track) {
  if (busyId.value) return
  busyId.value = track.content_id
  const next = !track.favorited_at
  try {
    const res = await markMusic(track.content_id, { favorite: next })
    if (res.code === 0) {
      track.favorited_at = next ? new Date().toISOString() : null
      const synced = track.in_library && track.source !== 'manual'
      success(next ? (synced ? '已收藏并同步 Songloft' : '已收藏') : (synced ? '已取消收藏并同步 Songloft' : '已取消收藏'))
      if (filterFavorited.value && !next) reloadList()
      fetchMeta()
    } else {
      showError(res.message || '操作失败')
    }
  } catch {
    showError('操作失败（Songloft 不可达？）')
  } finally {
    busyId.value = null
  }
}

function onDrawerUpdated() {
  fetchTracks(false)
  fetchMeta()
  if (activeTab.value === 'playlists' && selectedPlaylist.value) {
    openPlaylist(selectedPlaylist.value)
  }
}

function syncSongloft() {
  runSync('sync.songloft', {}, {
    onSuccess: (summary) => {
      success(summary ? `同步完成：${summary}` : '同步完成')
      reloadList()
      fetchMeta()
    },
    onError: (msg) => showError(msg || '同步失败'),
  })
}

function loadMore() {
  if (!hasMore.value || loading.value || loadingMore.value) return
  page.value += 1
  fetchTracks(true)
}

// 无限滚动：sentinel 进入视口 400px 内即加载下一页（与 FilmsView 同款形态：
// observer 在 sentinelRef watch 里创建；应用布局 .main-content overflow:hidden，
// 滚动发生在下方 flex-1 overflow-y-auto 容器内，observer 默认 root 仍有效）
watch(sentinelRef, (el) => {
  if (observer) { observer.disconnect(); observer = null }
  if (el && 'IntersectionObserver' in window) {
    observer = new IntersectionObserver((entries) => {
      if (entries[0].isIntersecting) loadMore()
    }, { rootMargin: '400px' })
    observer.observe(el)
  }
})

onMounted(() => {
  fetchTracks()
  fetchMeta()
})

onUnmounted(() => {
  if (observer) observer.disconnect()
  clearTimeout(searchTimer)
})
</script>

<template>
  <!-- 应用布局约定：.main-content overflow:hidden，视图自建 h-full + 内部滚动容器（同 FilmsView/EbookView） -->
  <div class="flex flex-col h-full">
    <!-- 头部（不随内容滚动） -->
    <div class="shrink-0 px-4 sm:px-6 lg:px-8 pt-4 pb-3 space-y-3 bg-white/95 backdrop-blur-sm border-b border-gray-100 z-10">
      <div class="flex flex-wrap items-center gap-3">
        <div class="flex items-center gap-2.5 mr-auto">
          <div class="w-9 h-9 rounded-xl bg-indigo-50 flex items-center justify-center">
            <Music class="w-5 h-5 text-indigo-600" />
          </div>
          <div>
            <h1 class="text-lg font-bold tracking-tight text-gray-900 leading-tight">音乐库</h1>
            <p v-if="stats" class="text-xs text-gray-500">
              {{ stats.tracks_total }} 首 · 播放事件 {{ stats.played_events }} · 收藏 {{ stats.favorited }}
            </p>
          </div>
        </div>
        <a
          v-if="stats?.songloft_base_url"
          :href="stats.songloft_base_url"
          target="_blank"
          rel="noopener"
          class="inline-flex items-center gap-1.5 px-3 py-2 text-sm font-medium rounded-xl border border-gray-200 bg-white text-gray-600 hover:bg-gray-50 active:scale-[0.98] transition-all duration-200"
          title="打开 Songloft Web 页面"
        >
          Songloft <ExternalLink class="w-3.5 h-3.5" />
        </a>
        <button
          v-if="activeTab === 'tracks'"
          class="inline-flex items-center gap-1.5 px-3 py-2 text-sm font-medium rounded-xl border transition-all duration-200"
          :class="selectMode ? 'border-indigo-200 bg-indigo-50 text-indigo-700' : 'border-gray-200 bg-white text-gray-700 hover:bg-gray-50'"
          @click="toggleSelectMode"
        >
          <CheckSquare class="w-4 h-4" /> {{ selectMode ? '退出批量' : '批量管理' }}
        </button>
        <button
          class="inline-flex items-center gap-1.5 px-3 py-2 text-sm font-medium rounded-xl border border-gray-200 bg-white text-gray-700 hover:bg-gray-50 active:scale-[0.98] transition-all duration-200"
          @click="addVisible = true"
        >
          <Plus class="w-4 h-4" /> 添加
        </button>
        <button
          class="inline-flex items-center gap-1.5 px-3 py-2 text-sm font-medium rounded-xl border border-gray-200 bg-white text-gray-700 hover:bg-gray-50 active:scale-[0.98] transition-all duration-200 disabled:opacity-50"
          :disabled="!!syncState"
          @click="syncSongloft"
        >
          <RefreshCw class="w-4 h-4" :class="syncState ? 'animate-spin' : ''" />
          {{ syncState ? (syncState.message || '同步中...') : '同步 Songloft' }}
        </button>
      </div>

      <!-- 页签 -->
      <div class="flex items-center gap-1.5">
        <button
          class="inline-flex items-center gap-1.5 px-3 py-1.5 text-sm rounded-full border transition-all duration-200"
          :class="activeTab === 'tracks' ? 'border-indigo-200 bg-indigo-50 text-indigo-700 font-medium' : 'border-gray-200 bg-white text-gray-600 hover:bg-gray-50'"
          @click="switchTab('tracks')"
        ><Music class="w-3.5 h-3.5" /> 曲目</button>
        <button
          class="inline-flex items-center gap-1.5 px-3 py-1.5 text-sm rounded-full border transition-all duration-200"
          :class="activeTab === 'playlists' ? 'border-indigo-200 bg-indigo-50 text-indigo-700 font-medium' : 'border-gray-200 bg-white text-gray-600 hover:bg-gray-50'"
          @click="switchTab('playlists')"
        ><ListMusic class="w-3.5 h-3.5" /> 歌单</button>
      </div>

      <div v-if="activeTab === 'tracks'" class="flex flex-wrap items-center gap-2">
        <div class="relative flex-1 min-w-[180px]">
          <Search class="absolute left-3 top-1/2 -translate-y-1/2 w-4 h-4 text-gray-400" />
          <input
            v-model="searchQuery"
            type="search"
            placeholder="搜索曲目 / 艺人 / 专辑..."
            class="w-full pl-9 pr-3 py-2 text-sm rounded-xl border border-gray-200 bg-white placeholder-gray-400 focus:outline-none focus:ring-2 focus:ring-indigo-100 focus:border-indigo-300 transition-all duration-200"
            @input="onSearchInput"
          />
        </div>
        <button
          class="inline-flex items-center gap-1.5 px-3 py-2 text-sm rounded-xl border transition-all duration-200"
          :class="showFilters || activeFilterCount ? 'border-indigo-200 bg-indigo-50 text-indigo-700' : 'border-gray-200 bg-white text-gray-600 hover:bg-gray-50'"
          @click="showFilters = !showFilters"
        >
          <SlidersHorizontal class="w-4 h-4" />
          筛选<span v-if="activeFilterCount" class="ml-0.5 text-xs font-semibold">{{ activeFilterCount }}</span>
        </button>
        <select
          v-model="sortBy"
          class="px-3 py-2 text-sm rounded-xl border border-gray-200 bg-white text-gray-700 focus:outline-none focus:ring-2 focus:ring-indigo-100"
        >
          <option v-for="o in MUSIC_SORT_OPTIONS" :key="o.value" :value="o.value">{{ o.label }}</option>
        </select>
      </div>

      <!-- 批量移除操作栏 -->
      <div v-if="selectMode && activeTab === 'tracks'" class="flex flex-wrap items-center gap-2 px-3.5 py-2.5 rounded-xl border border-indigo-100 bg-indigo-50/50 text-xs">
        <span class="font-medium text-indigo-800">已选 {{ selectedIds.size }} 首（仅在库同步曲目可批量从 Songloft 移除）</span>
        <button class="px-2.5 py-1 rounded-lg bg-white border border-gray-200 text-gray-600 hover:bg-gray-50 transition-colors" @click="selectAllVisibleInLibrary">全选本页在库</button>
        <button v-if="selectedIds.size" class="px-2.5 py-1 rounded-lg bg-white border border-gray-200 text-gray-600 hover:bg-gray-50 transition-colors" @click="selectedIds = new Set()">清空</button>
        <div class="ml-auto flex items-center gap-2">
          <template v-if="!confirmBatchRemove">
            <button
              class="inline-flex items-center gap-1 px-3 py-1 rounded-lg bg-rose-600 text-white hover:bg-rose-700 transition-colors disabled:opacity-40"
              :disabled="!selectedIds.size"
              @click="confirmBatchRemove = true"
            ><Trash2 class="w-3.5 h-3.5" /> 从曲库移除</button>
          </template>
          <template v-else>
            <span class="text-rose-600">确认移除 {{ selectedIds.size }} 首？（保留物理文件与历史）</span>
            <button class="px-2.5 py-1 rounded-lg bg-rose-600 text-white hover:bg-rose-700 disabled:opacity-50" :disabled="batchRemoving" @click="doBatchRemove">{{ batchRemoving ? '移除中...' : '确认' }}</button>
            <button class="px-2.5 py-1 rounded-lg bg-white border border-gray-200 text-gray-600 hover:bg-gray-50" @click="confirmBatchRemove = false">取消</button>
          </template>
        </div>
      </div>
    </div>

    <!-- 滚动区（视图自建滚动容器，应用布局 .main-content overflow:hidden；展开的筛选面板放滚动区内避免小屏挤压列表可视区） -->
    <div class="flex-1 min-h-0 overflow-y-auto">
      <div class="max-w-7xl mx-auto px-4 sm:px-6 lg:px-8 py-4">
        <template v-if="activeTab === 'tracks'">
        <div v-if="showFilters" class="mb-4 p-3.5 rounded-2xl border border-gray-100 bg-gray-50/50 space-y-2.5">
          <div class="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-4 gap-2.5">
            <label class="block">
              <span class="text-xs font-medium text-gray-500 mb-1 block">艺人</span>
              <select v-model="filterArtist" class="w-full px-2.5 py-1.5 text-xs sm:text-sm rounded-xl border border-gray-200 bg-white focus:outline-none focus:ring-2 focus:ring-indigo-100">
                <option value="">全部</option>
                <option v-for="a in facets?.artists || []" :key="a.value" :value="a.value">{{ a.value }} ({{ a.count }})</option>
              </select>
            </label>
            <label class="block">
              <span class="text-xs font-medium text-gray-500 mb-1 block">专辑</span>
              <select v-model="filterAlbum" class="w-full px-2.5 py-1.5 text-xs sm:text-sm rounded-xl border border-gray-200 bg-white focus:outline-none focus:ring-2 focus:ring-indigo-100">
                <option value="">全部</option>
                <option v-for="a in facets?.albums || []" :key="a.value" :value="a.value">{{ a.value }} ({{ a.count }})</option>
              </select>
            </label>
            <label class="block">
              <span class="text-xs font-medium text-gray-500 mb-1 block">风格</span>
              <select v-model="filterGenre" class="w-full px-2.5 py-1.5 text-xs sm:text-sm rounded-xl border border-gray-200 bg-white focus:outline-none focus:ring-2 focus:ring-indigo-100">
                <option value="">全部</option>
                <option v-for="g in facets?.genres || []" :key="g.value" :value="g.value">{{ g.value }} ({{ g.count }})</option>
              </select>
            </label>
            <label class="block">
              <span class="text-xs font-medium text-gray-500 mb-1 block">年代</span>
              <select v-model="filterDecade" class="w-full px-2.5 py-1.5 text-xs sm:text-sm rounded-xl border border-gray-200 bg-white focus:outline-none focus:ring-2 focus:ring-indigo-100">
                <option value="">全部</option>
                <option v-for="d in facets?.decades || []" :key="d.value" :value="String(d.value)">{{ d.value }}s ({{ d.count }})</option>
              </select>
            </label>
            <label class="block">
              <span class="text-xs font-medium text-gray-500 mb-1 block">我的标签</span>
              <select v-model="filterTag" class="w-full px-2.5 py-1.5 text-xs sm:text-sm rounded-xl border border-gray-200 bg-white focus:outline-none focus:ring-2 focus:ring-indigo-100">
                <option value="">全部</option>
                <option v-for="t in facets?.tags || []" :key="t.value" :value="t.value">{{ t.value }} ({{ t.count }})</option>
              </select>
            </label>
            <label class="block">
              <span class="text-xs font-medium text-gray-500 mb-1 block">最低评分</span>
              <select v-model="filterMinRating" class="w-full px-2.5 py-1.5 text-xs sm:text-sm rounded-xl border border-gray-200 bg-white focus:outline-none focus:ring-2 focus:ring-indigo-100">
                <option value="">不限</option>
                <option value="1">已评分 ({{ facets?.counts?.rated ?? 0 }})</option>
                <option value="6">≥ 3 星</option>
                <option value="8">≥ 4 星</option>
                <option value="9">≥ 4.5 星</option>
              </select>
            </label>
            <label class="block">
              <span class="text-xs font-medium text-gray-500 mb-1 block">库状态 / 来源</span>
              <select v-model="filterScope" class="w-full px-2.5 py-1.5 text-xs sm:text-sm rounded-xl border border-gray-200 bg-white focus:outline-none focus:ring-2 focus:ring-indigo-100">
                <option value="">全部</option>
                <option value="in_library">在库 ({{ facets?.counts?.in_library ?? 0 }})</option>
                <option value="removed">已不在库 ({{ facets?.counts?.removed ?? 0 }})</option>
                <option value="manual">手工记录 ({{ facets?.counts?.manual ?? 0 }})</option>
              </select>
            </label>
          </div>
          <div class="flex items-center gap-2">
            <button
              class="inline-flex items-center gap-1.5 px-3 py-1.5 text-xs font-medium rounded-full border transition-all duration-200"
              :class="filterFavorited ? 'border-rose-200 bg-rose-50 text-rose-700' : 'border-gray-200 bg-white text-gray-600 hover:bg-gray-50'"
              @click="filterFavorited = !filterFavorited"
            >
              <Heart class="w-3.5 h-3.5" :class="filterFavorited ? 'fill-rose-500 text-rose-500' : ''" />
              只看收藏
            </button>
            <button
              v-if="activeFilterCount"
              class="inline-flex items-center gap-1 px-2.5 py-1.5 text-xs text-gray-500 hover:text-gray-700 transition-colors"
              @click="clearFilters"
            >
              <X class="w-3.5 h-3.5" /> 清空筛选
            </button>
          </div>
        </div>
        <p class="text-xs text-gray-400 mb-3">
          共 {{ totalCount }} 首<span v-if="activeFilterCount || searchQuery.trim()">（已筛选）</span>
        </p>

        <div v-if="loading" class="py-20 text-center text-sm text-gray-400">加载中...</div>
        <div v-else-if="!tracks.length" class="py-20 text-center">
          <Disc3 class="w-10 h-10 text-gray-300 mx-auto mb-3" />
          <p class="text-sm text-gray-400">暂无曲目，先同步 Songloft</p>
        </div>
        <div v-else class="grid grid-cols-2 sm:grid-cols-3 md:grid-cols-4 lg:grid-cols-5 xl:grid-cols-6 gap-3 md:gap-4">
          <div
            v-for="t in tracks"
            :key="t.content_id"
            class="group cursor-pointer rounded-2xl border bg-white p-2.5 shadow-sm hover:shadow-lg active:scale-[0.98] transition-all duration-200"
            :class="[
              selectMode && selectedIds.has(t.content_id) ? 'border-indigo-400 ring-2 ring-indigo-100' : 'border-gray-100 hover:border-gray-200',
              selectMode && !canBatchSelect(t) ? 'opacity-50 cursor-not-allowed' : '',
            ]"
            @click="openDetail(t)"
          >
            <div class="relative aspect-square rounded-xl overflow-hidden bg-gray-100 mb-2">
              <img
                v-if="t.cover_asset_id"
                :src="coverUrl(t.cover_asset_id)"
                :alt="t.album || t.title"
                loading="lazy"
                class="w-full h-full object-cover"
              />
              <div v-else class="w-full h-full flex items-center justify-center">
                <Music class="w-8 h-8 text-gray-300" />
              </div>
              <div
                v-if="selectMode && canBatchSelect(t)"
                class="absolute top-1.5 left-1.5 w-6 h-6 rounded-lg flex items-center justify-center shadow-sm transition-colors"
                :class="selectedIds.has(t.content_id) ? 'bg-indigo-600 text-white' : 'bg-white/90 text-gray-400 border border-gray-200'"
              >
                <Check v-if="selectedIds.has(t.content_id)" class="w-3.5 h-3.5" />
              </div>
              <button
                v-if="!selectMode"
                class="absolute top-1.5 right-1.5 w-7 h-7 rounded-full bg-white/85 backdrop-blur flex items-center justify-center shadow-sm opacity-0 group-hover:opacity-100 focus:opacity-100 transition-opacity duration-200"
                :class="t.favorited_at ? '!opacity-100' : ''"
                :disabled="busyId === t.content_id"
                :title="t.favorited_at ? '取消收藏' : '收藏'"
                @click.stop="quickFavorite(t)"
              >
                <Heart class="w-4 h-4" :class="t.favorited_at ? 'fill-rose-500 text-rose-500' : 'text-gray-500'" />
              </button>
              <span
                v-if="t.source === 'manual'"
                class="absolute bottom-1.5 left-1.5 px-1.5 py-0.5 text-[10px] rounded-md bg-violet-600/80 text-white"
              >手工</span>
              <span
                v-else-if="!t.in_library"
                class="absolute bottom-1.5 left-1.5 px-1.5 py-0.5 text-[10px] rounded-md bg-slate-800/70 text-white"
              >已不在库</span>
              <span
                v-if="t.rating"
                class="absolute bottom-1.5 right-1.5 px-1.5 py-0.5 text-[10px] font-medium rounded-md bg-amber-500/85 text-white tabular-nums"
              >★ {{ (t.rating / 2).toFixed(1).replace('.0', '') }}</span>
            </div>
            <p class="text-sm font-medium text-gray-900 truncate leading-snug">{{ t.title }}</p>
            <p class="text-xs text-gray-500 truncate mt-0.5">{{ t.artist || '未知艺人' }}</p>
            <div class="flex items-center justify-between mt-1.5 text-[11px] text-gray-400">
              <span class="truncate">{{ t.album }}</span>
              <span v-if="t.play_count" class="shrink-0 ml-1 tabular-nums">▶ {{ t.play_count }}</span>
            </div>
            <p v-if="t.last_played_at" class="text-[11px] text-gray-400 mt-0.5">{{ formatTimeShort(t.last_played_at) }}</p>
          </div>
        </div>

        <!-- infinite scroll sentinel + 手动兜底（同 FilmsView） -->
        <div ref="sentinelRef" class="h-1" />
        <div v-if="hasMore" class="flex justify-center py-6">
          <button
            class="px-4 py-1.5 text-xs text-gray-500 bg-gray-50 hover:bg-gray-100 rounded-lg transition-all disabled:opacity-50"
            :disabled="loadingMore"
            @click="loadMore"
          >{{ loadingMore ? '加载中...' : `加载更多（${tracks.length}/${totalCount}）` }}</button>
        </div>
        <p v-else-if="tracks.length > pageSize" class="text-center text-[11px] text-gray-300 py-6">已加载全部</p>
        </template>

        <!-- 歌单页签（D48 只读视图；完整管理用 Songloft 自带页面） -->
        <div v-else>
          <div v-if="selectedPlaylist">
            <div class="flex flex-wrap items-center justify-between gap-2 mb-3">
              <button
                class="inline-flex items-center gap-1.5 px-3 py-1.5 text-sm text-gray-600 hover:bg-gray-50 rounded-lg transition-colors"
                @click="selectedPlaylist = null"
              ><ArrowLeft class="w-4 h-4" /> 返回歌单列表</button>
              <a
                v-if="selectedPlaylist.songloft_url"
                :href="selectedPlaylist.songloft_url"
                target="_blank"
                rel="noopener"
                class="inline-flex items-center gap-1 px-3 py-1.5 text-xs font-medium text-indigo-600 bg-indigo-50 hover:bg-indigo-100 rounded-lg transition-colors"
              >在 Songloft 打开 <ExternalLink class="w-3.5 h-3.5" /></a>
            </div>
            <h2 class="text-base font-bold text-gray-900">{{ selectedPlaylist.name }}</h2>
            <p v-if="selectedPlaylist.description" class="text-xs text-gray-500 mt-1 mb-3 whitespace-pre-wrap">{{ selectedPlaylist.description }}</p>
            <div v-if="playlistSongsLoading" class="py-12 text-center text-sm text-gray-400">加载中...</div>
            <div v-else class="space-y-1 mt-3">
              <div
                v-for="(s, i) in playlistSongs"
                :key="s.id"
                class="flex items-center gap-3 px-3 py-2 rounded-xl bg-white border border-gray-100 transition-colors"
                :class="s.content_id ? 'cursor-pointer hover:border-indigo-200 hover:bg-indigo-50/20' : ''"
                @click="s.content_id && openDetail(s)"
              >
                <span class="text-xs text-gray-300 tabular-nums w-6 text-right shrink-0">{{ i + 1 }}</span>
                <div class="w-9 h-9 rounded-lg overflow-hidden bg-gray-100 shrink-0 flex items-center justify-center">
                  <img v-if="s.cover_asset_id" :src="coverUrl(s.cover_asset_id)" :alt="s.title" loading="lazy" class="w-full h-full object-cover" />
                  <Music v-else class="w-4 h-4 text-gray-300" />
                </div>
                <div class="min-w-0 flex-1">
                  <p class="text-sm text-gray-900 truncate">{{ s.title }}</p>
                  <p class="text-xs text-gray-500 truncate">{{ s.artist }}<span v-if="s.album"> · {{ s.album }}</span></p>
                </div>
                <Heart v-if="s.favorited_at" class="w-3.5 h-3.5 fill-rose-500 text-rose-500 shrink-0" />
                <span v-if="s.rating" class="text-xs text-amber-500 font-medium tabular-nums shrink-0">★ {{ (s.rating / 2).toFixed(1).replace('.0', '') }}</span>
                <span class="text-xs text-gray-400 tabular-nums shrink-0">{{ formatDuration(s.duration) }}</span>
              </div>
              <p v-if="!playlistSongs.length" class="py-8 text-center text-sm text-gray-400">歌单为空</p>
            </div>
          </div>
          <div v-else>
            <p class="text-xs text-gray-400 mb-3">歌单为只读视图，创建/编辑/排序请用 Songloft 页面；推荐歌单由 Phase 2 自动维护</p>
            <div v-if="playlistsLoading" class="py-12 text-center text-sm text-gray-400">加载中...</div>
            <div v-else class="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-3">
              <div
                v-for="p in playlists"
                :key="p.id"
                class="cursor-pointer rounded-2xl border border-gray-100 bg-white p-4 shadow-sm hover:shadow-lg hover:border-gray-200 active:scale-[0.98] transition-all duration-200"
                @click="openPlaylist(p)"
              >
                <div class="flex items-center gap-2">
                  <Radio v-if="p.type === 'radio'" class="w-4 h-4 text-amber-500 shrink-0" />
                  <ListMusic v-else class="w-4 h-4 text-indigo-500 shrink-0" />
                  <p class="text-sm font-medium text-gray-900 truncate">{{ p.name }}</p>
                  <span v-if="p.type === 'radio'" class="shrink-0 px-1.5 py-0.5 text-[10px] rounded-md bg-amber-50 text-amber-700">电台</span>
                </div>
                <p v-if="p.description" class="text-xs text-gray-500 mt-1.5 line-clamp-2">{{ p.description }}</p>
                <p v-if="p.song_count != null" class="text-[11px] text-gray-400 mt-1.5">{{ p.song_count }} 首</p>
              </div>
            </div>
          </div>
        </div>
      </div>
    </div>

    <!-- 手工添加弹窗（D48 记录层） -->
    <Teleport to="body">
      <Transition enter-active-class="transition-opacity duration-200" enter-from-class="opacity-0" leave-active-class="transition-opacity duration-150" leave-to-class="opacity-0">
        <div v-if="addVisible" class="fixed inset-0 z-50 bg-slate-900/30 backdrop-blur-[2px] flex items-center justify-center p-4" @click.self="addVisible = false">
          <div class="w-full max-w-md bg-white rounded-2xl shadow-2xl p-5 space-y-3">
            <div class="flex items-center justify-between">
              <h2 class="text-base font-bold text-gray-900">添加手工记录</h2>
              <button class="p-1.5 text-gray-400 hover:text-gray-600 hover:bg-gray-100 rounded-lg transition-all" @click="addVisible = false"><X class="w-4 h-4" /></button>
            </div>
            <p class="text-xs text-gray-400">记录盘上没有的音乐（在别处听过的）。不进 Songloft，不可播放。</p>
            <label class="block">
              <span class="text-xs text-gray-500 mb-0.5 block">标题 *</span>
              <input v-model="addDraft.title" class="w-full px-3 py-2 text-sm rounded-xl border border-gray-200 focus:outline-none focus:ring-2 focus:ring-indigo-100 focus:border-indigo-300" />
            </label>
            <div class="grid grid-cols-2 gap-2.5">
              <label class="block">
                <span class="text-xs text-gray-500 mb-0.5 block">艺人</span>
                <input v-model="addDraft.artist" class="w-full px-3 py-2 text-sm rounded-xl border border-gray-200 focus:outline-none focus:ring-2 focus:ring-indigo-100" />
              </label>
              <label class="block">
                <span class="text-xs text-gray-500 mb-0.5 block">专辑</span>
                <input v-model="addDraft.album" class="w-full px-3 py-2 text-sm rounded-xl border border-gray-200 focus:outline-none focus:ring-2 focus:ring-indigo-100" />
              </label>
              <label class="block">
                <span class="text-xs text-gray-500 mb-0.5 block">年份</span>
                <input v-model="addDraft.year" type="number" class="w-full px-3 py-2 text-sm rounded-xl border border-gray-200 focus:outline-none focus:ring-2 focus:ring-indigo-100" />
              </label>
              <label class="block">
                <span class="text-xs text-gray-500 mb-0.5 block">风格</span>
                <input v-model="addDraft.genre" class="w-full px-3 py-2 text-sm rounded-xl border border-gray-200 focus:outline-none focus:ring-2 focus:ring-indigo-100" />
              </label>
            </div>
            <div class="flex justify-end gap-2 pt-1">
              <button class="px-4 py-2 text-sm rounded-xl border border-gray-200 text-gray-600 hover:bg-gray-50 transition-all" @click="addVisible = false">取消</button>
              <button
                class="px-4 py-2 text-sm font-medium rounded-xl bg-indigo-600 text-white hover:bg-indigo-700 active:scale-95 transition-all disabled:opacity-50"
                :disabled="savingAdd || !addDraft.title.trim()"
                @click="submitManual"
              >{{ savingAdd ? '添加中...' : '添加' }}</button>
            </div>
          </div>
        </div>
      </Transition>
    </Teleport>

    <MusicDetailDrawer
      :visible="drawerVisible"
      :content-id="selectedId"
      @close="drawerVisible = false"
      @updated="onDrawerUpdated"
    />
  </div>
</template>
