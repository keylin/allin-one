<script setup>
// 通用 Markdown 导入：粘贴或选择多个 .md（可附带同目录图片，按文件名改写引用）
import { ref, computed } from 'vue'
import { importLibraryMarkdown } from '@/api/library'
import { useToast } from '@/composables/useToast'
import { fileToBase64, fileToText } from '@/utils/markdown'

const props = defineProps({
  visible: Boolean,
  kind: { type: String, default: 'doc' }, // doc | journal | note
})
const emit = defineEmits(['close', 'imported'])
const toast = useToast()

const mode = ref('files') // files | paste
const pasted = ref('')
const pastedTitle = ref('')
const mdFiles = ref([])
const assetFiles = ref([])
const importing = ref(false)
const result = ref(null)

const kindLabel = computed(() => ({ doc: '文库', journal: '日记', note: '备忘' }[props.kind] || props.kind))

function onPick(e) {
  const files = Array.from(e.target.files || [])
  mdFiles.value = files.filter(f => /\.(md|markdown|txt)$/i.test(f.name))
  assetFiles.value = files.filter(f => /\.(png|jpe?g|gif|webp|svg|pdf)$/i.test(f.name))
  result.value = null
}

function reset() {
  pasted.value = ''
  pastedTitle.value = ''
  mdFiles.value = []
  assetFiles.value = []
  result.value = null
}

async function buildItems() {
  if (mode.value === 'paste') {
    return [{ markdown: pasted.value, kind: props.kind, title: pastedTitle.value || null }]
  }
  const items = []
  for (const f of mdFiles.value) {
    const markdown = await fileToText(f)
    const relPath = f.webkitRelativePath || f.name
    // 只附带正文里实际引用到的图片，避免无关大文件上行
    const assets = []
    for (const a of assetFiles.value) {
      if (markdown.includes(a.name)) {
        assets.push({ filename: a.name, data_base64: await fileToBase64(a), mime: a.type || null, original_ref: null })
      }
    }
    items.push({ markdown, kind: props.kind, original_path: relPath, assets })
  }
  return items
}

async function doImport() {
  if (importing.value) return
  importing.value = true
  try {
    const items = await buildItems()
    if (!items.length || items.every(i => !i.markdown.trim())) {
      toast.warning('没有可导入的内容')
      return
    }
    const res = await importLibraryMarkdown({ items })
    if (res.code === 0) {
      result.value = res.data
      toast.success(res.message || '导入完成')
      emit('imported', res.data)
    } else {
      toast.error(res.message || '导入失败')
    }
  } catch (e) {
    toast.error('导入失败：' + (e?.message || '网络错误'))
  } finally {
    importing.value = false
  }
}

function close() {
  reset()
  emit('close')
}
</script>

<template>
  <Teleport to="body">
    <div v-if="visible" class="fixed inset-0 z-50 flex items-start justify-center bg-slate-900/30 backdrop-blur-sm pt-[8vh] px-4" @click.self="close">
      <div class="w-full max-w-xl bg-white rounded-2xl shadow-xl border border-slate-100">
        <div class="px-5 pt-4 pb-3 border-b border-slate-100">
          <h3 class="text-sm font-semibold text-slate-800">导入 Markdown 到{{ kindLabel }}</h3>
          <p class="mt-1 text-xs text-slate-400">支持 YAML frontmatter（title / date / tags / url）；重复导入同一路径会幂等更新而非新建。</p>
        </div>
        <div class="px-5 py-4 space-y-3">
          <div class="inline-flex rounded-lg bg-slate-100 p-0.5 text-xs">
            <button class="px-3 py-1 rounded-md transition-all" :class="mode === 'files' ? 'bg-white shadow-sm text-slate-800' : 'text-slate-500'" @click="mode = 'files'">选择文件</button>
            <button class="px-3 py-1 rounded-md transition-all" :class="mode === 'paste' ? 'bg-white shadow-sm text-slate-800' : 'text-slate-500'" @click="mode = 'paste'">粘贴文本</button>
          </div>

          <template v-if="mode === 'files'">
            <label class="block rounded-xl border-2 border-dashed border-slate-200 hover:border-indigo-300 px-4 py-6 text-center cursor-pointer transition-all">
              <input type="file" multiple accept=".md,.markdown,.txt,image/*,.pdf" class="hidden" @change="onPick" />
              <span class="text-sm text-slate-600">点击选择 .md 文件（可一并选择正文引用的图片）</span>
            </label>
            <div v-if="mdFiles.length" class="text-xs text-slate-500">
              已选 {{ mdFiles.length }} 篇 Markdown<span v-if="assetFiles.length">、{{ assetFiles.length }} 个附件</span>
              <ul class="mt-1 max-h-28 overflow-y-auto space-y-0.5">
                <li v-for="f in mdFiles" :key="f.name" class="truncate text-slate-400">· {{ f.name }}</li>
              </ul>
            </div>
          </template>
          <template v-else>
            <input v-model="pastedTitle" placeholder="标题（可空）" class="w-full rounded-lg border border-slate-200 px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-indigo-200" />
            <textarea v-model="pasted" rows="10" placeholder="粘贴 Markdown 全文…" class="w-full rounded-xl border border-slate-200 px-3 py-2 text-sm font-mono focus:outline-none focus:ring-2 focus:ring-indigo-200" />
          </template>

          <div v-if="result" class="rounded-lg bg-emerald-50 border border-emerald-100 px-3 py-2 text-xs text-emerald-700">
            新增 {{ result.created }} 条，幂等更新 {{ result.updated }} 条
          </div>
        </div>
        <div class="px-5 py-3 flex justify-end gap-2 border-t border-slate-100">
          <button class="px-3 py-1.5 text-xs rounded-lg text-slate-500 hover:bg-slate-100 transition-all duration-200" @click="close">{{ result ? '完成' : '取消' }}</button>
          <button
            class="px-4 py-1.5 text-xs font-medium rounded-lg bg-indigo-600 text-white hover:bg-indigo-700 active:scale-95 transition-all duration-200 disabled:opacity-40"
            :disabled="importing || (mode === 'files' ? !mdFiles.length : !pasted.trim())"
            @click="doImport"
          >{{ importing ? '导入中…' : '开始导入' }}</button>
        </div>
      </div>
    </div>
  </Teleport>
</template>
