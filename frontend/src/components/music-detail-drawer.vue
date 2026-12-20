<script setup>
import { ref, watch, computed } from 'vue'
import { Heart, Music, Tag, ListMusic, History } from 'lucide-vue-next'
import DetailDrawer from '@/components/detail-drawer.vue'
import StarRating from '@/components/star-rating.vue'
import { getMusicDetail, markMusic, coverUrl, formatDuration, OUTCOME_META } from '@/api/music'
import { formatTimeFull, formatTimeShort } from '@/utils/time'
import { useToast } from '@/composables/useToast'

const props = defineProps({
  visible: { type: Boolean, default: false },
  contentId: { type: String, default: null },
})
const emit = defineEmits(['close', 'updated'])
const { error: showError } = useToast()

const loading = ref(false)
const detail = ref(null)
const tagDraft = ref('')
const savingTags = ref(false)
const busy = ref(false)

const isFavorited = computed(() => !!detail.value?.favorited_at)

watch(() => [props.visible, props.contentId], async ([vis, id]) => {
  if (!vis || !id) return
  loading.value = true
  detail.value = null
  try {
    const res = await getMusicDetail(id)
    if (res.code === 0) {
      detail.value = res.data
      tagDraft.value = (res.data.tags || []).join(', ')
    }
  } finally {
    loading.value = false
  }
}, { immediate: true })

async function toggleFavorite() {
  if (!detail.value || busy.value) return
  busy.value = true
  try {
    const res = await markMusic(detail.value.content_id, { favorite: !isFavorited.value })
    if (res.code === 0) {
      detail.value.favorited_at = isFavorited.value ? null : new Date().toISOString()
      emit('updated')
    } else showError(res.message || '操作失败')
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
      emit('updated')
    } else showError(res.message || '标签保存失败')
  } finally {
    savingTags.value = false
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
      <!-- 头部：封面 + 标题 + 快捷标记 -->
      <div class="flex gap-4">
        <div class="w-24 h-24 md:w-28 md:h-28 shrink-0 rounded-2xl overflow-hidden bg-gray-100 shadow-sm">
          <img v-if="detail.cover_asset_id" :src="coverUrl(detail.cover_asset_id)" :alt="detail.album" class="w-full h-full object-cover" />
          <div v-else class="w-full h-full flex items-center justify-center">
            <Music class="w-9 h-9 text-gray-300" />
          </div>
        </div>
        <div class="min-w-0 flex-1">
          <h2 class="text-lg font-bold tracking-tight text-gray-900 leading-snug">{{ detail.title }}</h2>
          <p class="text-sm text-gray-600 mt-0.5">{{ detail.artist || '未知艺人' }}</p>
          <p class="text-xs text-gray-400 mt-0.5 truncate">{{ detail.album }}<span v-if="detail.year"> · {{ detail.year }}</span></p>
          <div class="flex items-center gap-3 mt-3">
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
          </div>
        </div>
      </div>

      <!-- 元数据（只读） -->
      <section>
        <h3 class="flex items-center gap-1.5 text-xs font-semibold text-gray-500 uppercase tracking-wide mb-2">
          <ListMusic class="w-3.5 h-3.5" /> 元数据
        </h3>
        <dl class="grid grid-cols-2 sm:grid-cols-3 gap-x-4 gap-y-2 text-sm">
          <div><dt class="text-xs text-gray-400">时长</dt><dd class="text-gray-700 tabular-nums">{{ formatDuration(detail.duration) }}</dd></div>
          <div><dt class="text-xs text-gray-400">音轨</dt><dd class="text-gray-700">{{ detail.track || '-' }}</dd></div>
          <div><dt class="text-xs text-gray-400">格式</dt><dd class="text-gray-700 uppercase">{{ detail.format || '-' }}</dd></div>
          <div><dt class="text-xs text-gray-400">风格</dt><dd class="text-gray-700">{{ detail.genre || '-' }}</dd></div>
          <div><dt class="text-xs text-gray-400">年代</dt><dd class="text-gray-700">{{ detail.year || '-' }}</dd></div>
          <div><dt class="text-xs text-gray-400">在库</dt><dd class="text-gray-700">{{ detail.in_library ? '是' : '已不在源库' }}</dd></div>
        </dl>
        <p class="text-[11px] text-gray-300 mt-2 break-all">{{ detail.file_path }}</p>
      </section>

      <!-- Songloft 事实（只读） -->
      <section>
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

      <!-- 我的标签（可编辑） -->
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
    </div>
  </DetailDrawer>
</template>
