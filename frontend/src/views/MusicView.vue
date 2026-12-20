<script setup>
import { ref, computed, watch, onMounted, onUnmounted } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { Music, Search, Heart, RefreshCw, SlidersHorizontal, X, Disc3 } from 'lucide-vue-next'
import { listMusic, getMusicFacets, getMusicStats, markMusic, coverUrl, MUSIC_SORT_OPTIONS } from '@/api/music'
import { useSyncRun } from '@/composables/useSyncRun'
import { useToast } from '@/composables/useToast'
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
const filterFavorited = ref(route.query.favorited === '1')
const sortBy = ref(route.query.sort || 'last_played')
const showFilters = ref(false)

const selectedId = ref(null)
const drawerVisible = ref(false)
const busyId = ref(null)
let searchTimer = null

const hasMore = computed(() => tracks.value.length < totalCount.value)
const activeFilterCount = computed(() =>
  [filterArtist.value, filterAlbum.value, filterGenre.value, filterDecade.value].filter(Boolean).length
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
  if (searchQuery.value.trim()) query.q = searchQuery.value.trim()
  if (filterArtist.value) query.artist = filterArtist.value
  if (filterAlbum.value) query.album = filterAlbum.value
  if (filterGenre.value) query.genre = filterGenre.value
  if (filterDecade.value) query.decade = filterDecade.value
  if (filterFavorited.value) query.favorited = '1'
  if (sortBy.value !== 'last_played') query.sort = sortBy.value
  router.replace({ query }).catch(() => {})
}

function onSearchInput() {
  clearTimeout(searchTimer)
  searchTimer = setTimeout(() => { syncQueryParams(); reloadList() }, 350)
}

watch([filterArtist, filterAlbum, filterGenre, filterDecade, filterFavorited, sortBy], () => {
  syncQueryParams()
  reloadList()
})

function clearFilters() {
  filterArtist.value = ''
  filterAlbum.value = ''
  filterGenre.value = ''
  filterDecade.value = ''
  filterFavorited.value = false
}

function openDetail(track) {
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
      if (filterFavorited.value && !next) reloadList()
    } else {
      showError(res.message || '操作失败')
    }
  } catch {
    showError('操作失败')
  } finally {
    busyId.value = null
  }
}

function onDrawerUpdated() {
  fetchTracks(false)
  fetchMeta()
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
        <button
          class="inline-flex items-center gap-1.5 px-3 py-2 text-sm font-medium rounded-xl border border-gray-200 bg-white text-gray-700 hover:bg-gray-50 active:scale-[0.98] transition-all duration-200 disabled:opacity-50"
          :disabled="!!syncState"
          @click="syncSongloft"
        >
          <RefreshCw class="w-4 h-4" :class="syncState ? 'animate-spin' : ''" />
          {{ syncState ? (syncState.message || '同步中...') : '同步 Songloft' }}
        </button>
      </div>

      <div class="flex flex-wrap items-center gap-2">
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

      <div v-if="showFilters" class="p-4 rounded-2xl border border-gray-100 bg-gray-50/50 space-y-3">
        <div class="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-3">
          <label class="block">
            <span class="text-xs font-medium text-gray-500 mb-1 block">艺人</span>
            <select v-model="filterArtist" class="w-full px-3 py-2 text-sm rounded-xl border border-gray-200 bg-white focus:outline-none focus:ring-2 focus:ring-indigo-100">
              <option value="">全部</option>
              <option v-for="a in facets?.artists || []" :key="a.value" :value="a.value">{{ a.value }} ({{ a.count }})</option>
            </select>
          </label>
          <label class="block">
            <span class="text-xs font-medium text-gray-500 mb-1 block">专辑</span>
            <select v-model="filterAlbum" class="w-full px-3 py-2 text-sm rounded-xl border border-gray-200 bg-white focus:outline-none focus:ring-2 focus:ring-indigo-100">
              <option value="">全部</option>
              <option v-for="a in facets?.albums || []" :key="a.value" :value="a.value">{{ a.value }} ({{ a.count }})</option>
            </select>
          </label>
          <label class="block">
            <span class="text-xs font-medium text-gray-500 mb-1 block">风格</span>
            <select v-model="filterGenre" class="w-full px-3 py-2 text-sm rounded-xl border border-gray-200 bg-white focus:outline-none focus:ring-2 focus:ring-indigo-100">
              <option value="">全部</option>
              <option v-for="g in facets?.genres || []" :key="g.value" :value="g.value">{{ g.value }} ({{ g.count }})</option>
            </select>
          </label>
          <label class="block">
            <span class="text-xs font-medium text-gray-500 mb-1 block">年代</span>
            <select v-model="filterDecade" class="w-full px-3 py-2 text-sm rounded-xl border border-gray-200 bg-white focus:outline-none focus:ring-2 focus:ring-indigo-100">
              <option value="">全部</option>
              <option v-for="d in facets?.decades || []" :key="d.value" :value="String(d.value)">{{ d.value }}s ({{ d.count }})</option>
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
    </div>

    <!-- 滚动区（视图自建滚动容器，应用布局 .main-content overflow:hidden） -->
    <div class="flex-1 overflow-y-auto">
      <div class="max-w-7xl mx-auto px-4 sm:px-6 lg:px-8 py-4">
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
            class="group cursor-pointer rounded-2xl border border-gray-100 bg-white p-2.5 shadow-sm hover:shadow-lg hover:border-gray-200 active:scale-[0.98] transition-all duration-200"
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
              <button
                class="absolute top-1.5 right-1.5 w-7 h-7 rounded-full bg-white/85 backdrop-blur flex items-center justify-center shadow-sm opacity-0 group-hover:opacity-100 focus:opacity-100 transition-opacity duration-200"
                :class="t.favorited_at ? '!opacity-100' : ''"
                :disabled="busyId === t.content_id"
                :title="t.favorited_at ? '取消收藏' : '收藏'"
                @click.stop="quickFavorite(t)"
              >
                <Heart class="w-4 h-4" :class="t.favorited_at ? 'fill-rose-500 text-rose-500' : 'text-gray-500'" />
              </button>
              <span
                v-if="!t.in_library"
                class="absolute bottom-1.5 left-1.5 px-1.5 py-0.5 text-[10px] rounded-md bg-slate-800/70 text-white"
              >已不在库</span>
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
      </div>
    </div>

    <MusicDetailDrawer
      :visible="drawerVisible"
      :content-id="selectedId"
      @close="drawerVisible = false"
      @updated="onDrawerUpdated"
    />
  </div>
</template>
