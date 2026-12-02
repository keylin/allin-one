<script setup>
import { ref, onMounted, watch } from 'vue'
import { useRouter } from 'vue-router'
import { listContent, deleteContent } from '@/api/content'
import { renderMarkdown, localDateStr } from '@/utils/markdown'
import { useToast } from '@/composables/useToast'
import RecordEditorModal from '@/components/record-editor-modal.vue'
import MarkdownImportModal from '@/components/markdown-import-modal.vue'
import JudgmentBadge from '@/components/common/judgment-badge.vue'

const router = useRouter()
const toast = useToast()

const items = ref([])
const total = ref(0)
const page = ref(1)
const pageSize = 20
const loading = ref(false)

const keyword = ref('')
const activeTag = ref('')

const editorVisible = ref(false)
const editingRecord = ref(null)
const importVisible = ref(false)

function formatJournalDate(isoStr) {
  if (!isoStr) return ''
  const s = isoStr.endsWith('Z') ? isoStr : isoStr + 'Z'
  const dt = new Date(s)
  if (Number.isNaN(dt.getTime())) return String(isoStr).slice(0, 10)
  return localDateStr(dt)
}

async function fetchJournals() {
  loading.value = true
  try {
    const params = {
      kind: 'journal',
      page: page.value,
      page_size: pageSize,
      sort_by: 'published_at',
      sort_order: 'desc',
    }
    if (keyword.value.trim()) params.q = keyword.value.trim()
    if (activeTag.value) params.tag = activeTag.value

    const res = await listContent(params)
    if (res.code === 0) {
      items.value = res.data || []
      total.value = res.total || 0
    } else {
      toast.error(res.message || '加载日记失败')
    }
  } catch {
    toast.error('网络错误')
  } finally {
    loading.value = false
  }
}

function openCreate() {
  editingRecord.value = null
  editorVisible.value = true
}

function openEdit(entry) {
  editingRecord.value = entry
  editorVisible.value = true
}

async function handleDelete(entry) {
  if (!window.confirm(`确认删除日记《${entry.title}》？`)) return
  try {
    const res = await deleteContent(entry.id)
    if (res.code === 0) {
      toast.success('日记已删除')
      fetchJournals()
    } else {
      toast.error(res.message || '删除失败')
    }
  } catch {
    toast.error('网络错误')
  }
}

function goTimelineOnDate(isoStr) {
  const d = formatJournalDate(isoStr)
  if (d) router.push({ path: '/timeline', query: { date: d } })
}

watch(activeTag, () => {
  page.value = 1
  fetchJournals()
})

onMounted(fetchJournals)
</script>

