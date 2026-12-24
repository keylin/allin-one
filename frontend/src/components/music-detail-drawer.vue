<script setup>
import { ref, watch, computed } from 'vue'
import { Heart, Music, Tag, ListMusic, History, Pencil, Trash2, X, Check, ExternalLink, FileText } from 'lucide-vue-next'
import DetailDrawer from '@/components/detail-drawer.vue'
import StarRating from '@/components/star-rating.vue'
import { getMusicDetail, markMusic, editMusicMeta, removeMusic, deleteManualMusic, coverUrl, formatDuration, OUTCOME_META } from '@/api/music'
import { formatTimeFull, formatTimeShort } from '@/utils/time'
import { useToast } from '@/composables/useToast'

const props = defineProps({
  visible: { type: Boolean, default: false },
  contentId: { type: String, default: null },
})
const emit = defineEmits(['close', 'updated'])
const { success, error: showError } = useToast()

const loading = ref(false)
const detail = ref(null)
const tagDraft = ref('')
const savingTags = ref(false)
const noteDraft = ref('')
const savingNote = ref(false)
const busy = ref(false)

// 元数据编辑（D48 写穿源层）
const editing = ref(false)
const editDraft = ref({})
const savingMeta = ref(false)
// 两步确认移除/删除
const confirmAction = ref(null) // 'remove' | 'delete'

const isFavorited = computed(() => !!detail.value?.favorited_at)
const isManual = computed(() => detail.value?.source === 'manual')

watch(() => [props.visible, props.contentId], async ([vis, id]) => {
  if (!vis || !id) return
  loading.value = true
  detail.value = null
  editing.value = false
  confirmAction.value = null
  try {
    const res = await getMusicDetail(id)
    if (res.code === 0) {
      detail.value = res.data
      tagDraft.value = (res.data.tags || []).join(', ')
      noteDraft.value = res.data.note || ''
    }
  } finally {
    loading.value = false
  }
}, { immediate: true })

function startEdit() {
  const d = detail.value
  // 同步条目可编辑仅 title/artist/album（Songloft PUT 实际持久化范围，D48a）；手工记录额外支持 year/genre
  editDraft.value = isManual.value
    ? { title: d.title || '', artist: d.artist || '', album: d.album || '', year: d.year ?? '', genre: d.genre || '' }
    : { title: d.title || '', artist: d.artist || '', album: d.album || '' }
  editing.value = true
}

async function saveMeta() {
  if (savingMeta.value) return
  savingMeta.value = true
  try {
    const payload = { ...editDraft.value }
    if (isManual.value) {
      payload.year = payload.year === '' || payload.year == null ? null : Number(payload.year)
    }
    const res = await editMusicMeta(detail.value.content_id, payload)
    if (res.code === 0) {
      success(isManual.value ? '已保存' : '已保存并写穿 Songloft')
      editing.value = false
      const fresh = await getMusicDetail(detail.value.content_id)
      if (fresh.code === 0) detail.value = fresh.data
      emit('updated')
    } else showError(res.message || '保存失败')
  } catch {
    showError('保存失败（Songloft 不可达？）')
  } finally {
    savingMeta.value = false
  }
}

async function doRemove() {
  if (busy.value) return
  busy.value = true
  try {
    const res = await removeMusic(detail.value.content_id)
    if (res.code === 0) {
      success('已从曲库移除（物理文件保留，收听历史保留）')
      confirmAction.value = null
      const fresh = await getMusicDetail(detail.value.content_id)
      if (fresh.code === 0) detail.value = fresh.data
      emit('updated')
    } else showError(res.message || '移除失败')
  } catch {
    showError('移除失败（Songloft 不可达？）')
  } finally {
    busy.value = false
  }
}

async function doDeleteManual() {
  if (busy.value) return
  busy.value = true
  try {
    const res = await deleteManualMusic(detail.value.content_id)
    if (res.code === 0) {
      success('手工记录已删除')
      emit('updated')
      emit('close')
    } else showError(res.message || '删除失败')
  } finally {
    busy.value = false
  }
}

