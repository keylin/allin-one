<script setup>
import { ref, computed, watch, onMounted } from 'vue'
import { listContent, createMemo, markContent, toggleLead, deleteContent } from '@/api/content'
import { renderMarkdown } from '@/utils/markdown'
import { formatTimeShort } from '@/utils/time'
import { useToast } from '@/composables/useToast'
import RecordEditorModal from '@/components/record-editor-modal.vue'
import MarkdownImportModal from '@/components/markdown-import-modal.vue'
import JudgmentBadge from '@/components/common/judgment-badge.vue'

const toast = useToast()

// 顶部速记框
const quickText = ref('')
const quickTags = ref('')
const quickLead = ref(false)
const creating = ref(false)

// 列表状态
const scrollRef = ref(null)
const items = ref([])
const total = ref(0)
const page = ref(1)
const pageSize = 30
const loading = ref(false)
const totalPages = computed(() => Math.max(1, Math.ceil(total.value / pageSize)))

async function goToPage(p) {
  const next = Math.min(Math.max(1, p), totalPages.value)
  if (next === page.value) return
  page.value = next
  await fetchMemos()
  scrollRef.value?.scrollTo({ top: 0, behavior: 'auto' })
}

const statusTab = ref('inbox') // inbox | processed | all
const leadsOnly = ref(false)
const keyword = ref('')
const activeTag = ref('')

const editorVisible = ref(false)
const editingRecord = ref(null)
const importVisible = ref(false)

async function fetchMemos() {
  loading.value = true
  try {
    const params = {
      kind: 'note',
      page: page.value,
      page_size: pageSize,
      sort_by: 'collected_at',
      sort_order: 'desc',
    }
    if (statusTab.value !== 'all') params.state_status = statusTab.value
    if (leadsOnly.value) params.is_lead = true
    if (keyword.value.trim()) params.q = keyword.value.trim()
    if (activeTag.value) params.tag = activeTag.value

    const res = await listContent(params)
    if (res.code === 0) {
      items.value = res.data || []
      total.value = res.total || 0
    } else {
      toast.error(res.message || '加载备忘失败')
    }
  } catch {
    toast.error('网络错误')
  } finally {
    loading.value = false
  }
}

async function submitQuickMemo() {
  const content = quickText.value.trim()
  if (!content || creating.value) return
  creating.value = true
  try {
    const tags = quickTags.value.split(/[,，\s]+/).map(t => t.trim()).filter(Boolean)
    const res = await createMemo({ content, tags, is_lead: quickLead.value })
    if (res.code === 0) {
      toast.success('已记入备忘')
      quickText.value = ''
      quickTags.value = ''
      quickLead.value = false
      if (statusTab.value === 'processed') statusTab.value = 'inbox'
      else fetchMemos()
    } else {
      toast.error(res.message || '保存失败')
    }
  } catch {
    toast.error('网络错误')
  } finally {
    creating.value = false
  }
}

function onQuickKeydown(e) {
  if ((e.metaKey || e.ctrlKey) && e.key === 'Enter') {
    e.preventDefault()
    submitQuickMemo()
  }
}

async function toggleProcessed(memo) {
  const curStatus = memo.state?.status || 'inbox'
  const nextStatus = curStatus === 'processed' ? 'inbox' : 'processed'
  try {
    const res = await markContent(memo.id, { status: nextStatus, origin: 'manual' })
    if (res.code === 0) {
      toast.success(nextStatus === 'processed' ? '已标为已处理' : '已移回待处理')
      fetchMemos()
    } else {
      toast.error(res.message || '状态更新失败')
    }
  } catch {
    toast.error('网络错误')
  }
}

async function handleToggleLead(memo) {
  const prev = memo.is_lead
  memo.is_lead = !prev
  try {
    const res = await toggleLead(memo.id)
    if (res.code === 0) {
      memo.is_lead = res.data.is_lead
      toast.success(res.data.is_lead ? '已标记为线索' : '已取消线索')
    } else {
      memo.is_lead = prev
    }
  } catch {
    memo.is_lead = prev
    toast.error('操作失败')
  }
}

function openEdit(memo) {
  editingRecord.value = memo
  editorVisible.value = true
}

async function handleDelete(memo) {
  if (!window.confirm(`确认删除备忘《${memo.title}》？`)) return
  try {
    const res = await deleteContent(memo.id)
    if (res.code === 0) {
      toast.success('已删除')
      fetchMemos()
    } else {
      toast.error(res.message || '删除失败')
    }
  } catch {
    toast.error('网络错误')
  }
}

watch([statusTab, leadsOnly, activeTag], () => {
  page.value = 1
  fetchMemos()
  scrollRef.value?.scrollTo({ top: 0, behavior: 'auto' })
})

onMounted(fetchMemos)
</script>

