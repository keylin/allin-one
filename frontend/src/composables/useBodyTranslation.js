// 阅读辅助翻译（D41）：调用 Chrome 内置 Translator / LanguageDetector API 在本机把外文正文译成中文。
// - 只做桌面重阅读辅助：译文不回写后端、不进系统，仅存于当前页面内存；移动端视口不启用。
// - 浏览器不支持（Safari / Firefox / 移动端）或非安全上下文时整体隐藏，不影响阅读。
// - 按段落（叶子块）逐段单并发翻译，优先翻译视口内可见段落；译文以 `.zh-tr` 追加在原段落内形成对照。
import { ref, computed, reactive, watch, nextTick, onBeforeUnmount, unref } from 'vue'

const TARGET_LANG = 'zh'
const PREF_KEY = 'reader.translate.enabled'
const BLOCK_SELECTOR = 'p, li, h1, h2, h3, h4, h5, h6, blockquote, td, th, figcaption, dt, dd, div, pre.whitespace-pre-wrap'
const SKIP_SELECTOR = 'pre:not(.whitespace-pre-wrap), code, kbd, samp, script, style, svg, .zh-tr'
const MAX_CACHE = 3000

export const translationSupported =
  typeof window !== 'undefined' && window.isSecureContext && 'Translator' in window

const cache = new Map()
const translatorPool = new Map() // sourceLang -> Promise<Translator>
let detectorPromise = null

const isAvailReady = (a) => a === 'available' || a === 'readily'
const isAvailUnsupported = (a) => a === 'unavailable' || a === 'no'

function isMobileViewport() {
  return typeof window !== 'undefined' && !!window.matchMedia?.('(max-width: 767px)').matches
}

function cacheSet(key, value) {
  if (cache.size >= MAX_CACHE) cache.delete(cache.keys().next().value)
  cache.set(key, value)
}

function normalizeLang(raw) {
  if (!raw || raw === 'und') return 'und'
  const lower = String(raw).trim().toLowerCase()
  if (lower.startsWith('zh')) return 'zh'
  return lower.split('-')[0]
}

function scriptStats(text) {
  return {
    han: (text.match(/[\u4e00-\u9fff]/g) || []).length,
    kana: (text.match(/[\u3040-\u30ff]/g) || []).length,
    hangul: (text.match(/[\uac00-\ud7af]/g) || []).length,
    latin: (text.match(/[A-Za-z\u00c0-\u024f]/g) || []).length,
  }
}

function heuristicLang(text) {
  const s = scriptStats(text)
  const total = s.han + s.kana + s.hangul + s.latin
  if (!total) return 'und'
  if (s.kana > total * 0.05) return 'ja'
  if (s.hangul > total * 0.1) return 'ko'
  if (s.han / total > 0.3) return 'zh'
  return 'en'
}

function isMostlyChinese(text) {
  return heuristicLang(text) === 'zh'
}

async function detectLanguage(text) {
  const guess = heuristicLang(text)
  if (guess === 'zh' || guess === 'und') return guess
  if (!('LanguageDetector' in window)) return guess
  try {
    if (!detectorPromise) {
      detectorPromise = (async () => {
        const avail = await window.LanguageDetector.availability()
        if (isAvailUnsupported(avail)) return null
        if (!isAvailReady(avail) && !navigator.userActivation?.isActive) return null
        return window.LanguageDetector.create()
      })()
    }
    const detector = await detectorPromise
    if (!detector) {
      detectorPromise = null
      return guess
    }
    const [top] = await detector.detect(text)
    if (top && top.detectedLanguage && top.detectedLanguage !== 'und' && top.confidence >= 0.5) {
      return normalizeLang(top.detectedLanguage)
    }
  } catch {
    detectorPromise = null
  }
  return guess
}

async function translatorAvailability(lang) {
  try {
    return await window.Translator.availability({ sourceLanguage: lang, targetLanguage: TARGET_LANG })
  } catch {
    return 'unavailable'
  }
}