async function toggleFavorite() {
  if (!detail.value || busy.value) return
  busy.value = true
  const next = !isFavorited.value
  try {
    const res = await markMusic(detail.value.content_id, { favorite: next })
    if (res.code === 0) {
      detail.value.favorited_at = next ? new Date().toISOString() : null
      const synced = detail.value.in_library && !isManual.value
      success(next ? (synced ? '已收藏并同步至 Songloft' : '已收藏') : (synced ? '已取消收藏并同步至 Songloft' : '已取消收藏'))
      emit('updated')
    } else showError(res.message || '操作失败')
  } catch {
    showError('操作失败（Songloft 不可达？）')
  } finally {
    busy.value = false
  }
}

async function onRating(value) {
  if (!detail.value) return
  const res = await markMusic(detail.value.content_id, { rating: value })
  if (res.code === 0) {
    detail.value.rating = value
    emit('updated')
  } else showError(res.message || '评分失败')
}

async function saveTags() {
  if (!detail.value || savingTags.value) return
  const tags = tagDraft.value.split(/[,，]/).map(t => t.trim()).filter(Boolean)
  savingTags.value = true
  try {
    const res = await markMusic(detail.value.content_id, { tags })
    if (res.code === 0) {
      detail.value.tags = tags
      success('标签已保存')
      emit('updated')
    } else showError(res.message || '标签保存失败')
  } finally {
    savingTags.value = false
  }
}

async function saveNote() {
  if (!detail.value || savingNote.value) return
  const note = noteDraft.value.trim() || null
  savingNote.value = true
  try {
    const res = await markMusic(detail.value.content_id, { note })
    if (res.code === 0) {
      detail.value.note = note
      success(note ? '备注已保存' : '备注已清空')
      emit('updated')
    } else showError(res.message || '备注保存失败')
  } finally {
    savingNote.value = false
  }
}

function outcomeMeta(o) {
  return OUTCOME_META[o] || OUTCOME_META.unknown
}
</script>