<template>
  <div ref="scrollRef" class="h-full overflow-y-auto bg-slate-50/50">
    <div class="max-w-4xl mx-auto px-4 sm:px-6 lg:px-8 py-5 md:py-8 space-y-6">
      <!-- 标题栏 -->
      <div class="flex items-center justify-between gap-4">
        <div>
          <h1 class="text-xl md:text-2xl font-bold tracking-tight text-slate-900">备忘</h1>
          <p class="mt-1 text-xs md:text-sm text-slate-500">
            记录想法、线索与待核查事实（待处理池供 the-one /digest 消费与研判回流）
          </p>
        </div>
        <button
          class="px-3.5 py-1.5 text-xs font-medium rounded-lg border border-indigo-200 bg-indigo-50 text-indigo-700 hover:bg-indigo-100 transition-all duration-200 shrink-0"
          @click="importVisible = true"
        >
          导入 .md
        </button>
      </div>

      <!-- 顶部速记框 -->
      <section class="bg-white rounded-2xl border border-slate-200/80 shadow-sm p-4 md:p-5 space-y-3" @keydown="onQuickKeydown">
        <textarea
          v-model="quickText"
          rows="3"
          placeholder="记录想法、观察或待验证问题……（⌘/Ctrl + Enter 立即入库）"
          class="w-full resize-none rounded-xl border border-slate-200 px-3.5 py-2.5 text-sm text-slate-800 leading-relaxed focus:outline-none focus:ring-2 focus:ring-indigo-200 focus:border-indigo-300"
        />
        <div class="flex flex-wrap items-center justify-between gap-3">
          <div class="flex items-center gap-3 flex-1 min-w-[200px]">
            <input
              v-model="quickTags"
              placeholder="标签（可选，逗号或空格分隔）"
              class="flex-1 max-w-xs rounded-lg border border-slate-200 px-3 py-1.5 text-xs focus:outline-none focus:ring-2 focus:ring-indigo-200"
            />
            <label class="inline-flex items-center gap-1.5 text-xs text-slate-600 cursor-pointer select-none">
              <input v-model="quickLead" type="checkbox" class="rounded border-slate-300 text-indigo-600 focus:ring-indigo-300" />
              同时标为线索
            </label>
          </div>
          <button
            class="px-4 py-1.5 text-xs font-medium rounded-lg bg-indigo-600 text-white hover:bg-indigo-700 active:scale-95 transition-all duration-200 disabled:opacity-40"
            :disabled="!quickText.trim() || creating"
            @click="submitQuickMemo"
          >
            {{ creating ? '记录中…' : '记入备忘' }}
          </button>
        </div>
      </section>

      <!-- 状态与搜索栏 -->
      <div class="bg-white rounded-2xl border border-slate-200/80 p-3.5 flex flex-wrap items-center gap-3">
        <div class="inline-flex rounded-lg bg-slate-100 p-0.5 text-xs">
          <button
            class="px-3 py-1 rounded-md transition-all"
            :class="statusTab === 'inbox' ? 'bg-white shadow-sm text-indigo-700 font-semibold' : 'text-slate-500'"
            @click="statusTab = 'inbox'"
          >待处理 (inbox)</button>
          <button
            class="px-3 py-1 rounded-md transition-all"
            :class="statusTab === 'processed' ? 'bg-white shadow-sm text-emerald-700 font-semibold' : 'text-slate-500'"
            @click="statusTab = 'processed'"
          >已处理</button>
          <button
            class="px-3 py-1 rounded-md transition-all"
            :class="statusTab === 'all' ? 'bg-white shadow-sm text-slate-900 font-semibold' : 'text-slate-500'"
            @click="statusTab = 'all'"
          >全部</button>
        </div>

        <button
          class="px-2.5 py-1 rounded-lg text-xs border transition-all"
          :class="leadsOnly ? 'border-indigo-200 bg-indigo-50 text-indigo-700 font-medium' : 'border-slate-200 text-slate-500 hover:bg-slate-50'"
          @click="leadsOnly = !leadsOnly"
        >
          {{ leadsOnly ? '★ 仅看线索' : '筛选线索' }}
        </button>

        <span
          v-if="activeTag"
          class="inline-flex items-center gap-1 px-2.5 py-1 rounded-lg bg-indigo-50 text-indigo-700 text-xs font-medium"
        >
          # {{ activeTag }}
          <button class="hover:text-indigo-900" @click="activeTag = ''">×</button>
        </span>

        <form class="flex-1 min-w-[180px] flex gap-2" @submit.prevent="page = 1; fetchMemos()">
          <input
            v-model="keyword"
            placeholder="搜索备忘或研判结论…"
            class="flex-1 rounded-xl border border-slate-200 px-3 py-1.5 text-xs md:text-sm focus:outline-none focus:ring-2 focus:ring-indigo-200"
          />
          <button type="submit" class="px-3 py-1.5 text-xs font-medium rounded-xl bg-slate-900 text-white">搜索</button>
        </form>
      </div>

      <!-- 列表 -->
      <div v-if="loading" class="bg-white rounded-2xl border border-slate-100 p-16 flex justify-center">
        <div class="w-7 h-7 border-2 border-indigo-500 border-t-transparent rounded-full animate-spin" />
      </div>

      <div
        v-else-if="!items.length"
        class="bg-white rounded-2xl border border-slate-200/70 p-12 text-center text-sm text-slate-500"
      >
        {{ statusTab === 'inbox' ? '待处理池为空，所有备忘均已消化' : '暂无匹配备忘' }}
      </div>

      <div v-else class="space-y-3.5">
        <article
          v-for="memo in items"
          :key="memo.id"
          class="bg-white rounded-2xl border border-slate-200/80 p-4 md:p-5 space-y-3 shadow-sm"
        >
          <div class="flex items-start justify-between gap-3">
            <div class="flex items-center gap-2 flex-wrap min-w-0">
              <span
                class="text-[11px] font-medium px-2 py-0.5 rounded-md"
                :class="(memo.state?.status || 'inbox') === 'processed'
                  ? 'bg-emerald-50 text-emerald-700'
                  : 'bg-amber-50 text-amber-700'"
              >
                {{ (memo.state?.status || 'inbox') === 'processed' ? '已处理' : '待处理' }}
              </span>
              <span v-if="memo.is_lead" class="text-[11px] font-medium px-2 py-0.5 rounded-md bg-indigo-50 text-indigo-700">
                ★ 线索
              </span>
              <span class="text-xs text-slate-400">{{ formatTimeShort(memo.published_at || memo.collected_at) }}</span>
            </div>

            <div class="flex items-center gap-1 shrink-0 text-xs">
              <button
                class="px-2.5 py-1 rounded-lg font-medium transition-colors"
                :class="(memo.state?.status || 'inbox') === 'processed'
                  ? 'text-slate-500 hover:bg-slate-100'
                  : 'text-emerald-700 bg-emerald-50 hover:bg-emerald-100'"
                @click="toggleProcessed(memo)"
              >
                {{ (memo.state?.status || 'inbox') === 'processed' ? '退回待办' : '✓ 完成' }}
              </button>
              <button
                class="px-2 py-1 rounded-lg transition-colors"
                :class="memo.is_lead ? 'text-indigo-700 bg-indigo-50' : 'text-slate-400 hover:bg-slate-100 hover:text-slate-700'"
                @click="handleToggleLead(memo)"
              >线索</button>
              <button class="px-2 py-1 rounded-lg text-slate-400 hover:bg-slate-100 hover:text-slate-700" @click="openEdit(memo)">编辑</button>
              <button class="px-2 py-1 rounded-lg text-slate-400 hover:bg-rose-50 hover:text-rose-600" @click="handleDelete(memo)">删除</button>
            </div>
          </div>

          <div
            class="prose prose-sm max-w-none text-slate-800 leading-relaxed"
            v-html="renderMarkdown(memo.body || memo.summary_text || memo.title)"
          />

          <JudgmentBadge v-if="memo.latest_judgment" :judgment="memo.latest_judgment" variant="callout" />

          <div v-if="(memo.tags || []).length" class="flex flex-wrap gap-1.5 pt-1">
            <button
              v-for="t in memo.tags"
              :key="t"
              class="text-xs px-2 py-0.5 rounded-md bg-slate-100 text-slate-600 hover:bg-indigo-50 hover:text-indigo-700"
              @click="activeTag = t"
            >#{{ t }}</button>
          </div>
        </article>
      </div>

      <!-- 分页 -->
      <div v-if="total > pageSize" class="flex items-center justify-between gap-3 pt-2 pb-4">
        <span class="text-xs text-slate-500">第 {{ page }} / {{ totalPages }} 页（共 {{ total }} 条）</span>
        <div class="flex items-center gap-2">
          <button
            :disabled="page <= 1 || loading"
            class="px-3 py-1.5 text-xs font-medium rounded-lg border border-slate-200 bg-white text-slate-600 hover:bg-slate-50 disabled:opacity-40 disabled:cursor-not-allowed"
            @click="goToPage(page - 1)"
          >上一页</button>
          <button
            :disabled="page >= totalPages || loading"
            class="px-3 py-1.5 text-xs font-medium rounded-lg border border-slate-200 bg-white text-slate-600 hover:bg-slate-50 disabled:opacity-40 disabled:cursor-not-allowed"
            @click="goToPage(page + 1)"
          >下一页</button>
        </div>
      </div>
    </div>

    <RecordEditorModal
      :visible="editorVisible"
      kind="note"
      :record="editingRecord"
      @close="editorVisible = false"
      @saved="fetchMemos"
    />

    <MarkdownImportModal
      :visible="importVisible"
      kind="note"
      @close="importVisible = false"
      @imported="fetchMemos"
    />
  </div>
</template>