// 必须在用户点击的同步调用栈内首次调用（模型需下载时浏览器要求用户激活）
function getTranslator(lang, onProgress) {
  if (!translatorPool.has(lang)) {
    const p = window.Translator.create({
      sourceLanguage: lang,
      targetLanguage: TARGET_LANG,
      monitor(m) {
        m.addEventListener('downloadprogress', (e) => onProgress?.(e.loaded))
      },
    })
    p.catch(() => translatorPool.delete(lang))
    translatorPool.set(lang, p)
  }
  return translatorPool.get(lang)
}

function extractSourceText(el) {
  if (!el) return ''
  if (!el.querySelector?.('.zh-tr')) return (el.innerText || el.textContent || '').trim()
  const clone = el.cloneNode(true)
  clone.querySelectorAll('.zh-tr').forEach((n) => n.remove())
  return (clone.textContent || '').trim()
}

function collectBlocks(root) {
  if (!root) return []
  const blocks = Array.from(root.querySelectorAll(BLOCK_SELECTOR)).filter((el) => {
    if (el.parentElement?.closest(SKIP_SELECTOR) || el.matches('.zh-tr')) return false
    if (el.querySelector(BLOCK_SELECTOR)) return false // 只取叶子块，避免容器与子段重复翻译
    const text = extractSourceText(el)
    if (text.length < 2 || !/\p{L}/u.test(text) || /^https?:\/\/\S+$/i.test(text)) return false
    return !isMostlyChinese(text)
  })
  if (blocks.length > 0) return blocks
  // 兜底：部分 RSS 摘要为无 <p>/<div> 包裹的纯文本或内联 HTML，直接翻译根容器
  const rootText = extractSourceText(root)
  if (rootText.length >= 2 && /\p{L}/u.test(rootText) && !/^https?:\/\/\S+$/i.test(rootText) && !isMostlyChinese(rootText)) {
    return [root]
  }
  return []
}

function pickNextBlock(remaining) {
  const vh = typeof window !== 'undefined' ? (window.innerHeight || 800) : 800
  for (let i = 0; i < remaining.length; i++) {
    const r = remaining[i].getBoundingClientRect()
    if (r.height > 0 && r.bottom >= -200 && r.top <= vh + 400) {
      return remaining.splice(i, 1)[0]
    }
  }
  return remaining.shift()
}

function attachTranslation(el, text) {
  let node = el.querySelector(':scope > .zh-tr')
  if (!node) {
    node = document.createElement('span')
    node.className = 'zh-tr'
    node.setAttribute('translate', 'no')
    el.appendChild(node)
  }
  node.textContent = text
}

/**
 * @param {object} opts
 * @param {import('vue').Ref<HTMLElement|null>} opts.containerRef  v-html 正文容器
 * @param {() => string} opts.html      正文 HTML（变化即重译）
 * @param {() => string} opts.title     标题
 * @param {() => string} opts.itemKey   条目 ID
 * @param {() => boolean} [opts.disabled] 禁用时（如移动端覆层）跳过翻译
 */
