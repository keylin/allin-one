<script setup>
import { ref, computed, watch, watchEffect, toRef, onBeforeUnmount } from 'vue'
import { getContent, toggleLead } from '@/api/content'
import { useScrollLock } from '@/composables/useScrollLock'
import { useContentChat } from '@/composables/useContentChat'
import { useDoubleTapClose } from '@/composables/useDoubleTapClose'
import { useToast } from '@/composables/useToast'
import ChatPanel from '@/components/feed/chat-panel.vue'
import JudgmentBadge from '@/components/common/judgment-badge.vue'
import TranslateToggle from '@/components/common/translate-toggle.vue'
import { useBodyTranslation } from '@/composables/useBodyTranslation'
import MarkdownIt from 'markdown-it'
import DOMPurify from 'dompurify'
import dayjs from 'dayjs'
import { formatTimeFull } from '@/utils/time'
import PodcastPlayer from '@/components/podcast-player.vue'
import VideoPlayer from '@/components/video-player.vue'
import IframeVideoPlayer from '@/components/iframe-video-player.vue'
import ImageLightbox from '@/components/image-lightbox.vue'

const props = defineProps({
  visible: Boolean,
  contentId: String,
  hasPrev: { type: Boolean, default: false },
  hasNext: { type: Boolean, default: false },
  currentIndex: { type: Number, default: -1 },
  totalCount: { type: Number, default: 0 },
  // 父组件接管收藏态（如收藏页打开晋升后的 doc，收藏态在原 post 上）；null 表示读取条目自身
  favorited: { type: Boolean, default: null },
})

const emit = defineEmits(['close', 'favorite', 'note', 'prev', 'next'])
useScrollLock(toRef(props, 'visible'))

const { warning: toastWarning } = useToast()
const videoPlayerRef = ref(null)

const modalCardRef = ref(null)

// 移动端：双击关闭
const modalScrollRef = ref(null)
useDoubleTapClose(modalScrollRef, { onClose: () => emit('close') })

const content = ref(null)
const loading = ref(false)
const transitioning = ref(false)
const videoPlayerFailed = ref(false)
const contentViewMode = ref('best') // 'best' | 'processed' | 'raw'

// --- Chat composable ---
const {
  chatMessages,
  chatInput,
  chatStreaming,
  chatLoading: chatHistoryLoading,
  chatMessagesEndRef,
  cancelChat,
  loadHistory,
  clearHistory,
  sendChat,
  handleChatKeydown,
  renderChatMarkdown,
} = useContentChat({
  getContentId: () => props.contentId,
})

// DOMPurify: 所有链接强制新窗口打开，图片加 referrerpolicy
DOMPurify.addHook('afterSanitizeAttributes', (node) => {
  if (node.tagName === 'A') {
    node.setAttribute('target', '_blank')
    node.setAttribute('rel', 'noopener noreferrer')
  }
  if (node.tagName === 'IMG') {
    node.setAttribute('referrerpolicy', 'no-referrer')
  }
})

// 初始化 Markdown 解析器
const md = new MarkdownIt({
  html: true,
  linkify: true,
  typographer: true,
  breaks: true,
})

// --- Lightbox 图片浏览器 ---
const lightboxVisible = ref(false)
const lightboxImages = ref([])
const lightboxIndex = ref(0)

function handleContentDblClick(e) {
  const img = e.target.closest('img')
  if (!img) return
  e.preventDefault()

  const container = e.currentTarget
  const allImgs = Array.from(container.querySelectorAll('img'))
    .map(el => el.src)
    .filter(src => src && !src.startsWith('data:'))
  if (!allImgs.length) return

  lightboxImages.value = allImgs
  const idx = allImgs.indexOf(img.src)
  lightboxIndex.value = idx >= 0 ? idx : 0
  lightboxVisible.value = true
}

// 键盘导航 — watchEffect 自动清理，避免事件泄漏
watchEffect((onCleanup) => {
  if (props.visible) {
    const handler = (e) => {
      if (lightboxVisible.value) return // Lightbox handles its own keys
      if (['INPUT', 'TEXTAREA'].includes(e.target.tagName)) return
      if (e.key === 'ArrowLeft' && props.hasPrev) {
        e.preventDefault()
        emit('prev')
      } else if (e.key === 'ArrowRight' && props.hasNext) {
        e.preventDefault()
        emit('next')
      }
    }
    document.addEventListener('keydown', handler)
    onCleanup(() => document.removeEventListener('keydown', handler))
  }
})

