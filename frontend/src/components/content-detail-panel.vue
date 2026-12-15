<script setup>
import { ref, computed, watch } from 'vue'
import { getContent } from '@/api/content'
import JsonTreeViewer from '@/components/json-tree-viewer.vue'
import IframeVideoPlayer from '@/components/iframe-video-player.vue'
import MarkdownIt from 'markdown-it'
import DOMPurify from 'dompurify'
import { formatTimeFull } from '@/utils/time'
import TranslateToggle from '@/components/common/translate-toggle.vue'
import { useBodyTranslation } from '@/composables/useBodyTranslation'

const props = defineProps({
  contentId: { type: String, default: null },
})

const emit = defineEmits(['favorite', 'navigate'])

const content = ref(null)
const loading = ref(false)
const videoError = ref(false)
const activeTab = ref('read') // 'read' | 'analysis' | 'original' | 'raw'

// 详情头来源：doc 的源恒为"文档库"（冗余），晋升 doc 显示原帖来源，导入 doc 不显示
const headerSource = computed(() => {
  const c = content.value
  if (!c) return null
  if (c.kind === 'doc') return c.derived_from_source_name || null
  return c.source_name || null
})

DOMPurify.addHook('afterSanitizeAttributes', (node) => {
  if (node.tagName === 'A') {
    node.setAttribute('target', '_blank')
    node.setAttribute('rel', 'noopener noreferrer')
  }
})

const md = new MarkdownIt({ html: true, linkify: true, typographer: true, breaks: true })

async function loadContent() {
  if (!props.contentId) return
  loading.value = true
  videoError.value = false
  try {
    const res = await getContent(props.contentId)
    if (res.code === 0) content.value = res.data
  } finally {
    loading.value = false
  }
}

/**
 * 从 content.url / raw_data / assets 提取可嵌入的视频 URL（Bilibili / YouTube）
 */
const isEmbeddablePlatform = (url) =>
  url && (url.includes('bilibili.com') || url.includes('youtube.com') || url.includes('youtu.be'))

const embeddableVideoUrl = computed(() => {
  if (!content.value) return null
  if (isEmbeddablePlatform(content.value.url)) return content.value.url

  try {
    const raw = typeof content.value.raw_data === 'string'
      ? JSON.parse(content.value.raw_data)
      : content.value.raw_data
    const rawUrl = raw?.url || raw?.link
    if (isEmbeddablePlatform(rawUrl)) return rawUrl
  } catch { /* ignore */ }

  const videoAsset = content.value.assets?.find(a =>
    (a.mime || '').startsWith('video/') && isEmbeddablePlatform(a.source_url)
  )
  if (videoAsset) return videoAsset.source_url

  return null
})

/**
 * 从 raw_data 提取视频元信息（封面、时长、播放量等）
 */
const videoMeta = computed(() => {
  if (!content.value?.raw_data) return null
  try {
    const raw = typeof content.value.raw_data === 'string'
      ? JSON.parse(content.value.raw_data)
      : content.value.raw_data
    if (!raw?.url) return null
    const meta = {}
    if (raw.cover_url) meta.cover = raw.cover_url
    if (raw.duration) {
      const m = Math.floor(raw.duration / 60)
      const s = raw.duration % 60
      meta.duration = `${m}:${String(s).padStart(2, '0')}`
    }
    if (raw.author) meta.author = raw.author
    if (raw.extra) {
      if (raw.extra.play != null) meta.play = raw.extra.play
      if (raw.extra.danmaku != null) meta.danmaku = raw.extra.danmaku
      if (raw.extra.collect != null) meta.collect = raw.extra.collect
    }
    if (raw.source) meta.source = raw.source
    return Object.keys(meta).length > 0 ? meta : null
  } catch {
    return null
  }
})

function formatCount(n) {
  if (n == null) return ''
  if (n >= 10000) return (n / 10000).toFixed(1) + '万'
  return String(n)
}

// 本地视频播放地址：从已落地的 video Asset 取 /api/assets/{id}
const landedVideoAsset = computed(() => {
  return content.value?.assets?.find(a => (a.mime || '').startsWith('video/') && a.state === 'landed' && a.url) || null
})
const localVideoSrc = computed(() => landedVideoAsset.value?.url || '')