export function useBodyTranslation({ containerRef, html, title, itemKey, disabled }) {
  const status = ref(translationSupported ? 'idle' : 'unsupported')
  const sourceLang = ref('')
  const done = ref(0)
  const total = ref(0)
  const downloadProgress = ref(0)
  const titleZh = ref('')
  const enabled = ref(typeof localStorage !== 'undefined' ? localStorage.getItem(PREF_KEY) !== '0' : true)
  const showTranslation = ref(true)

  const hasToggle = computed(() =>
    ['off', 'needs-download', 'downloading', 'translating', 'done', 'unavailable'].includes(status.value),
  )

  let generation = 0
  let translator = null

  function teardown() {
    generation++
    translator = null
  }

  async function translateText(text, lang) {
    const key = `${lang}|${text}`
    if (cache.has(key)) return cache.get(key)
    const parts = text.split(/\n{2,}/).map((s) => s.trim()).filter(Boolean)
    const out = []
    for (const part of parts) out.push(await translator.translate(part))
    const result = out.join('\n\n')
    cacheSet(key, result)
    return result
  }

  async function run({ userInitiated = false } = {}) {
    teardown()
    const gen = generation
    titleZh.value = ''
    done.value = 0
    total.value = 0
    if (!translationSupported || disabled?.() || isMobileViewport()) {
      status.value = 'unsupported'
      return
    }
    await nextTick()
    if (gen !== generation) return
    const root = unref(containerRef)
    const titleText = (title?.() || '').trim()
    const htmlText = html?.() || ''
    if (!htmlText && !titleText) {
      status.value = 'idle'
      return
    }
    if (htmlText && !root) {
      status.value = 'idle'
      return
    }

    status.value = 'detecting'
    const bodySample = root ? extractSourceText(root).slice(0, 1500) : ''
    const lang = await detectLanguage(`${titleText}\n${bodySample}`)
    if (gen !== generation) return
    sourceLang.value = lang
    if (lang === 'und' || lang.startsWith('zh')) {
      status.value = 'native'
      return
    }
    if (!enabled.value && !userInitiated) {
      status.value = 'off'
      return
    }

    const avail = await translatorAvailability(lang)
    if (gen !== generation) return
    if (isAvailUnsupported(avail)) {
      status.value = 'unavailable'
      return
    }
    if (!isAvailReady(avail) && !translatorPool.has(lang)) {
      status.value = 'needs-download'
      return
    }

    status.value = isAvailReady(avail) ? 'translating' : 'downloading'
    try {
      translator = await getTranslator(lang, (p) => { downloadProgress.value = p })
    } catch {
      if (gen === generation) status.value = 'needs-download'
      return
    }
    if (gen !== generation) return
    status.value = 'translating'
    showTranslation.value = true

    if (titleText && !isMostlyChinese(titleText)) {
      translateText(titleText, lang)
        .then((t) => { if (gen === generation) titleZh.value = t })
        .catch(() => {})
    }

    const remaining = root ? collectBlocks(root) : []
    total.value = remaining.length
    while (remaining.length > 0) {
      if (gen !== generation) return
      const el = pickNextBlock(remaining)
      if (!el || !el.isConnected) {
        done.value++
        continue
      }
      const text = extractSourceText(el)
      if (!text) {
        done.value++
        continue
      }
      try {
        const zh = await translateText(text, lang)
        if (gen !== generation) return
        attachTranslation(el, zh)
      } catch {
        // 单段失败不影响其余段落
      }
      done.value++
    }
    if (gen === generation) status.value = 'done'
  }

  function setEnabled(v) {
    enabled.value = v
    try {
      localStorage.setItem(PREF_KEY, v ? '1' : '0')
    } catch { /* ignore */ }
  }

  // 用户点击：下载模型 / 开启翻译（需在点击同步栈内触发 create）
  function start() {
    setEnabled(true)
    showTranslation.value = true
    const lang = sourceLang.value
    if (lang && !lang.startsWith('zh') && lang !== 'und') {
      downloadProgress.value = 0
      getTranslator(lang, (p) => { downloadProgress.value = p }).catch(() => {})
    }
    run({ userInitiated: true })
  }

  // 用户点击：对照 ⇄ 原文；偏好持久化，关闭后下一篇不再自动翻译
  function toggle() {
    if (status.value === 'off') {
      start()
      return
    }
    showTranslation.value = !showTranslation.value
    setEnabled(showTranslation.value)
  }

  watch(
    [() => unref(containerRef), () => itemKey?.(), () => html?.(), () => Boolean(disabled?.())],
    () => run(),
    { flush: 'post', immediate: true },
  )

  onBeforeUnmount(teardown)

  return reactive({
    status,
    sourceLang,
    done,
    total,
    downloadProgress,
    titleZh,
    showTranslation,
    hasToggle,
    start,
    toggle,
  })
}