<template>
  <DetailDrawer :visible="visible" @close="emit('close')">
    <div v-if="loading" class="p-8 text-center text-sm text-gray-400">加载中...</div>
    <div v-else-if="detail" class="p-5 md:p-7 space-y-6">
      <!-- 头部 -->
      <div class="flex gap-4">
        <div class="w-24 h-24 md:w-28 md:h-28 shrink-0 rounded-2xl overflow-hidden bg-gray-100 shadow-sm">
          <img v-if="detail.cover_asset_id" :src="coverUrl(detail.cover_asset_id)" :alt="detail.album" class="w-full h-full object-cover" />
          <div v-else class="w-full h-full flex items-center justify-center">
            <Music class="w-9 h-9 text-gray-300" />
          </div>
        </div>
        <div class="min-w-0 flex-1">
          <div class="flex items-start gap-2">
            <h2 class="text-lg font-bold tracking-tight text-gray-900 leading-snug flex-1">{{ detail.title }}</h2>
            <span v-if="isManual" class="shrink-0 px-1.5 py-0.5 text-[10px] rounded-md bg-violet-50 text-violet-700 ring-1 ring-violet-200">手工</span>
            <span v-if="!detail.in_library && !isManual" class="shrink-0 px-1.5 py-0.5 text-[10px] rounded-md bg-slate-100 text-slate-600">已不在库</span>
          </div>
          <p class="text-sm text-gray-600 mt-0.5">{{ detail.artist || '未知艺人' }}</p>
          <p class="text-xs text-gray-400 mt-0.5 truncate">{{ detail.album }}<span v-if="detail.year"> · {{ detail.year }}</span></p>
          <div class="flex flex-wrap items-center gap-3 mt-3">
            <button
              class="inline-flex items-center gap-1.5 px-3 py-1.5 text-xs font-medium rounded-full border transition-all duration-200 active:scale-95"
              :class="isFavorited ? 'border-rose-200 bg-rose-50 text-rose-700' : 'border-gray-200 bg-white text-gray-600 hover:bg-gray-50'"
              :disabled="busy"
              @click="toggleFavorite"
            >
              <Heart class="w-3.5 h-3.5" :class="isFavorited ? 'fill-rose-500 text-rose-500' : ''" />
              {{ isFavorited ? '已收藏' : '收藏' }}
            </button>
            <StarRating :model-value="detail.rating" size="md" @update:model-value="onRating" />
            <a
              v-if="detail.songloft_url"
              :href="detail.songloft_url"
              target="_blank"
              rel="noopener"
              class="inline-flex items-center gap-1 px-2.5 py-1 text-xs text-indigo-600 hover:bg-indigo-50 rounded-full border border-indigo-100 transition-colors"
              title="在 Songloft 页面打开播放或深度编辑标签"
            >
              去 Songloft <ExternalLink class="w-3 h-3" />
            </a>
          </div>
        </div>
      </div>

      <!-- 元数据（可编辑，D48 写穿） -->
      <section>
        <div class="flex items-center justify-between mb-2">
          <h3 class="flex items-center gap-1.5 text-xs font-semibold text-gray-500 uppercase tracking-wide">
            <ListMusic class="w-3.5 h-3.5" /> 元数据
          </h3>
          <button
            v-if="!editing"
            class="inline-flex items-center gap-1 px-2 py-1 text-xs text-indigo-600 hover:bg-indigo-50 rounded-lg transition-colors"
            @click="startEdit"
          ><Pencil class="w-3 h-3" /> 编辑</button>
        </div>
        <div v-if="editing" class="space-y-2.5 p-3 rounded-xl border border-indigo-100 bg-indigo-50/30">
          <div class="grid grid-cols-1 sm:grid-cols-2 gap-2.5">
            <label class="block sm:col-span-2">
              <span class="text-xs text-gray-500 mb-0.5 block">标题</span>
              <input v-model="editDraft.title" class="w-full px-3 py-1.5 text-sm rounded-lg border border-gray-200 bg-white focus:outline-none focus:ring-2 focus:ring-indigo-100" />
            </label>
            <label class="block">
              <span class="text-xs text-gray-500 mb-0.5 block">艺人</span>
              <input v-model="editDraft.artist" class="w-full px-3 py-1.5 text-sm rounded-lg border border-gray-200 bg-white focus:outline-none focus:ring-2 focus:ring-indigo-100" />
            </label>
            <label class="block">
              <span class="text-xs text-gray-500 mb-0.5 block">专辑</span>
              <input v-model="editDraft.album" class="w-full px-3 py-1.5 text-sm rounded-lg border border-gray-200 bg-white focus:outline-none focus:ring-2 focus:ring-indigo-100" />
            </label>
            <template v-if="isManual">
              <label class="block">
                <span class="text-xs text-gray-500 mb-0.5 block">年份</span>
                <input v-model="editDraft.year" type="number" class="w-full px-3 py-1.5 text-sm rounded-lg border border-gray-200 bg-white focus:outline-none focus:ring-2 focus:ring-indigo-100" />
              </label>
              <label class="block">
                <span class="text-xs text-gray-500 mb-0.5 block">风格</span>
                <input v-model="editDraft.genre" class="w-full px-3 py-1.5 text-sm rounded-lg border border-gray-200 bg-white focus:outline-none focus:ring-2 focus:ring-indigo-100" />
              </label>
            </template>
          </div>
          <p v-if="!isManual" class="text-[11px] text-gray-400">保存将写穿 Songloft（对播放生效），物理文件不动。年份/风格/音轨的深度编辑请用 Songloft 页面。</p>
          <div class="flex gap-2 justify-end">
            <button class="inline-flex items-center gap-1 px-3 py-1.5 text-xs rounded-lg border border-gray-200 bg-white text-gray-600 hover:bg-gray-50 transition-all" @click="editing = false">
              <X class="w-3 h-3" /> 取消
            </button>
            <button
              class="inline-flex items-center gap-1 px-3 py-1.5 text-xs font-medium rounded-lg bg-indigo-600 text-white hover:bg-indigo-700 active:scale-95 transition-all disabled:opacity-50"
              :disabled="savingMeta || !editDraft.title?.trim()"
              @click="saveMeta"
            ><Check class="w-3 h-3" /> {{ savingMeta ? '保存中...' : '保存' }}</button>
          </div>
        </div>
        <dl v-else class="grid grid-cols-2 sm:grid-cols-3 gap-x-4 gap-y-2 text-sm">
          <div><dt class="text-xs text-gray-400">时长</dt><dd class="text-gray-700 tabular-nums">{{ formatDuration(detail.duration) }}</dd></div>
          <div><dt class="text-xs text-gray-400">音轨</dt><dd class="text-gray-700">{{ detail.track || '-' }}</dd></div>
          <div><dt class="text-xs text-gray-400">格式</dt><dd class="text-gray-700 uppercase">{{ detail.format || '-' }}</dd></div>
          <div><dt class="text-xs text-gray-400">风格</dt><dd class="text-gray-700">{{ detail.genre || '-' }}</dd></div>
          <div><dt class="text-xs text-gray-400">年代</dt><dd class="text-gray-700">{{ detail.year || '-' }}</dd></div>
          <div><dt class="text-xs text-gray-400">在库</dt><dd class="text-gray-700">{{ detail.in_library ? '是' : '已不在源库' }}</dd></div>
        </dl>
        <p v-if="detail.file_path" class="text-[11px] text-gray-300 mt-2 break-all">{{ detail.file_path }}</p>
      </section>

      <!-- 播放事实（只读） -->
      <section v-if="!isManual">
        <h3 class="flex items-center gap-1.5 text-xs font-semibold text-gray-500 uppercase tracking-wide mb-2">
          <History class="w-3.5 h-3.5" /> 播放事实
        </h3>
        <div class="flex flex-wrap gap-x-6 gap-y-1 text-sm mb-3">
          <p class="text-gray-700">聚合播放 <span class="font-semibold tabular-nums">{{ detail.play_count }}</span> 次
            <span class="text-xs text-gray-400" title="miot 完成 + web 起始；不含被跳过的播放">（不含跳过）</span>
          </p>
          <p class="text-gray-700">最近播放 <span class="text-gray-500">{{ formatTimeShort(detail.last_played_at) }}</span></p>
        </div>
        <div v-if="detail.contexts?.length" class="space-y-1 mb-3">
          <div v-for="(c, i) in detail.contexts" :key="i" class="flex items-center justify-between text-xs px-3 py-1.5 rounded-lg bg-gray-50/70">
            <span class="text-gray-600 truncate">
              {{ c.type === 'playlist' ? (c.name || `歌单 ${c.key}`) : c.type === 'artist' ? `艺人 · ${c.key}` : `专辑 · ${c.key}` }}
            </span>
            <span class="text-gray-400 tabular-nums shrink-0 ml-2">{{ c.play_count }} 次 · {{ formatTimeShort(c.played_at) }}</span>
          </div>
        </div>
        <div v-if="detail.recent_plays?.length">
          <p class="text-xs text-gray-400 mb-1.5">最近收听（逐次事件）</p>
          <div class="space-y-1">
            <div v-for="(p, i) in detail.recent_plays" :key="i" class="flex items-center gap-2 text-xs">
              <span class="px-1.5 py-0.5 rounded-md ring-1 shrink-0" :class="outcomeMeta(p.outcome).class">{{ outcomeMeta(p.outcome).label }}</span>
              <span class="text-gray-600 tabular-nums">{{ p.listened_s != null ? `${Math.round(p.listened_s)}s` : '-' }}</span>
              <span class="text-gray-400 ml-auto shrink-0">{{ formatTimeFull(p.at) }}</span>
            </div>
          </div>
        </div>
        <p v-else class="text-xs text-gray-300">暂无逐次收听事件</p>
      </section>

      <!-- 我的标签 -->
      <section>
        <h3 class="flex items-center gap-1.5 text-xs font-semibold text-gray-500 uppercase tracking-wide mb-2">
          <Tag class="w-3.5 h-3.5" /> 我的标签
        </h3>
        <div class="flex gap-2">
          <input
            v-model="tagDraft"
            type="text"
            placeholder="逗号分隔，回车保存"
            class="flex-1 px-3 py-2 text-sm rounded-xl border border-gray-200 bg-white placeholder-gray-400 focus:outline-none focus:ring-2 focus:ring-indigo-100 focus:border-indigo-300 transition-all duration-200"
            @keyup.enter="saveTags"
          />
          <button
            class="px-3 py-2 text-sm font-medium rounded-xl bg-indigo-600 text-white hover:bg-indigo-700 active:scale-95 transition-all duration-200 disabled:opacity-50"
            :disabled="savingTags"
            @click="saveTags"
          >保存</button>
        </div>
        <div v-if="detail.tags?.length" class="flex flex-wrap gap-1.5 mt-2">
          <span v-for="t in detail.tags" :key="t" class="px-2 py-0.5 text-xs rounded-full bg-indigo-50 text-indigo-700">{{ t }}</span>
        </div>
      </section>

      <!-- 我的备注 / 短评 -->
      <section>
        <h3 class="flex items-center gap-1.5 text-xs font-semibold text-gray-500 uppercase tracking-wide mb-2">
          <FileText class="w-3.5 h-3.5" /> 我的备注
        </h3>
        <textarea
          v-model="noteDraft"
          rows="2"
          placeholder="记一句听后感、适用场景或版本备注（支持全文检索）..."
          class="w-full px-3 py-2 text-sm rounded-xl border border-gray-200 bg-white placeholder-gray-400 focus:outline-none focus:ring-2 focus:ring-indigo-100 focus:border-indigo-300 transition-all duration-200 resize-y"
        />
        <div class="flex justify-end mt-1.5">
          <button
            class="px-3 py-1.5 text-xs font-medium rounded-xl bg-indigo-600 text-white hover:bg-indigo-700 active:scale-95 transition-all duration-200 disabled:opacity-50"
            :disabled="savingNote || (noteDraft.trim() === (detail.note || ''))"
            @click="saveNote"
          >{{ savingNote ? '保存中...' : '保存备注' }}</button>
        </div>
      </section>

      <!-- 危险区（两步确认） -->
      <section class="pt-2 border-t border-gray-100">
        <template v-if="isManual">
          <button
            v-if="confirmAction !== 'delete'"
            class="inline-flex items-center gap-1.5 px-3 py-1.5 text-xs text-rose-600 hover:bg-rose-50 rounded-lg transition-colors"
            @click="confirmAction = 'delete'"
          ><Trash2 class="w-3.5 h-3.5" /> 删除手工记录</button>
          <div v-else class="flex items-center gap-2 text-xs">
            <span class="text-rose-600">确认删除？标记与事件一并删除</span>
            <button class="px-2.5 py-1 rounded-lg bg-rose-600 text-white hover:bg-rose-700 transition-colors disabled:opacity-50" :disabled="busy" @click="doDeleteManual">确认</button>
            <button class="px-2.5 py-1 rounded-lg border border-gray-200 text-gray-600 hover:bg-gray-50 transition-colors" @click="confirmAction = null">取消</button>
          </div>
        </template>
        <template v-else-if="detail.in_library">
          <button
            v-if="confirmAction !== 'remove'"
            class="inline-flex items-center gap-1.5 px-3 py-1.5 text-xs text-rose-600 hover:bg-rose-50 rounded-lg transition-colors"
            @click="confirmAction = 'remove'"
          ><Trash2 class="w-3.5 h-3.5" /> 从曲库移除</button>
          <div v-else class="flex items-center gap-2 text-xs">
            <span class="text-rose-600">确认移除？物理文件与收听历史保留</span>
            <button class="px-2.5 py-1 rounded-lg bg-rose-600 text-white hover:bg-rose-700 transition-colors disabled:opacity-50" :disabled="busy" @click="doRemove">确认</button>
            <button class="px-2.5 py-1 rounded-lg border border-gray-200 text-gray-600 hover:bg-gray-50 transition-colors" @click="confirmAction = null">取消</button>
          </div>
        </template>
      </section>
    </div>
  </DetailDrawer>
</template>