const renderedAnalysis = computed(() => {
  if (!content.value?.analysis_result) return ''
  const analysis = content.value.analysis_result
  if (typeof analysis === 'object') {
    let markdown = ''
    if (analysis.summary) markdown += `## 摘要\n\n${analysis.summary}\n\n`
    if (analysis.tags && Array.isArray(analysis.tags)) markdown += `**标签:** ${analysis.tags.join(', ')}\n\n`
    if (analysis.sentiment) markdown += `**情感:** ${analysis.sentiment}\n\n`
    if (analysis.category) markdown += `**分类:** ${analysis.category}\n\n`
    for (const [key, value] of Object.entries(analysis)) {
      if (!['summary', 'tags', 'sentiment', 'category'].includes(key)) {
        markdown += `**${key}:** ${value}\n\n`
      }
    }
    return DOMPurify.sanitize(md.render(markdown))
  }
  return DOMPurify.sanitize(md.render(String(analysis)))
})

const renderedContent = computed(() => {
  if (!content.value?.body) return ''
  const text = content.value.body
  // HTML 内容 → DOMPurify 清理后直接渲染
  if (/<[a-z][\s\S]*>/i.test(text)) {
    return DOMPurify.sanitize(text, {
      ALLOWED_TAGS: [
        'p', 'br', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6',
        'a', 'img', 'ul', 'ol', 'li', 'blockquote', 'pre', 'code',
        'em', 'strong', 'b', 'i', 'u', 's', 'del', 'sub', 'sup', 'hr',
        'table', 'thead', 'tbody', 'tr', 'td', 'th', 'caption',
        'figure', 'figcaption', 'div', 'span',
      ],
      ALLOWED_ATTR: ['href', 'src', 'alt', 'title', 'width', 'height', 'target', 'rel', 'class'],
      ADD_ATTR: ['target'],
      FORBID_TAGS: ['script', 'style', 'iframe', 'object', 'embed', 'form', 'input', 'textarea', 'select'],
    })
  }
  return DOMPurify.sanitize(md.render(text))
})

const renderedRawContent = computed(() => {
  if (!content.value?.raw_data) return ''
  try {
    const raw = typeof content.value.raw_data === 'string'
      ? JSON.parse(content.value.raw_data)
      : content.value.raw_data
    if (!raw || typeof raw !== 'object') return ''
    let html = ''
    if (Array.isArray(raw.content) && raw.content.length > 0) {
      const first = raw.content[0]
      html = typeof first === 'object' ? (first.value || '') : String(first)
    }
    if (!html) html = raw.summary || raw.description || ''
    if (!html.trim()) return ''
    if (!/<[a-z][\s\S]*>/i.test(html)) {
      return DOMPurify.sanitize(md.render(html))
    }
    return DOMPurify.sanitize(html, {
      ALLOWED_TAGS: [
        'p', 'br', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6',
        'a', 'img', 'ul', 'ol', 'li', 'blockquote', 'pre', 'code',
        'em', 'strong', 'b', 'i', 'u', 's', 'del', 'sub', 'sup', 'hr',
        'table', 'thead', 'tbody', 'tr', 'td', 'th', 'caption',
        'figure', 'figcaption', 'video', 'source', 'audio',
        'div', 'span',
      ],
      ALLOWED_ATTR: ['href', 'src', 'alt', 'title', 'width', 'height', 'target', 'rel', 'class'],
      ADD_ATTR: ['target'],
      FORBID_TAGS: ['script', 'style', 'iframe', 'object', 'embed', 'form', 'input', 'textarea', 'select'],
    })
  } catch {
    return ''
  }
})

const hasRawContent = computed(() => renderedRawContent.value.length > 0)

const displayedBodyHtml = computed(() => renderedContent.value || renderedRawContent.value)

const fileImages = computed(() => {
  if (content.value?.kind !== 'file') return []
  return (content.value.assets || []).filter(a => (a.mime || '').startsWith('image/') && a.url)
})

const hasReadView = computed(() =>
  Boolean(displayedBodyHtml.value || fileImages.value.length || embeddableVideoUrl.value || landedVideoAsset.value)
)

const availableTabs = computed(() => {
  const tabs = []
  if (hasReadView.value) {
    tabs.push({ id: 'read', label: '阅读' })
  }
  if (content.value?.body) {
    tabs.push({ id: 'processed_data', label: '正文数据' })
  }
  if (content.value?.analysis_result) {
    tabs.push({ id: 'analysis_data', label: '分析数据' })
  }
  if (content.value?.raw_data) {
    tabs.push({ id: 'raw_data', label: '原始数据' })
  }
  return tabs
})