// 监听 contentId 变化，加载数据
watch(() => props.contentId, async (newId) => {
  if (newId && props.visible) {
    contentViewMode.value = 'best'
    transitioning.value = true
    await loadContent()
    loadHistory(newId)
    transitioning.value = false
  }
}, { immediate: true })

// 弹窗打开时始终重新加载（修复切换 tab 后 contentId 未变的情况）
watch(() => props.visible, async (val) => {
  if (val && props.contentId) {
    // 后台播放的接管/移交由播放器组件自行处理：
    // - 播客：PodcastPlayer 直接读写全局 playerStore，弹窗开关不影响播放
    // - 视频：VideoPlayer init 时从全局进度续播，destroy 时若仍在播放则自动 handoff
    transitioning.value = true
    await loadContent()
    loadHistory(props.contentId)
    transitioning.value = false
  } else if (!val) {
    cancelChat()
  }
})

async function loadContent() {
  if (!props.contentId) return

  loading.value = true
  videoPlayerFailed.value = false
  try {
    const res = await getContent(props.contentId)
    if (res.code === 0) {
      content.value = res.data
    }
  } finally {
    loading.value = false
  }
}

// 详情头来源：doc 的源恒为"文档库"（冗余），晋升 doc 显示原帖来源，导入 doc 不显示
const headerSource = computed(() => {
  const c = content.value
  if (!c) return null
  if (c.kind === 'doc') return c.derived_from_source_name || null
  return c.source_name || null
})

// 渲染分析结果为 Markdown
const renderedAnalysis = computed(() => {
  if (!content.value?.analysis_result) return ''

  const analysis = content.value.analysis_result

  // 如果 analysis 是对象，转为 Markdown
  if (typeof analysis === 'object') {
    let markdown = ''

    if (analysis.summary) {
      markdown += `## 摘要\n\n${analysis.summary}\n\n`
    }

    if (analysis.tags && Array.isArray(analysis.tags)) {
      markdown += `**标签:** ${analysis.tags.join(', ')}\n\n`
    }

    if (analysis.sentiment) {
      markdown += `**情感:** ${analysis.sentiment}\n\n`
    }

    if (analysis.category) {
      markdown += `**分类:** ${analysis.category}\n\n`
    }

    // 其他字段
    for (const [key, value] of Object.entries(analysis)) {
      if (!['summary', 'tags', 'sentiment', 'category'].includes(key)) {
        markdown += `**${key}:** ${value}\n\n`
      }
    }

    return md.render(markdown)
  }

  // 如果是字符串，直接渲染
  return md.render(String(analysis))
})

// 渲染正文内容为 HTML / Markdown
const renderedContent = computed(() => {
  if (!content.value?.body) return ''

  const text = content.value.body
  if (/<[a-z][\s\S]*>/i.test(text)) {
    return DOMPurify.sanitize(text, {
      ALLOWED_TAGS: [
        'p', 'br', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6',
        'a', 'img', 'ul', 'ol', 'li', 'blockquote', 'pre', 'code',
        'em', 'strong', 'b', 'i', 'u', 's', 'del', 'sub', 'sup', 'hr',
        'table', 'thead', 'tbody', 'tr', 'td', 'th', 'caption',
        'figure', 'figcaption', 'div', 'span',
      ],
      ALLOWED_ATTR: ['href', 'src', 'alt', 'title', 'width', 'height', 'target', 'rel', 'class', 'referrerpolicy'],
      ADD_ATTR: ['target', 'referrerpolicy'],
      FORBID_TAGS: ['script', 'style', 'iframe', 'object', 'embed', 'form', 'input', 'textarea', 'select'],
    })
  }

  return DOMPurify.sanitize(md.render(text))
})

