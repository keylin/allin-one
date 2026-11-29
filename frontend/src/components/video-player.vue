<script setup>
import { ref, watch, onMounted, onBeforeUnmount } from 'vue'
import Artplayer from 'artplayer'
import { markContent } from '@/api/content'
import { useToast } from '@/composables/useToast'
import { usePlayerStore } from '@/stores/player'

const props = defineProps({
  contentId: { type: String, required: true },
  videoUrl: { type: String, required: true },
  posterUrl: { type: String, default: '' },
  title: { type: String, default: '视频播放' },
  savedPosition: { type: Number, default: 0 },
})

const emit = defineEmits(['error'])
const { info } = useToast()
const playerStore = usePlayerStore()

const containerRef = ref(null)
const hasError = ref(false)
const errorType = ref('') // 'codec' | 'notfound' | 'unknown'
let art = null
let saveInterval = null

function saveCurrentProgress() {
  if (art && props.contentId) {
    const position = Math.floor(art.currentTime || 0)
    if (position > 0) {
      markContent(props.contentId, { position }).catch(() => {})
    }
  }
}

const isIOS = /iPad|iPhone|iPod/.test(navigator.userAgent)
  || (navigator.platform === 'MacIntel' && navigator.maxTouchPoints > 1)

const isStandalone = window.navigator.standalone === true
  || window.matchMedia('(display-mode: standalone)').matches

function isPIPActive($video) {
  if (document.pictureInPictureElement === $video) return true
  if ($video.webkitPresentationMode === 'picture-in-picture') return true
  return false
}

async function enterPIP($video) {
  if (isIOS && typeof $video.webkitSetPresentationMode === 'function') {
    $video.webkitSetPresentationMode('picture-in-picture')
    return
  }
  if (typeof $video.requestPictureInPicture === 'function') {
    try {
      await $video.requestPictureInPicture()
    } catch {
      if (typeof $video.webkitSetPresentationMode === 'function') {
        $video.webkitSetPresentationMode('picture-in-picture')
      }
    }
  }
}

async function exitPIP($video) {
  if ($video.webkitPresentationMode === 'picture-in-picture') {
    $video.webkitSetPresentationMode('inline')
    return
  }
  if (document.pictureInPictureElement) {
    await document.exitPictureInPicture().catch(() => {})
  }
}

function init() {
  destroy()
  hasError.value = false
  errorType.value = ''
  if (!containerRef.value || !props.contentId || !props.videoUrl) return

  let resumePosition = props.savedPosition
  const isRendered = containerRef.value.getClientRects().length > 0
  if (isRendered && playerStore.isActive(props.contentId, 'video')) {
    resumePosition = Math.floor(playerStore.currentTime) || resumePosition
    playerStore.stop()
  }

  try {
    art = new Artplayer({
      container: containerRef.value,
      url: props.videoUrl,
      poster: props.posterUrl || '',
      title: props.title,
      lang: 'zh-cn',
      volume: 0.8,
      autoplay: false,
      pip: false,
      setting: true,
      playbackRate: true,
      fullscreen: true,
      fullscreenWeb: true,
      aspectRatio: true,
      subtitleOffset: true,
    })

    const $video = art.template.$video
    const canPIP = document.pictureInPictureEnabled
      || typeof $video.webkitSetPresentationMode === 'function'

    if (isIOS && isStandalone) {
      art.controls.add({
        name: 'pip',
        position: 'right',
        index: 30,
        tooltip: '画中画',
        html: art.icons.pip,
        click: () => info('请在 Safari 中打开以使用画中画', { duration: 3000 }),
      })
    } else if (canPIP) {
      art.controls.add({
        name: 'pip',
        position: 'right',
        index: 30,
        tooltip: art.i18n.get('PIP Mode'),
        html: art.icons.pip,
        click: () => {
          if (isPIPActive($video)) {
            exitPIP($video)
          } else {
            enterPIP($video)
          }
        },
      })

      $video.addEventListener('enterpictureinpicture', () => art.emit('pip', true))
      $video.addEventListener('leavepictureinpicture', () => art.emit('pip', false))
      if (typeof $video.webkitSetPresentationMode === 'function') {
        $video.addEventListener('webkitpresentationmodechanged', onWebKitPIPChange)
      }
    }

    art.on('video:error', () => {
      const code = art.template.$video?.error?.code
      if (code === MediaError.MEDIA_ERR_DECODE || code === MediaError.MEDIA_ERR_SRC_NOT_SUPPORTED) {
        errorType.value = 'codec'
      } else if (code === MediaError.MEDIA_ERR_NETWORK) {
        errorType.value = 'notfound'
      } else {
        errorType.value = 'unknown'
      }
      if (!hasError.value) {
        hasError.value = true
        emit('error')
      }
    })
    if (resumePosition > 0) {
      art.once('ready', () => {
        art.currentTime = resumePosition
      })
    }
    saveInterval = setInterval(saveCurrentProgress, 15000)
    document.addEventListener('visibilitychange', onVisChange)
  } catch {
    hasError.value = true
    emit('error')
  }
}