watch(() => props.contentId, async (newId) => {
  if (newId) {
    await loadContent()
    activeTab.value = 'read'
    if (content.value) {
      if (hasReadView.value) activeTab.value = 'read'
      else if (content.value.analysis_result) activeTab.value = 'analysis_data'
      else if (content.value.raw_data) activeTab.value = 'raw_data'
      else activeTab.value = 'read'
    }
  } else {
    content.value = null
  }
}, { immediate: true })

// Dedup info
const hasDedupInfo = computed(() => {
  if (!content.value) return false
  return content.value.duplicates && content.value.duplicates.length > 0
})

const isDuplicate = computed(() => !!content.value?.duplicates?.some(d => d.is_original))

const originalItem = computed(() => {
  if (!isDuplicate.value || !content.value?.duplicates) return null
  return content.value.duplicates.find(d => d.is_original)
})

function formatTitleHash(hash) {
  if (hash == null) return null
  // Convert signed 64-bit int to unsigned hex
  const unsigned = hash < 0 ? BigInt(hash) + BigInt('18446744073709551616') : BigInt(hash)
  return '0x' + unsigned.toString(16).padStart(16, '0')
}

function hammingBadgeClass(distance) {
  if (distance === 0) return 'bg-emerald-100 text-emerald-700'
  if (distance <= 2) return 'bg-orange-100 text-orange-700'
  return 'bg-yellow-100 text-yellow-700'
}

function navigateToDuplicate(id) {
  emit('navigate', id)
}

function handleFavorite() {
  if (!props.contentId) return
  if (content.value) content.value.is_favorited = !content.value.is_favorited
  emit('favorite', props.contentId)
}

function formatTime(t) {
  return formatTimeFull(t)
}

// 阅读辅助翻译（D41）：桌面 Chrome 本地译中文对照，译文不入库
const bodyRef = ref(null)
const tr = useBodyTranslation({
  containerRef: bodyRef,
  html: () => (activeTab.value === 'read' ? displayedBodyHtml.value : ''),
  title: () => content.value?.title || '',
  itemKey: () => content.value?.id || '',
})

defineExpose({ content })
</script>