// 从 raw_data 提取 RSS 原文 HTML 并 sanitize
const renderedRawContent = computed(() => {
  if (!content.value?.raw_data) return ''

  try {
    const raw = typeof content.value.raw_data === 'string'
      ? JSON.parse(content.value.raw_data)
      : content.value.raw_data
    if (!raw || typeof raw !== 'object') return ''

    // 优先 content[0].value（完整 HTML），其次 summary
    let html = ''
    if (Array.isArray(raw.content) && raw.content.length > 0) {
      const first = raw.content[0]
      html = typeof first === 'object' ? (first.value || '') : String(first)
    }
    if (!html) {
      html = raw.summary || raw.description || ''
    }

    if (!html.trim()) return ''

    if (!/<[a-z][\s\S]*>/i.test(html)) {
      return DOMPurify.sanitize(md.render(html))
    }

    // DOMPurify sanitize — 只允许安全标签
    return DOMPurify.sanitize(html, {
      ALLOWED_TAGS: [
        'p', 'br', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6',
        'a', 'img', 'ul', 'ol', 'li', 'blockquote', 'pre', 'code',
        'em', 'strong', 'b', 'i', 'u', 's', 'del', 'sub', 'sup', 'hr',
        'table', 'thead', 'tbody', 'tr', 'td', 'th', 'caption',
        'figure', 'figcaption', 'video', 'source', 'audio',
        'div', 'span',
      ],
      ALLOWED_ATTR: ['href', 'src', 'alt', 'title', 'width', 'height', 'target', 'rel', 'class', 'referrerpolicy'],
      ADD_ATTR: ['target', 'referrerpolicy'],
      FORBID_TAGS: ['script', 'style', 'iframe', 'object', 'embed', 'form', 'input', 'textarea', 'select'],
    })
  } catch {
    return ''
  }
})

// raw_data 中是否有可渲染的原文（用于控制显示逻辑）
const hasRawContent = computed(() => renderedRawContent.value.length > 0)

// 音频 Asset
const audioMedia = computed(() => {
  return content.value?.assets?.find(a => (a.mime || '').startsWith('audio/') && a.url)
})

const audioPlayUrl = computed(() => audioMedia.value?.url || '')

const savedPlaybackPos = computed(() => {
  const pos = content.value?.state?.extra?.position
  if (typeof pos === 'number') return pos
  if (pos && typeof pos === 'object' && typeof pos.seconds === 'number') return pos.seconds
  return 0
})

// 解析 raw_data 中的播客元数据
const parsedRawData = computed(() => {
  if (!content.value?.raw_data) return null
  try {
    const raw = typeof content.value.raw_data === 'string'
      ? JSON.parse(content.value.raw_data)
      : content.value.raw_data
    return raw && typeof raw === 'object' ? raw : null
  } catch { return null }
})

const podcastMeta = computed(() => parsedRawData.value?.podcast_meta || null)
const itunesMeta = computed(() => parsedRawData.value?.itunes || null)

// 已落地的视频 Asset
const downloadedVideo = computed(() => {
  return content.value?.assets?.find(a => (a.mime || '').startsWith('video/') && a.state === 'landed' && a.url)
})

// 本地播放失败时回退到嵌入播放
function onVideoPlayerError() {
  videoPlayerFailed.value = true
  const isCodecError = videoPlayerRef.value?.errorType === 'codec'
  const message = isCodecError
    ? '视频编码不兼容，已切换为在线播放'
    : '本地播放失败，已切换为在线播放'
  toastWarning(message, { duration: 4000 })
}

// 任意视频 Asset（用于状态提示）
const anyVideoMedia = computed(() => {
  return content.value?.assets?.find(a => (a.mime || '').startsWith('video/'))
})

// 从 content.url / raw_data / assets 提取可嵌入的视频 URL（Bilibili / YouTube）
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

// 当前展示的正文 HTML
const displayedBodyHtml = computed(() => {
  const mode = contentViewMode.value
  if (mode === 'raw' && hasRawContent.value) return renderedRawContent.value
  if (mode === 'processed' && content.value?.body) return renderedContent.value
  if (content.value?.body) return renderedContent.value
  if (hasRawContent.value) return renderedRawContent.value
  return ''
})

const hasBothVersions = computed(() => {
  return !!content.value?.body && hasRawContent.value
})

