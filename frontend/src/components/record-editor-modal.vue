<script setup>
// 记录类条目（备忘 / 日记 / 文库）的新建与编辑弹层
import { ref, watch, computed } from 'vue'
import { createJournal, createMemo, updateContentRecord } from '@/api/content'
import { importLibraryMarkdown } from '@/api/library'
import { useToast } from '@/composables/useToast'
import { localDateStr } from '@/utils/markdown'

const props = defineProps({
  visible: Boolean,
  kind: { type: String, default: 'journal' }, // journal | note | doc
  record: { type: Object, default: null },     // 传入则为编辑
})
const emit = defineEmits(['close', 'saved'])
const toast = useToast()

const title = ref('')
const body = ref('')
const date = ref(localDateStr())
const tagsInput = ref('')
const saving = ref(false)

const kindLabel = computed(() => ({ journal: '日记', note: '备忘', doc: '文库文章' }[props.kind] || '记录'))
const isEdit = computed(() => !!props.record?.id)

watch(() => props.visible, (v) => {
  if (!v) return
  const r = props.record
  title.value = r?.title || ''
  body.value = r?.body ?? ''
  date.value = r?.published_at ? localDateStr(new Date(r.published_at.endsWith('Z') ? r.published_at : r.published_at + 'Z')) : localDateStr()
  tagsInput.value = (r?.state?.tags || r?.tags || []).join(', ')
})

function parseTags() {
  return tagsInput.value.split(/[,，\s]+/).map(t => t.trim()).filter(Boolean)
}

async function save() {
  if (!body.value.trim() || saving.value) return
  saving.value = true
  try {
    let res
    if (isEdit.value) {
      const payload = { title: title.value, body: body.value, tags: parseTags() }
      if (props.kind === 'journal') payload.published_at = date.value
      res = await updateContentRecord(props.record.id, payload)
    } else if (props.kind === 'journal') {
      res = await createJournal({ title: title.value || null, content: body.value, date: date.value, tags: parseTags() })
    } else if (props.kind === 'doc') {
      res = await importLibraryMarkdown({ markdown: body.value, kind: 'doc', title: title.value || null, tags: parseTags() })
    } else {
      res = await createMemo({ title: title.value || null, content: body.value, tags: parseTags() })
    }
    if (res.code === 0) {
      toast.success(isEdit.value ? '已保存' : `${kindLabel.value}已创建`)
      emit('saved', res.data)
      emit('close')
    } else {
      toast.error(res.message || '保存失败')
    }
  } catch {
    toast.error('网络错误')
  } finally {
    saving.value = false
  }
}

function onKeydown(e) {
  if ((e.metaKey || e.ctrlKey) && e.key === 'Enter') { e.preventDefault(); save() }
  else if (e.key === 'Escape') emit('close')
}
</script>

<template>
  <Teleport to="body">
    <div v-if="visible" class="fixed inset-0 z-50 flex items-start justify-center bg-slate-900/30 backdrop-blur-sm pt-[6vh] px-4" @click.self="emit('close')">
      <div class="w-full max-w-2xl bg-white rounded-2xl shadow-xl border border-slate-100 flex flex-col max-h-[88vh]" @keydown="onKeydown">
        <div class="px-5 pt-4 pb-3 flex items-center justify-between border-b border-slate-100">
          <h3 class="text-sm font-semibold text-slate-800">{{ isEdit ? `编辑${kindLabel}` : `写${kindLabel}` }}</h3>
          <span class="text-[11px] text-slate-400">⌘/Ctrl + Enter 保存 · 支持 Markdown</span>
        </div>
        <div class="px-5 py-4 space-y-3 overflow-y-auto">
          <div class="flex gap-3">
            <input v-model="title" placeholder="标题（可空，默认取首行）" class="flex-1 rounded-lg border border-slate-200 px-3 py-2 text-sm font-medium focus:outline-none focus:ring-2 focus:ring-indigo-200" />
            <input v-if="kind === 'journal'" v-model="date" type="date" class="rounded-lg border border-slate-200 px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-indigo-200" />
          </div>
          <textarea v-model="body" rows="14" placeholder="正文…" class="w-full resize-y rounded-xl border border-slate-200 px-3 py-2.5 text-sm text-slate-700 leading-relaxed font-mono focus:outline-none focus:ring-2 focus:ring-indigo-200" />
          <input v-model="tagsInput" placeholder="标签（逗号或空格分隔）" class="w-full rounded-lg border border-slate-200 px-3 py-1.5 text-xs focus:outline-none focus:ring-2 focus:ring-indigo-200" />
        </div>
        <div class="px-5 py-3 flex justify-end gap-2 border-t border-slate-100">
          <button class="px-3 py-1.5 text-xs rounded-lg text-slate-500 hover:bg-slate-100 transition-all duration-200" @click="emit('close')">取消</button>
          <button class="px-4 py-1.5 text-xs font-medium rounded-lg bg-indigo-600 text-white hover:bg-indigo-700 active:scale-95 transition-all duration-200 disabled:opacity-40" :disabled="!body.trim() || saving" @click="save">
            {{ saving ? '保存中…' : '保存' }}
          </button>
        </div>
      </div>
    </div>
  </Teleport>
</template>