<template>
  <!-- Loading -->
  <div v-if="loading && !content" class="flex-1 flex items-center justify-center">
    <svg class="w-8 h-8 animate-spin text-slate-200" fill="none" viewBox="0 0 24 24">
      <circle class="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" stroke-width="4"></circle>
      <path class="opacity-75" fill="currentColor" d="M4 12a8 8 0 018-8V0C5.373 0 0 5.373 0 12h4z"></path>
    </svg>
  </div>

  <!-- Detail content -->
  <template v-else-if="content">
    <div class="flex-1 overflow-y-auto overflow-x-hidden p-6 space-y-6">
      <!-- Title + meta -->
      <div>
        <h2 class="text-xl font-bold text-slate-900 mb-1">{{ content.title }}</h2>
        <p v-if="tr.titleZh && tr.showTranslation" class="text-base text-slate-500 mb-2" translate="no">{{ tr.titleZh }}</p>
        <div class="flex items-center gap-3 text-sm text-slate-400 flex-wrap">
          <span v-if="content.author" class="font-medium text-slate-500">{{ content.author }}</span>
          <span v-if="headerSource" :title="content.kind === 'doc' ? '原始来源' : '来源'" class="font-medium text-slate-500">{{ headerSource }}</span>
          <span v-if="content.published_at" title="发布时间">发布于 {{ formatTime(content.published_at) }}</span>
          <span v-if="content.collected_at" title="采集时间" class="text-slate-400/80">采集于 {{ formatTime(content.collected_at) }}</span>
        </div>

        <!-- SimHash fingerprint (subtle) -->
        <div v-if="content.title_hash != null" class="mt-1.5">
          <span class="font-mono text-xs text-slate-400">SimHash {{ formatTitleHash(content.title_hash) }}</span>
        </div>
      </div>

      <!-- Dedup info block -->
      <div v-if="hasDedupInfo" class="bg-amber-50/60 border border-amber-200/60 rounded-xl p-4 space-y-3">
        <!-- Status line -->
        <div class="flex items-center gap-2 text-sm">
          <svg class="w-4 h-4 text-amber-500 shrink-0" fill="none" stroke="currentColor" viewBox="0 0 24 24" stroke-width="1.5">
            <path stroke-linecap="round" stroke-linejoin="round" d="M8.25 7.5V6.108c0-1.135.845-2.098 1.976-2.192.373-.03.748-.057 1.123-.08M15.75 18H18a2.25 2.25 0 002.25-2.25V6.108c0-1.135-.845-2.098-1.976-2.192a48.424 48.424 0 00-1.123-.08M15.75 18.75v-1.875a3.375 3.375 0 00-3.375-3.375h-1.5a1.125 1.125 0 01-1.125-1.125v-1.5A3.375 3.375 0 006.375 7.5H6M15.75 18.75h-6a2.25 2.25 0 01-2.25-2.25V7.5m0 0H6.108c-1.135 0-2.098.845-2.192 1.976A48.507 48.507 0 003.84 11.25" />
          </svg>
          <span v-if="isDuplicate && originalItem" class="text-amber-800">
            此内容与
            <button class="font-medium underline underline-offset-2 hover:text-amber-900" @click="navigateToDuplicate(originalItem.id)">{{ originalItem.title }}</button>
            相似
            <span v-if="originalItem.hamming_distance != null" class="inline-flex items-center ml-1 px-1.5 py-0.5 rounded text-xs font-medium" :class="hammingBadgeClass(originalItem.hamming_distance)">
              距离 {{ originalItem.hamming_distance }}
            </span>
          </span>
          <span v-else class="text-amber-800">
            有 {{ content.duplicates.length }} 条来自其他源的相似内容
          </span>
        </div>

        <!-- Related items list -->
        <div class="space-y-2">
          <div
            v-for="dup in content.duplicates"
            :key="dup.id"
            class="flex items-center justify-between gap-3 px-3 py-2 bg-white/70 rounded-lg text-sm"
          >
            <div class="min-w-0 flex-1">
              <button
                class="text-left text-slate-700 hover:text-indigo-600 font-medium truncate block max-w-full transition-colors"
                :title="dup.title"
                @click="navigateToDuplicate(dup.id)"
              >
                {{ dup.title }}
              </button>
              <span class="text-xs text-slate-400">{{ dup.source_name || '未知来源' }}</span>
            </div>
            <div class="flex items-center gap-2 shrink-0">
              <span v-if="dup.is_original" class="px-1.5 py-0.5 rounded text-xs font-medium bg-blue-100 text-blue-700">原件</span>
              <span v-if="dup.hamming_distance != null" class="px-1.5 py-0.5 rounded text-xs font-medium" :class="hammingBadgeClass(dup.hamming_distance)">
                {{ dup.hamming_distance === 0 ? '完全匹配' : `距离 ${dup.hamming_distance}` }}
              </span>
            </div>
          </div>
        </div>
      </div>

      <!-- Tabs -->
      <div class="border-b border-slate-100 mb-4">
        <div class="flex gap-4">
          <button
            v-for="tab in availableTabs"
            :key="tab.id"
            class="pb-2 text-sm font-medium transition-colors border-b-2"
            :class="activeTab === tab.id ? 'border-indigo-600 text-indigo-600' : 'border-transparent text-slate-500 hover:text-slate-700'"
            @click="activeTab = tab.id"
          >
            {{ tab.label }}
          </button>
        </div>
      </div>

      <!-- Tab Content: Read -->
      <div v-if="activeTab === 'read'" class="space-y-6">
        <!-- Embeddable video player (Bilibili / YouTube) -->
        <template v-if="embeddableVideoUrl">
          <IframeVideoPlayer :video-url="embeddableVideoUrl" :title="content.title" />
          <!-- Video metadata -->
          <div v-if="videoMeta" class="flex flex-wrap items-center gap-3 text-xs text-slate-400">
            <span v-if="videoMeta.duration" class="inline-flex items-center gap-1">
              <svg class="w-3.5 h-3.5" fill="none" stroke="currentColor" viewBox="0 0 24 24" stroke-width="1.5"><path stroke-linecap="round" stroke-linejoin="round" d="M12 6v6h4.5m4.5 0a9 9 0 11-18 0 9 9 0 0118 0z" /></svg>
              {{ videoMeta.duration }}
            </span>
            <span v-if="videoMeta.play != null" class="inline-flex items-center gap-1">
              <svg class="w-3.5 h-3.5" fill="none" stroke="currentColor" viewBox="0 0 24 24" stroke-width="1.5"><path stroke-linecap="round" stroke-linejoin="round" d="M5.25 5.653c0-.856.917-1.398 1.667-.986l11.54 6.348a1.125 1.125 0 010 1.971l-11.54 6.347a1.125 1.125 0 01-1.667-.986V5.653z" /></svg>
              {{ formatCount(videoMeta.play) }}
            </span>
            <span v-if="videoMeta.danmaku != null" class="inline-flex items-center gap-1">
              <svg class="w-3.5 h-3.5" fill="none" stroke="currentColor" viewBox="0 0 24 24" stroke-width="1.5"><path stroke-linecap="round" stroke-linejoin="round" d="M7.5 8.25h9m-9 3H12m-9.75 1.51c0 1.6 1.123 2.994 2.707 3.227 1.087.16 2.185.283 3.293.369V21l4.076-4.076a1.526 1.526 0 011.037-.443 48.282 48.282 0 005.68-.494c1.584-.233 2.707-1.626 2.707-3.228V6.741c0-1.602-1.123-2.995-2.707-3.228A48.394 48.394 0 0012 3c-2.392 0-4.744.175-7.043.513C3.373 3.746 2.25 5.14 2.25 6.741v6.018z" /></svg>
              {{ formatCount(videoMeta.danmaku) }}
            </span>
            <span v-if="videoMeta.collect != null" class="inline-flex items-center gap-1">
              <svg class="w-3.5 h-3.5" fill="none" stroke="currentColor" viewBox="0 0 24 24" stroke-width="1.5"><path stroke-linecap="round" stroke-linejoin="round" d="M11.48 3.499a.562.562 0 011.04 0l2.125 5.111a.563.563 0 00.475.345l5.518.442c.499.04.701.663.321.988l-4.204 3.602a.563.563 0 00-.182.557l1.285 5.385a.562.562 0 01-.84.61l-4.725-2.885a.563.563 0 00-.586 0L6.982 20.54a.562.562 0 01-.84-.61l1.285-5.386a.562.562 0 00-.182-.557l-4.204-3.602a.563.563 0 01.321-.988l5.518-.442a.563.563 0 00.475-.345L11.48 3.5z" /></svg>
              {{ formatCount(videoMeta.collect) }}
            </span>
          </div>
        </template>

        <!-- Local video player (landed video asset) -->
        <div v-else-if="landedVideoAsset" class="bg-black rounded-xl overflow-hidden">
          <video
            :key="content.id"
            controls
            preload="metadata"
            class="w-full max-h-[60vh]"
            :poster="content.cover_url || ''"
            @error="videoError = true"
          >
            <source :src="localVideoSrc" :type="landedVideoAsset.mime || 'video/mp4'" />
          </video>
          <div v-if="videoError" class="flex items-center justify-center py-8 text-slate-400 text-sm bg-slate-900">
            <svg class="w-5 h-5 mr-2" fill="none" stroke="currentColor" viewBox="0 0 24 24" stroke-width="1.5">
              <path stroke-linecap="round" stroke-linejoin="round" d="M12 9v3.75m9-.75a9 9 0 11-18 0 9 9 0 0118 0zm-9 3.75h.008v.008H12v-.008z" />
            </svg>
            视频文件未找到
          </div>
        </div>

        <!-- File Images -->
        <div v-if="fileImages.length" class="space-y-3">
          <img
            v-for="a in fileImages"
            :key="a.id"
            :src="a.url"
            :alt="content.title || a.filename || ''"
            class="block max-w-full max-h-[65vh] mx-auto rounded-xl border border-slate-100"
          />
        </div>

        <!-- Body Content (processed or raw RSS fallback) -->
        <div v-if="displayedBodyHtml" ref="bodyRef" class="prose prose-sm max-w-none markdown-content text-slate-700" :class="{ 'zh-tr-hidden': !tr.showTranslation }" v-html="displayedBodyHtml"></div>
      </div>

      <!-- Tab Content: Processed Data -->
      <div v-if="activeTab === 'processed_data'" class="bg-slate-900 rounded-xl p-4 overflow-hidden">
        <pre class="text-xs text-slate-200 font-mono whitespace-pre overflow-auto max-h-[70vh] custom-scrollbar">{{ content.body }}</pre>
      </div>

      <!-- Tab Content: Analysis Data -->
      <div v-if="activeTab === 'analysis_data'" class="bg-slate-900 rounded-xl p-4 overflow-hidden">
        <JsonTreeViewer :data="content.analysis_result" :default-expand-depth="2" />
      </div>

      <!-- Tab Content: Raw Data -->
      <div v-if="activeTab === 'raw_data'" class="bg-slate-900 rounded-xl p-4 overflow-hidden">
        <JsonTreeViewer :data="content.raw_data" :default-expand-depth="2" />
      </div>


    </div>

    <!-- Bottom action bar -->
    <div class="flex items-center justify-between px-6 py-3 border-t border-slate-100 shrink-0 bg-white">
      <div class="flex items-center gap-2">
        <button
          class="px-4 py-2 text-sm font-medium rounded-lg transition-colors"
          :class="content.is_favorited ? 'text-amber-600 hover:bg-amber-50' : 'text-slate-500 hover:bg-slate-100'"
          @click="handleFavorite"
        >
          {{ content.is_favorited ? '取消收藏' : '收藏' }}
        </button>
        <TranslateToggle :tr="tr" />
      </div>
    </div>
  </template>