function onWebKitPIPChange() {
  if (art) {
    art.emit('pip', art.template.$video.webkitPresentationMode === 'picture-in-picture')
  }
}

function destroy() {
  if (art?.template?.$video) {
    const $video = art.template.$video
    $video.removeEventListener('webkitpresentationmodechanged', onWebKitPIPChange)
  }

  clearInterval(saveInterval)
  saveInterval = null
  document.removeEventListener('visibilitychange', onVisChange)
  saveCurrentProgress()

  let handoffInfo = null
  if (art && art.playing) {
    handoffInfo = {
      contentId: props.contentId,
      kind: 'video',
      title: props.title,
      streamUrl: props.videoUrl,
      thumbnailUrl: props.posterUrl || '',
      position: art.currentTime || 0,
      pip: art.template?.$video ? isPIPActive(art.template.$video) : false,
    }
  }

  if (art) {
    art.destroy()
    art = null
  }
  if (handoffInfo) playerStore.handoff(handoffInfo)
}

function onVisChange() {
  if (document.visibilityState === 'hidden') saveCurrentProgress()
}

onMounted(() => {
  if (props.contentId && props.videoUrl) init()
})

watch(() => [props.contentId, props.videoUrl], ([newId, newUrl], [oldId, oldUrl]) => {
  if (newId && newUrl && (newId !== oldId || newUrl !== oldUrl)) init()
})

function getCurrentTime() {
  return art?.currentTime ?? 0
}

function isCurrentlyPlaying() {
  return art?.playing ?? false
}

function pausePlayback() {
  if (art) art.pause()
}

defineExpose({ init, destroy, getCurrentTime, isCurrentlyPlaying, pausePlayback, errorType })

onBeforeUnmount(() => {
  destroy()
})
</script>

<template>
  <div class="bg-black rounded-xl overflow-hidden">
    <div ref="containerRef" class="aspect-video" :class="{ 'hidden': hasError }"></div>
    <div v-if="hasError" class="aspect-video flex items-center justify-center bg-slate-900">
      <div class="text-center text-slate-400">
        <svg class="w-10 h-10 mx-auto mb-2" fill="none" stroke="currentColor" viewBox="0 0 24 24" stroke-width="1.5">
          <path stroke-linecap="round" stroke-linejoin="round" d="M12 9v3.75m9-.75a9 9 0 1 1-18 0 9 9 0 0 1 18 0Zm-9 3.75h.008v.008H12v-.008Z" />
        </svg>
        <p class="text-sm font-medium">{{ errorType === 'codec' ? '视频编码不兼容' : errorType === 'notfound' ? '视频文件未找到' : '视频播放失败' }}</p>
      </div>
    </div>
  </div>
</template>