// 阅读辅助翻译（D41）：桌面 Chrome 本地译中文对照，译文不入库
const bodyRef = ref(null)
const tr = useBodyTranslation({
  containerRef: bodyRef,
  html: () => (props.visible ? displayedBodyHtml.value : ''),
  title: () => (props.visible ? content.value?.title || '' : ''),
  itemKey: () => (props.visible ? content.value?.id || '' : ''),
})

const currentViewLabel = computed(() => {
  if (contentViewMode.value === 'raw') return '原文'
  if (contentViewMode.value === 'processed') return '处理版'
  return content.value?.body ? '处理版' : '原文'
})

function toggleContentView() {
  if (contentViewMode.value === 'raw' || (contentViewMode.value === 'best' && !content.value?.body)) {
    contentViewMode.value = 'processed'
  } else {
    contentViewMode.value = 'raw'
  }
}

const isFavorited = computed(() =>
  props.favorited !== null ? props.favorited : !!content.value?.is_favorited,
)

// 独立文件条目（如收藏提升出的图片）没有正文，直接展示图片资源本身
const fileImages = computed(() => {
  if (content.value?.kind !== 'file') return []
  return (content.value.assets || []).filter(a => (a.mime || '').startsWith('image/') && a.url)
})

function handleFavorite() {
  if (!props.contentId) return
  emit('favorite', props.contentId)
  if (props.favorited === null && content.value) content.value.is_favorited = !content.value.is_favorited
}

async function handleToggleLead() {
  if (!content.value?.id) return
  const prev = content.value.is_lead
  content.value.is_lead = !prev
  try {
    const res = await toggleLead(content.value.id)
    if (res.code === 0) content.value.is_lead = res.data.is_lead
    else content.value.is_lead = prev
  } catch {
    content.value.is_lead = prev
  }
}

function formatTime(t) {
  return formatTimeFull(t)
}

</script>