</template>

<style scoped>
.markdown-content,
.raw-content {
  overflow-wrap: break-word;
  word-break: break-word;
}
.markdown-content :deep(img),
.raw-content :deep(img) {
  max-width: 100%;
  height: auto;
}
.markdown-content :deep(pre),
.raw-content :deep(pre) {
  overflow-x: auto;
  max-width: 100%;
}
.markdown-content :deep(table),
.raw-content :deep(table) {
  display: block;
  overflow-x: auto;
  max-width: 100%;
}
.markdown-content :deep(h1),
.markdown-content :deep(h2),
.markdown-content :deep(h3) {
  margin-top: 1.5em;
  margin-bottom: 0.5em;
  font-weight: 600;
  color: #1e293b;
}
.markdown-content :deep(h2) {
  font-size: 1.25em;
  border-bottom: 1px solid #e2e8f0;
  padding-bottom: 0.3em;
}
.markdown-content :deep(p) {
  margin-bottom: 1em;
  line-height: 1.7;
}
.markdown-content :deep(ul),
.markdown-content :deep(ol) {
  margin-bottom: 1em;
  padding-left: 1.5em;
}
.markdown-content :deep(li) {
  margin-bottom: 0.5em;
}
.markdown-content :deep(code) {
  background: #f1f5f9;
  padding: 0.2em 0.4em;
  border-radius: 0.25em;
  font-size: 0.9em;
  color: #e11d48;
  font-family: 'Monaco', 'Menlo', monospace;
}
.markdown-content :deep(pre) {
  background: #1e293b;
  color: #e2e8f0;
  padding: 1em;
  border-radius: 0.5em;
  overflow-x: auto;
  margin-bottom: 1em;
}
.markdown-content :deep(pre code) {
  background: transparent;
  padding: 0;
  color: inherit;
}
.markdown-content :deep(a) {
  color: #6366f1;
  text-decoration: underline;
}
.markdown-content :deep(a:hover) {
  color: #4f46e5;
}
.markdown-content :deep(blockquote) {
  border-left: 4px solid #e2e8f0;
  padding-left: 1em;
  margin-left: 0;
  color: #64748b;
  font-style: italic;
}
.markdown-content :deep(strong) {
  font-weight: 600;
  color: #1e293b;
}
.raw-content :deep(p) {
  margin-bottom: 1em;
  line-height: 1.7;
}
.raw-content :deep(h1),
.raw-content :deep(h2),
.raw-content :deep(h3),
.raw-content :deep(h4) {
  margin-top: 1.5em;
  margin-bottom: 0.5em;
  font-weight: 600;
  color: #1e293b;
}
.raw-content :deep(a) {
  color: #6366f1;
  text-decoration: underline;
}
.raw-content :deep(a:hover) {
  color: #4f46e5;
}
.raw-content :deep(img) {
  max-width: 100%;
  height: auto;
  border-radius: 0.5em;
  margin: 1em 0;
}
.raw-content :deep(ul),
.raw-content :deep(ol) {
  margin-bottom: 1em;
  padding-left: 1.5em;
}
.raw-content :deep(li) {
  margin-bottom: 0.5em;
}
.raw-content :deep(blockquote) {
  border-left: 4px solid #e2e8f0;
  padding-left: 1em;
  margin-left: 0;
  color: #64748b;
  font-style: italic;
}
.raw-content :deep(pre) {
  background: #1e293b;
  color: #e2e8f0;
  padding: 1em;
  border-radius: 0.5em;
  overflow-x: auto;
  margin-bottom: 1em;
}
.raw-content :deep(table) {
  width: 100%;
  border-collapse: collapse;
  margin-bottom: 1em;
}
.raw-content :deep(th),
.raw-content :deep(td) {
  border: 1px solid #e2e8f0;
  padding: 0.5em 0.75em;
  text-align: left;
}
.raw-content :deep(th) {
  background: #f8fafc;
  font-weight: 600;
}
</style>
