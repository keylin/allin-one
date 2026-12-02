<script setup>
// the-one 研判回流标记：站点只显示 judged 的一句结论与引用路径（D28）
import { computed } from 'vue'

const props = defineProps({
  judgment: { type: Object, default: null },
  variant: { type: String, default: 'inline' }, // inline | callout
})

const verdictStyle = computed(() => {
  const v = (props.judgment?.verdict || '').toLowerCase()
  if (['track', 'follow', '跟踪', 'important', '重要'].includes(v)) return 'bg-violet-100 text-violet-700'
  if (['ignore', 'noise', '忽略', '噪音', 'drop'].includes(v)) return 'bg-slate-100 text-slate-500'
  if (['verify', 'watch', '待验证', '观察'].includes(v)) return 'bg-amber-100 text-amber-700'
  return 'bg-indigo-100 text-indigo-700'
})
</script>

<template>
  <div
    v-if="judgment && variant === 'inline'"
    class="flex items-center gap-1.5 min-w-0 text-[11px] text-violet-700"
    :title="[judgment.text, judgment.tracking_line && `跟踪线: ${judgment.tracking_line}`, judgment.ref && `引用: ${judgment.ref}`].filter(Boolean).join('\n')"
  >
    <span class="shrink-0 inline-flex items-center gap-1 px-1.5 py-0.5 rounded font-medium" :class="verdictStyle">
      <svg class="w-3 h-3" fill="none" stroke="currentColor" viewBox="0 0 24 24" stroke-width="2">
        <path stroke-linecap="round" stroke-linejoin="round" d="M9 12.75L11.25 15 15 9.75M21 12a9 9 0 11-18 0 9 9 0 0118 0z" />
      </svg>
      {{ judgment.verdict || '已研判' }}
    </span>
    <span class="truncate text-slate-500">{{ judgment.text }}</span>
  </div>

  <div
    v-else-if="judgment"
    class="rounded-xl border border-violet-100 bg-violet-50/60 px-4 py-3 text-sm"
  >
    <div class="flex items-center gap-2 mb-1.5">
      <span class="inline-flex items-center gap-1 px-2 py-0.5 rounded-md text-xs font-semibold" :class="verdictStyle">
        {{ judgment.verdict || '已研判' }}
      </span>
      <span class="text-xs text-violet-500">the-one 研判</span>
      <span v-if="judgment.at" class="text-xs text-slate-400 ml-auto">{{ String(judgment.at).slice(0, 16).replace('T', ' ') }}</span>
    </div>
    <p class="text-slate-700 leading-relaxed">{{ judgment.text }}</p>
    <div v-if="judgment.tracking_line || judgment.ref" class="mt-2 flex flex-wrap gap-x-4 gap-y-1 text-xs text-slate-500">
      <span v-if="judgment.tracking_line">跟踪线：<span class="text-slate-700">{{ judgment.tracking_line }}</span></span>
      <span v-if="judgment.ref">引用：<code class="text-violet-700">{{ judgment.ref }}</code></span>
    </div>
  </div>
</template>