<template>
  <Transition
    enter-active-class="transition-all duration-200 ease-out"
    enter-from-class="opacity-0"
    enter-to-class="opacity-100"
    leave-active-class="transition-all duration-150 ease-in"
    leave-from-class="opacity-100"
    leave-to-class="opacity-0"
  >
    <div
      v-if="visible"
      class="fixed inset-0 z-50 md:flex md:items-center md:justify-center md:bg-slate-900/40 md:backdrop-blur-sm md:p-4"
      @click.self="emit('close')"
    >
      <div ref="modalCardRef" class="bg-white md:rounded-2xl shadow-2xl md:max-w-4xl w-full h-full md:h-auto md:max-h-[90vh] overflow-hidden flex flex-col">
        <!-- Header -->
        <div class="flex items-start justify-between p-3 sm:p-4 md:p-6 border-b border-slate-100">
          <div class="flex-1 min-w-0 pr-2 md:pr-4">
            <h2 class="text-base md:text-xl font-bold text-slate-900 mb-1 line-clamp-2">{{ content?.title || '内容详情' }}</h2>
            <p v-if="tr.titleZh && tr.showTranslation" class="text-sm md:text-base text-slate-500 mb-1.5" translate="no">{{ tr.titleZh }}</p>
            <div class="flex items-center gap-1.5 md:gap-3 text-sm md:text-xs text-slate-400 flex-wrap">
              <span v-if="content?.author" class="font-medium text-slate-500">{{ content.author }}</span>
              <span v-if="headerSource" :title="content?.kind === 'doc' ? '原始来源' : '来源'" class="font-medium text-slate-500">{{ headerSource }}</span>
              <span v-if="content?.published_at" title="发布时间">发布于 {{ formatTime(content.published_at) }}</span>
              <span v-if="content?.collected_at" title="采集时间" class="text-slate-400/80">采集于 {{ formatTime(content.collected_at) }}</span>
            </div>
          </div>
          <button
            @click="emit('close')"
            class="flex-shrink-0 p-2.5 md:p-2 text-slate-400 hover:text-slate-600 hover:bg-slate-50 rounded-lg transition-colors"
          >
            <svg class="w-5 h-5" fill="none" stroke="currentColor" viewBox="0 0 24 24" stroke-width="2">
              <path stroke-linecap="round" stroke-linejoin="round" d="M6 18L18 6M6 6l12 12" />
            </svg>
          </button>
        </div>

        <!-- Content -->
        <div ref="modalScrollRef" class="flex-1 overflow-y-auto overscroll-contain p-3 md:p-6">
          <div v-if="loading" class="flex items-center justify-center py-16">
            <svg class="w-8 h-8 animate-spin text-slate-200" fill="none" viewBox="0 0 24 24">
              <circle class="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" stroke-width="4"></circle>
              <path class="opacity-75" fill="currentColor" d="M4 12a8 8 0 018-8V0C5.373 0 0 5.373 0 12h4z"></path>
            </svg>
          </div>

          <div
            v-else-if="content"
            class="space-y-6 transition-opacity duration-150"
            :class="transitioning ? 'opacity-0' : 'opacity-100'"
          >

            <!-- 视频：已落地 → 本地播放（失败则回退嵌入） -->
            <VideoPlayer
              v-if="downloadedVideo && !videoPlayerFailed"
              ref="videoPlayerRef"
              :key="'vp-' + content.id"
              :content-id="content.id"
              :video-url="downloadedVideo.url"
              :poster-url="content.cover_url || ''"
              :title="content.title || '视频播放'"
              :saved-position="savedPlaybackPos"
              @error="onVideoPlayerError"
            />
            <!-- 视频：可嵌入 → iframe 播放 -->
            <IframeVideoPlayer
              v-else-if="embeddableVideoUrl"
              :key="'ifp-' + content.id"
              :video-url="embeddableVideoUrl"
              :title="content.title || '视频播放'"
            />
            <!-- 视频：未落地且无嵌入源 → 状态提示 -->
            <div
              v-else-if="anyVideoMedia"
              class="bg-slate-100 rounded-xl p-6 flex items-center justify-center"
              style="aspect-ratio: 16/9"
            >
              <div class="text-center text-slate-400">
                <svg class="w-10 h-10 mx-auto mb-2" fill="none" stroke="currentColor" viewBox="0 0 24 24" stroke-width="1.5">
                  <path stroke-linecap="round" stroke-linejoin="round" d="m15.75 10.5 4.72-4.72a.75.75 0 0 1 1.28.53v11.38a.75.75 0 0 1-1.28.53l-4.72-4.72M4.5 18.75h9a2.25 2.25 0 0 0 2.25-2.25v-9a2.25 2.25 0 0 0-2.25-2.25h-9A2.25 2.25 0 0 0 2.25 7.5v9a2.25 2.25 0 0 0 2.25 2.25Z" />
                </svg>
                <p class="text-sm font-medium">{{ anyVideoMedia.meta?.error ? '视频下载失败' : '视频待落地...' }}</p>
              </div>
            </div>

            <!-- 播客音频播放器 -->
            <PodcastPlayer
              v-if="audioMedia"
              :key="'ap-' + content.id"
              :audio-url="audioPlayUrl"
              :title="content.title"
              :artwork-url="content.cover_url || podcastMeta?.artwork_url || itunesMeta?.image || ''"
              :duration="itunesMeta?.duration || ''"
              :episode="itunesMeta?.episode || ''"
              :content-id="content.id"
              :playback-position="savedPlaybackPos"
            />

            <!-- 独立图片文件 -->
            <div v-if="fileImages.length" class="space-y-3" @dblclick="handleContentDblClick">
              <img
                v-for="a in fileImages"
                :key="a.id"
                :src="a.url"
                :alt="content.title || a.filename || ''"
                class="block max-w-full max-h-[70vh] mx-auto rounded-xl border border-slate-100 cursor-zoom-in"
              />
            </div>

            <!-- the-one 研判回流结论 -->
            <JudgmentBadge v-if="content.latest_judgment" :judgment="content.latest_judgment" variant="callout" />

            <!-- AI 分析结果 -->
            <div v-if="content.analysis_result" class="bg-gradient-to-r from-indigo-50 to-purple-50 rounded-xl p-4 md:p-6 border border-indigo-100">
              <h3 class="text-base font-semibold text-slate-900 mb-4 flex items-center gap-2">
                <svg class="w-5 h-5 text-indigo-600" fill="none" stroke="currentColor" viewBox="0 0 24 24" stroke-width="2">
                  <path stroke-linecap="round" stroke-linejoin="round" d="M9.663 17h4.673M12 3v1m6.364 1.636l-.707.707M21 12h-1M4 12H3m3.343-5.657l-.707-.707m2.828 9.9a5 5 0 117.072 0l-.548.547A3.374 3.374 0 0014 18.469V19a2 2 0 11-4 0v-.531c0-.895-.356-1.754-.988-2.386l-.548-.547z" />
                </svg>
                AI 分析
              </h3>
              <div class="prose prose-sm max-w-none markdown-content" v-html="renderedAnalysis"></div>
            </div>

            <!-- 正文内容（智能选择最佳版本） -->
            <div v-if="displayedBodyHtml" class="bg-slate-50 rounded-xl p-4 md:p-6 relative">
              <div v-if="hasBothVersions" class="absolute top-4 right-4 z-10">
                <button
                  class="inline-flex items-center gap-1.5 px-3 py-1 text-xs font-medium rounded-lg border border-slate-200 text-slate-500 hover:text-slate-700 hover:border-slate-300 bg-white transition-all shadow-sm"
                  @click="toggleContentView"
                >
                  <svg class="w-3.5 h-3.5" fill="none" stroke="currentColor" viewBox="0 0 24 24" stroke-width="2">
                    <path stroke-linecap="round" stroke-linejoin="round" d="M7.5 21L3 16.5m0 0L7.5 12M3 16.5h13.5m0-13.5L21 7.5m0 0L16.5 12M21 7.5H7.5" />
                  </svg>
                  {{ currentViewLabel === '处理版' ? '查看原文' : '查看处理版' }}
                </button>
              </div>
              <div ref="bodyRef" class="prose prose-sm max-w-none markdown-content text-slate-700" :class="{ 'zh-tr-hidden': !tr.showTranslation, 'pt-6': hasBothVersions }" v-html="displayedBodyHtml" @dblclick="handleContentDblClick"></div>
            </div>

            <!-- 图片浏览器 Lightbox -->
            <ImageLightbox
              :visible="lightboxVisible"
              :images="lightboxImages"
              :start-index="lightboxIndex"
              @close="lightboxVisible = false"
            />

            <!-- AI 对话 -->
            <ChatPanel
              :messages="chatMessages.map(m => ({ ...m, renderedContent: m.role === 'assistant' ? renderChatMarkdown(m.content || '') : '' }))"
              :loading="chatStreaming"
              :input="chatInput"
            >
              <template #messages-end>
                <div ref="chatMessagesEndRef"></div>
              </template>
            </ChatPanel>

          </div>
        </div>

        <!-- Chat input -->
        <div v-if="content" class="px-3 py-2.5 md:px-6 md:py-3 border-t border-slate-100 shrink-0 bg-white">
          <div class="flex items-end gap-2">
            <button
              v-if="chatMessages.length > 0"
              class="shrink-0 p-2 rounded-xl text-slate-400 hover:text-red-500 hover:bg-red-50 transition-all"
              title="清除对话"
              @click="clearHistory"
            >
              <svg class="w-4 h-4" fill="none" stroke="currentColor" viewBox="0 0 24 24" stroke-width="2">
                <path stroke-linecap="round" stroke-linejoin="round" d="M14.74 9l-.346 9m-4.788 0L9.26 9m9.968-3.21c.342.052.682.107 1.022.166m-1.022-.165L18.16 19.673a2.25 2.25 0 01-2.244 2.077H8.084a2.25 2.25 0 01-2.244-2.077L4.772 5.79m14.456 0a48.108 48.108 0 00-3.478-.397m-12 .562c.34-.059.68-.114 1.022-.165m0 0a48.11 48.11 0 013.478-.397m7.5 0v-.916c0-1.18-.91-2.164-2.09-2.201a51.964 51.964 0 00-3.32 0c-1.18.037-2.09 1.022-2.09 2.201v.916m7.5 0a48.667 48.667 0 00-7.5 0" />
              </svg>
            </button>
            <textarea
              v-model="chatInput"
              :disabled="chatStreaming"
              rows="1"
              class="flex-1 resize-none rounded-xl border border-slate-200 bg-slate-50 px-4 py-2 text-[16px] md:text-sm text-slate-700 placeholder-slate-400 focus:outline-none focus:ring-2 focus:ring-indigo-500/20 focus:border-indigo-300 transition-all disabled:opacity-50 max-h-[6rem] overflow-y-auto"
              placeholder="讨论这篇内容..."
              @keydown="handleChatKeydown"
              @input="e => { e.target.style.height = 'auto'; e.target.style.height = Math.min(e.target.scrollHeight, 96) + 'px' }"
            ></textarea>
            <button
              class="shrink-0 p-2 rounded-xl bg-indigo-600 text-white hover:bg-indigo-700 transition-all disabled:opacity-40 disabled:cursor-not-allowed"
              :disabled="!chatInput.trim() || chatStreaming"
              @click="sendChat"
            >
              <svg class="w-4 h-4" fill="none" stroke="currentColor" viewBox="0 0 24 24" stroke-width="2">
                <path stroke-linecap="round" stroke-linejoin="round" d="M6 12L3.269 3.126A59.768 59.768 0 0121.485 12 59.77 59.77 0 013.27 20.876L5.999 12zm0 0h7.5" />
              </svg>
            </button>
          </div>
        </div>

        <!-- Footer -->
        <div class="flex items-center justify-between px-3 py-2.5 md:p-6 border-t border-slate-100">
          <div class="flex items-center gap-1 md:gap-2">
            <button
              v-if="content"
              class="px-2.5 md:px-3.5 py-1.5 md:py-2 text-xs md:text-sm font-medium rounded-lg transition-colors"
              :class="content.is_lead ? 'text-indigo-700 bg-indigo-50 hover:bg-indigo-100' : 'text-slate-500 hover:bg-slate-100'"
              @click="handleToggleLead"
            >
              {{ content.is_lead ? '★ 已标线索' : '打线索' }}
            </button>
            <button
              v-if="content"
              class="px-2.5 md:px-4 py-1.5 md:py-2 text-xs md:text-sm font-medium rounded-lg transition-colors"
              :class="isFavorited ? 'text-amber-600 hover:bg-amber-50' : 'text-slate-500 hover:bg-slate-100'"
              @click="handleFavorite"
            >
              {{ isFavorited ? '取消收藏' : '收藏' }}
            </button>
            <TranslateToggle v-if="content" :tr="tr" />
          </div>

          <!-- 位置指示器 + 导航 -->
          <div v-if="totalCount > 0" class="flex items-center gap-0.5">
            <button
              :disabled="!hasPrev"
              class="p-1 md:p-1.5 rounded-md transition-colors"
              :class="hasPrev ? 'text-slate-400 hover:text-slate-600 hover:bg-slate-100' : 'opacity-30 cursor-not-allowed text-slate-300'"
              title="上一篇 (←)"
              @click="emit('prev')"
            >
              <svg class="w-3.5 h-3.5" fill="none" stroke="currentColor" viewBox="0 0 24 24" stroke-width="2">
                <path stroke-linecap="round" stroke-linejoin="round" d="M15.75 19.5L8.25 12l7.5-7.5" />
              </svg>
            </button>
            <span class="text-[10px] md:text-xs text-slate-400 tabular-nums px-1">{{ currentIndex + 1 }}/{{ totalCount }}</span>
            <button
              :disabled="!hasNext"
              class="p-1 md:p-1.5 rounded-md transition-colors"
              :class="hasNext ? 'text-slate-400 hover:text-slate-600 hover:bg-slate-100' : 'opacity-30 cursor-not-allowed text-slate-300'"
              title="下一篇 (→)"
              @click="emit('next')"
            >
              <svg class="w-3.5 h-3.5" fill="none" stroke="currentColor" viewBox="0 0 24 24" stroke-width="2">
                <path stroke-linecap="round" stroke-linejoin="round" d="M8.25 4.5l7.5 7.5-7.5 7.5" />
              </svg>
            </button>
          </div>

          <button
            @click="emit('close')"
            class="px-2.5 md:px-4 py-1.5 md:py-2 text-xs md:text-sm font-medium text-slate-600 hover:bg-slate-50 rounded-lg transition-colors"
          >
            关闭
          </button>
        </div>
      </div>
    </div>
  </Transition>
</template>

<style scoped>
/* 图片双击放大提示 */
.markdown-content :deep(img) {
  max-width: 100%;
  height: auto;
  cursor: zoom-in;
}

/* Markdown 内容样式 */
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

/* RSS 原文内容样式 */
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