<template>
  <div class="min-h-full bg-slate-50/50">
    <div class="max-w-4xl mx-auto px-4 sm:px-6 lg:px-8 py-5 md:py-8 space-y-6">
      <!-- 顶部栏 -->
      <div class="flex flex-col sm:flex-row sm:items-center justify-between gap-4">
        <div>
          <h1 class="text-xl md:text-2xl font-bold tracking-tight text-slate-900">日记</h1>
          <p class="mt-1 text-xs md:text-sm text-slate-500">
            按日期沉淀的个人日志与反思记录（永久保留并自动同步导出 Markdown，共 {{ total }} 篇）
          </p>
        </div>
        <div class="flex items-center gap-2">
          <button
            class="px-3.5 py-1.5 text-xs font-medium rounded-lg border border-indigo-200 bg-indigo-50 text-indigo-700 hover:bg-indigo-100 transition-all duration-200"
            @click="importVisible = true"
          >
            批量导入 .md
          </button>
          <button
            class="px-4 py-1.5 text-xs font-medium rounded-lg bg-indigo-600 text-white hover:bg-indigo-700 active:scale-95 transition-all duration-200"
            @click="openCreate"
          >
            + 写日记
          </button>
        </div>
      </div>

      <!-- 搜索栏 -->
      <div class="bg-white rounded-2xl border border-slate-200/80 p-3.5 flex flex-wrap items-center gap-3">
        <span
          v-if="activeTag"
          class="inline-flex items-center gap-1 px-2.5 py-1 rounded-lg bg-indigo-50 text-indigo-700 text-xs font-medium"
        >
          # {{ activeTag }}
          <button class="hover:text-indigo-900" @click="activeTag = ''">×</button>
        </span>
        <form class="flex-1 flex gap-2" @submit.prevent="page = 1; fetchJournals()">
          <input
            v-model="keyword"
            placeholder="检索日记正文或标题…"
            class="flex-1 rounded-xl border border-slate-200 px-3.5 py-1.5 text-sm focus:outline-none focus:ring-2 focus:ring-indigo-200"
          />
          <button
            type="submit"
            class="px-3.5 py-1.5 text-xs font-medium rounded-xl bg-slate-900 text-white hover:bg-slate-800 transition-all duration-200"
          >搜索</button>
        </form>
      </div>

      <!-- 加载与空状态 -->
      <div v-if="loading" class="bg-white rounded-2xl border border-slate-100 p-16 flex justify-center">
        <div class="w-7 h-7 border-2 border-indigo-500 border-t-transparent rounded-full animate-spin" />
      </div>

      <div
        v-else-if="!items.length"
        class="bg-white rounded-2xl border border-slate-200/70 p-14 text-center space-y-2"
      >
        <p class="text-sm font-medium text-slate-600">还没有日记记录</p>
        <p class="text-xs text-slate-400">可点击右上角「写日记」，或通过「批量导入 .md」导入历史归档日志</p>
      </div>

      <!-- 日记时间流 -->
      <div v-else class="space-y-4">
        <article
          v-for="entry in items"
          :key="entry.id"
          class="bg-white rounded-2xl border border-slate-200/80 shadow-sm p-5 md:p-6 space-y-3"
        >
          <div class="flex items-start justify-between gap-3">
            <div class="space-y-1 min-w-0">
              <div class="flex items-center gap-2 flex-wrap">
                <button
                  class="text-xs font-mono font-semibold px-2.5 py-0.5 rounded-md bg-indigo-50 text-indigo-700 hover:bg-indigo-100 transition-colors"
                  title="穿越到这一天"
                  @click="goTimelineOnDate(entry.published_at)"
                >
                  {{ formatJournalDate(entry.published_at) }}
                </button>
                <h2 class="text-base md:text-lg font-bold text-slate-900 truncate">{{ entry.title }}</h2>
              </div>
            </div>

            <div class="flex items-center gap-1 shrink-0">
              <button
                class="px-2.5 py-1 text-xs rounded-lg text-slate-500 hover:bg-slate-100 hover:text-slate-800 transition-colors"
                @click="openEdit(entry)"
              >编辑</button>
              <button
                class="px-2.5 py-1 text-xs rounded-lg text-slate-400 hover:bg-rose-50 hover:text-rose-600 transition-colors"
                @click="handleDelete(entry)"
              >删除</button>
            </div>
          </div>

          <div
            class="prose prose-sm max-w-none text-slate-700 leading-relaxed"
            v-html="renderMarkdown(entry.body || entry.summary_text || '')"
          />

          <JudgmentBadge v-if="entry.latest_judgment" :judgment="entry.latest_judgment" variant="callout" />

          <div v-if="(entry.tags || []).length" class="pt-2 flex flex-wrap gap-1.5">
            <button
              v-for="t in entry.tags"
              :key="t"
              class="text-xs px-2 py-0.5 rounded-md bg-slate-100 text-slate-600 hover:bg-indigo-50 hover:text-indigo-700 transition-colors"
              @click="activeTag = t"
            >#{{ t }}</button>
          </div>
        </article>
      </div>

      <!-- 分页 -->
      <div v-if="total > pageSize" class="flex items-center justify-center gap-3 pt-2">
        <button
          :disabled="page <= 1"
          class="px-3 py-1.5 text-xs rounded-lg border border-slate-200 bg-white disabled:opacity-40"
          @click="page--; fetchJournals()"
        >上一页</button>
        <span class="text-xs text-slate-500">第 {{ page }} / {{ Math.ceil(total / pageSize) }} 页</span>
        <button
          :disabled="page * pageSize >= total"
          class="px-3 py-1.5 text-xs rounded-lg border border-slate-200 bg-white disabled:opacity-40"
          @click="page++; fetchJournals()"
        >下一页</button>
      </div>
    </div>

    <RecordEditorModal
      :visible="editorVisible"
      kind="journal"
      :record="editingRecord"
      @close="editorVisible = false"
      @saved="fetchJournals"
    />

    <MarkdownImportModal
      :visible="importVisible"
      kind="journal"
      @close="importVisible = false"
      @imported="fetchJournals"
    />
  </div>
</template>
