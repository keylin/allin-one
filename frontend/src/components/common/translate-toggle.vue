<script setup>
// 阅读辅助翻译开关（D41）：状态展示 + 对照/原文切换；浏览器不支持或正文为中文时不渲染
import { computed } from 'vue'

const props = defineProps({
  tr: { type: Object, required: true },
})

const LANG_LABELS = { en: '英语', ja: '日语', ko: '韩语', fr: '法语', de: '德语', es: '西语', ru: '俄语', it: '意语', pt: '葡语' }

const langLabel = computed(() => LANG_LABELS[props.tr.sourceLang] || props.tr.sourceLang || '外文')

const visible = computed(() => ['off', 'needs-download', 'downloading', 'translating', 'done', 'unavailable'].includes(props.tr.status))

const label = computed(() => {
  const t = props.tr
  switch (t.status) {
    case 'off': return '翻译'
    case 'needs-download': return `下载${langLabel.value}翻译模型`
    case 'downloading': return `模型下载 ${Math.round((t.downloadProgress || 0) * 100)}%`
    case 'translating': return t.showTranslation ? `翻译中 ${t.done}/${t.total}` : '原文'
    case 'done': return t.showTranslation ? '对照' : '原文'
    case 'unavailable': return `不支持${langLabel.value}`
    default: return ''
  }
})

const active = computed(() => ['translating', 'done'].includes(props.tr.status) && props.tr.showTranslation)

function onClick() {
  const t = props.tr
  if (t.status === 'needs-download' || t.status === 'off') t.start()
  else if (t.status === 'translating' || t.status === 'done') t.toggle()
}

const tooltip = computed(() => {
  const t = props.tr
  if (t.status === 'unavailable') return `浏览器内置翻译暂不支持 ${langLabel.value} → 中文`
  if (t.status === 'needs-download') return '首次使用需下载浏览器本地翻译模型（仅一次）'
  if (t.status === 'off') return `将${langLabel.value}正文译为中文对照（浏览器本地翻译）`
  return '切换 中英对照 / 仅原文（浏览器本地翻译，仅辅助阅读）'
})
</script>

<template>
  <button
    v-if="visible"
    type="button"
    translate="no"
    class="inline-flex items-center gap-1.5 px-2.5 py-1 text-xs font-medium rounded-lg border transition-all shadow-sm disabled:opacity-60 disabled:cursor-not-allowed"
    :class="active
      ? 'bg-indigo-50 text-indigo-700 border-indigo-200 hover:bg-indigo-100'
      : 'bg-white text-slate-500 border-slate-200 hover:text-slate-700 hover:border-slate-300'"
    :disabled="tr.status === 'unavailable' || tr.status === 'downloading'"
    :title="tooltip"
    @click="onClick"
  >
    <svg class="w-3.5 h-3.5" fill="none" stroke="currentColor" viewBox="0 0 24 24" stroke-width="2">
      <path stroke-linecap="round" stroke-linejoin="round" d="M10.5 21l5.25-11.25L21 21m-9-3h7.5M3 5.621a48.474 48.474 0 016-.371m0 0c1.12 0 2.233.038 3.334.114M9 5.25V3m3.334 2.364C11.176 10.658 7.69 15.08 3 17.502m9.334-12.138c.896.061 1.785.147 2.666.257m-4.589 8.495a18.023 18.023 0 01-3.827-5.802" />
    </svg>
    {{ label }}
  </button>
</template>
