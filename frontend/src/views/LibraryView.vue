<script setup>
import { ref, computed, watch, onMounted } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { listContent, getContent, toggleLead, toggleFavorite, deleteContent, incrementView } from '@/api/content'
import { rebuildExports } from '@/api/library'
import { formatTimeShort } from '@/utils/time'
import { useToast } from '@/composables/useToast'
import ContentDetailModal from '@/components/content-detail-modal.vue'
import MarkdownImportModal from '@/components/markdown-import-modal.vue'
import RecordEditorModal from '@/components/record-editor-modal.vue'
import JudgmentBadge from '@/components/common/judgment-badge.vue'

const route = useRoute()
const router = useRouter()
const toast = useToast()

const scrollRef = ref(null)
const items = ref([])
const total = ref(0)
const page = ref(Math.max(1, parseInt(route.query.page, 10) || 1))
const pageSize = 24
const jumpInput = ref('')
const loading = ref(false)

const totalPages = computed(() => Math.max(1, Math.ceil(total.value / pageSize)))

const visiblePages = computed(() => {
  const tp = totalPages.value
  const cur = page.value
  if (tp <= 7) return Array.from({ length: tp }, (_, i) => i + 1)
  const pages = [1]
  const start = Math.max(2, cur - 1)
  const end = Math.min(tp - 1, cur + 1)
  if (start > 2) pages.push('…')
  for (let p = start; p <= end; p++) pages.push(p)
  if (end < tp - 1) pages.push('…')
  pages.push(tp)
  return pages
})

const keyword = ref('')
const activeTag = ref('')
const filterMode = ref('all') // all | leads | favorites

const detailVisible = ref(false)
const detailId = ref(null)

const importVisible = ref(false)
const editorVisible = ref(false)
const editingRecord = ref(null)
const exporting = ref(false)

async function fetchDocs() {
  loading.value = true
  try {
    const params = {
      kind: 'doc',
      page: page.value,
      page_size: pageSize,
      sort_by: 'collected_at',
      sort_order: 'desc',
    }
    if (keyword.value.trim()) params.q = keyword.value.trim()
    if (activeTag.value) params.tag = activeTag.value
    if (filterMode.value === 'leads') params.is_lead = true
    if (filterMode.value === 'favorites') params.is_favorited = true

    const res = await listContent(params)
    if (res.code === 0) {
      items.value = res.data || []
      total.value = res.total || 0
    } else {
      toast.error(res.message || '加载文档库失败')
    }
  } catch {
    toast.error('网络错误')
  } finally {
    loading.value = false
  }
}

function syncPageQuery(p) {
  const q = { ...route.query }
  if (p > 1) q.page = String(p)
  else delete q.page
  router.replace({ query: q }).catch(() => {})
}

async function goToPage(targetPage, { scrollTop = true } = {}) {
  const next = Math.min(Math.max(1, targetPage), totalPages.value)
  if (next === page.value && items.value.length) return
  page.value = next
  syncPageQuery(next)
  await fetchDocs()
  if (scrollTop) scrollRef.value?.scrollTo({ top: 0, behavior: 'auto' })
}

function handleJumpPage() {
  const n = parseInt(jumpInput.value, 10)
  jumpInput.value = ''
  if (!Number.isNaN(n)) goToPage(n)
}

const currentModalIndex = computed(() => items.value.findIndex(x => x.id === detailId.value))
const globalModalIndex = computed(() =>
  currentModalIndex.value >= 0 ? (page.value - 1) * pageSize + currentModalIndex.value : 0
)
const modalHasPrev = computed(() => currentModalIndex.value >= 0 && globalModalIndex.value > 0)
const modalHasNext = computed(() => currentModalIndex.value >= 0 && globalModalIndex.value < total.value - 1)

async function handleModalPrev() {
  const idx = currentModalIndex.value
  if (idx > 0) {
    openReader(items.value[idx - 1])
  } else if (page.value > 1) {
    await goToPage(page.value - 1, { scrollTop: false })
    if (items.value.length) openReader(items.value[items.value.length - 1])
  }
}

async function handleModalNext() {
  const idx = currentModalIndex.value
  if (idx >= 0 && idx < items.value.length - 1) {
    openReader(items.value[idx + 1])
  } else if (page.value < totalPages.value) {
    await goToPage(page.value + 1, { scrollTop: false })
    if (items.value.length) openReader(items.value[0])
  }
}

function openReader(item) {
  detailId.value = item.id
  detailVisible.value = true
  incrementView(item.id).catch(() => {})
}

function openCreate() {
  editingRecord.value = null
  editorVisible.value = true
}

async function openEdit(item) {
  try {
    const res = await getContent(item.id)
    editingRecord.value = res.code === 0 ? res.data : item
    editorVisible.value = true
  } catch {
    toast.error('读取正文失败')
  }
}

async function handleToggleLead(item) {
  const prev = item.is_lead
  item.is_lead = !prev
  try {
    const res = await toggleLead(item.id)
    if (res.code === 0) {
      item.is_lead = res.data.is_lead
      toast.success(res.data.is_lead ? '已标记为线索' : '已取消线索')
    } else {
      item.is_lead = prev
    }
  } catch {
    item.is_lead = prev
    toast.error('操作失败')
  }
}

async function handleDelete(item) {
  if (!window.confirm(`确认从文档库删除《${item.title}》？派生导出文件也将同步移除。`)) return
  try {
    const res = await deleteContent(item.id)
    if (res.code === 0) {
      toast.success('已删除')
      fetchDocs()
    } else {
      toast.error(res.message || '删除失败')
    }
  } catch {
    toast.error('网络错误')
  }
}

async function handleRebuildExports() {
  if (exporting.value) return
  exporting.value = true
  try {
    const res = await rebuildExports()
    if (res.code === 0) {
      toast.success(res.message || '派生导出已同步')
    } else {
      toast.error(res.message || '重建失败')
    }
  } catch {
    toast.error('网络错误')
  } finally {
    exporting.value = false
  }
}

async function handleModalFavorite(id) {
  const res = await toggleFavorite(id)
  if (res.code === 0) {
    const hit = items.value.find(x => x.id === id)
    if (hit) hit.is_favorited = res.data.is_favorited
  }
}

watch([filterMode, activeTag], () => {
  page.value = 1
  syncPageQuery(1)
  fetchDocs()
  scrollRef.value?.scrollTo({ top: 0, behavior: 'auto' })
})

watch(() => route.query.id, (qid) => {
  if (typeof qid === 'string' && qid) {
    detailId.value = qid
    detailVisible.value = true
  }
}, { immediate: true })

function closeDetail() {
  detailVisible.value = false
  if (route.query.id) {
    const q = { ...route.query }
    delete q.id
    router.replace({ query: q })
  }
}

onMounted(fetchDocs)
</script>

<template>
  <div ref="scrollRef" class="h-full overflow-y-auto bg-slate-50/50">
    <div class="max-w-6xl mx-auto px-4 sm:px-6 lg:px-8 py-5 md:py-8 space-y-6">
      <!-- 顶部栏 -->
      <div class="flex flex-col sm:flex-row sm:items-center justify-between gap-4">
        <div>
          <h1 class="text-xl md:text-2xl font-bold tracking-tight text-slate-900">文档库</h1>
          <p class="mt-1 text-xs md:text-sm text-slate-500">
            永久保留的深度文章与文档资料（收藏晋升落地或外部 Markdown 导入，共 {{ total }} 篇）
          </p>
        </div>
        <div class="flex flex-wrap items-center gap-2">
          <button
            class="px-3 py-1.5 text-xs font-medium rounded-lg border border-slate-200 bg-white text-slate-600 hover:bg-slate-50 transition-all duration-200 disabled:opacity-40"
            :disabled="exporting"
            @click="handleRebuildExports"
          >
            {{ exporting ? '同步中…' : '重建导出目录' }}
          </button>
          <button
            class="px-3.5 py-1.5 text-xs font-medium rounded-lg border border-indigo-200 bg-indigo-50 text-indigo-700 hover:bg-indigo-100 transition-all duration-200"
            @click="importVisible = true"
          >
            导入 Markdown
          </button>
          <button
            class="px-3.5 py-1.5 text-xs font-medium rounded-lg bg-indigo-600 text-white hover:bg-indigo-700 active:scale-95 transition-all duration-200"
            @click="openCreate"
          >
            + 新建文档
          </button>
        </div>
      </div>

      <!-- 筛选与搜索栏 -->
      <div class="bg-white rounded-2xl border border-slate-200/80 p-3.5 flex flex-wrap items-center gap-3">
        <div class="inline-flex rounded-lg bg-slate-100 p-0.5 text-xs">
          <button
            class="px-3 py-1 rounded-md transition-all"
            :class="filterMode === 'all' ? 'bg-white shadow-sm text-slate-900 font-medium' : 'text-slate-500'"
            @click="filterMode = 'all'"
          >全部</button>
          <button
            class="px-3 py-1 rounded-md transition-all"
            :class="filterMode === 'leads' ? 'bg-white shadow-sm text-indigo-700 font-medium' : 'text-slate-500'"
            @click="filterMode = 'leads'"
          >仅线索</button>
          <button
            class="px-3 py-1 rounded-md transition-all"
            :class="filterMode === 'favorites' ? 'bg-white shadow-sm text-amber-700 font-medium' : 'text-slate-500'"
            @click="filterMode = 'favorites'"
          >星标</button>
        </div>

        <span
          v-if="activeTag"
          class="inline-flex items-center gap-1 px-2.5 py-1 rounded-lg bg-indigo-50 text-indigo-700 text-xs font-medium"
        >
          # {{ activeTag }}
          <button class="hover:text-indigo-900" @click="activeTag = ''">×</button>
        </span>

        <form class="flex-1 min-w-[200px] flex gap-2" @submit.prevent="page = 1; syncPageQuery(1); fetchDocs()">
          <input
            v-model="keyword"
            placeholder="全文检索标题、正文、作者或研判结论…"
            class="flex-1 rounded-xl border border-slate-200 px-3.5 py-1.5 text-sm focus:outline-none focus:ring-2 focus:ring-indigo-200"
          />
          <button
            type="submit"
            class="px-3.5 py-1.5 text-xs font-medium rounded-xl bg-slate-900 text-white hover:bg-slate-800 transition-all duration-200"
          >检索</button>
        </form>
      </div>

      <!-- 列表 -->
      <div v-if="loading" class="bg-white rounded-2xl border border-slate-100 p-16 flex justify-center">
        <div class="w-7 h-7 border-2 border-indigo-500 border-t-transparent rounded-full animate-spin" />
      </div>

      <div
        v-else-if="!items.length"
        class="bg-white rounded-2xl border border-slate-200/70 p-14 text-center space-y-2"
      >
        <p class="text-sm font-medium text-slate-600">文档库中暂无匹配条目</p>
        <p class="text-xs text-slate-400">在信息流中手动收藏文章会自动晋升落盘到这里，也可以直接点击右上角「导入 Markdown」</p>
      </div>

      <div v-else class="grid grid-cols-1 md:grid-cols-2 gap-4">
        <article
          v-for="doc in items"
          :key="doc.id"
          class="group bg-white rounded-2xl border border-slate-200/80 p-5 hover:border-indigo-200 hover:shadow-md transition-all duration-200 flex flex-col justify-between cursor-pointer"
          @click="openReader(doc)"
        >
          <div class="space-y-2.5">
            <div class="flex items-start justify-between gap-2">
              <h2 class="text-base font-semibold text-slate-900 group-hover:text-indigo-700 transition-colors line-clamp-2">
                {{ doc.title }}
              </h2>
              <span
                v-if="doc.pipeline_status === 'processing' || doc.pipeline_status === 'pending'"
                class="shrink-0 text-[11px] px-2 py-0.5 rounded-full bg-amber-50 text-amber-700"
              >落地中</span>
            </div>

            <p v-if="doc.summary_text" class="text-xs text-slate-500 leading-relaxed line-clamp-3">
              {{ doc.summary_text }}
            </p>

            <JudgmentBadge v-if="doc.latest_judgment" :judgment="doc.latest_judgment" variant="inline" />
          </div>

          <div class="mt-4 pt-3 border-t border-slate-100 flex items-center justify-between gap-2 text-xs text-slate-400">
            <div class="flex items-center gap-2 min-w-0 truncate">
              <span class="font-medium text-slate-500 truncate">{{ doc.author || doc.source_name || '文档库' }}</span>
              <span>·</span>
              <span class="shrink-0">{{ formatTimeShort(doc.published_at || doc.collected_at) }}</span>
              <span v-if="doc.reading_time_min" class="shrink-0">· {{ doc.reading_time_min }} 分钟</span>
              <button
                v-for="t in (doc.tags || []).slice(0, 2)"
                :key="t"
                class="px-1.5 py-0.5 rounded bg-slate-100 text-slate-600 hover:bg-indigo-50 hover:text-indigo-700 shrink-0"
                @click.stop="activeTag = t"
              >#{{ t }}</button>
            </div>

            <div class="flex items-center gap-1 shrink-0" @click.stop>
              <button
                class="px-2 py-1 rounded-md text-xs transition-colors"
                :class="doc.is_lead ? 'bg-indigo-50 text-indigo-700 font-medium' : 'text-slate-400 hover:bg-slate-100 hover:text-slate-700'"
                title="打线索 / 取消线索"
                @click="handleToggleLead(doc)"
              >
                {{ doc.is_lead ? '★ 线索' : '线索' }}
              </button>
              <button
                class="px-2 py-1 rounded-md text-xs text-slate-400 hover:bg-slate-100 hover:text-slate-700 transition-colors"
                @click="openEdit(doc)"
              >编辑</button>
              <button
                class="px-2 py-1 rounded-md text-xs text-slate-400 hover:bg-rose-50 hover:text-rose-600 transition-colors"
                @click="handleDelete(doc)"
              >删除</button>
            </div>
          </div>
        </article>
      </div>

      <!-- 分页 -->
      <div v-if="total > pageSize" class="flex flex-wrap items-center justify-between gap-3 pt-2 pb-4">
        <span class="text-xs text-slate-500">
          第 {{ page }} / {{ totalPages }} 页（共 {{ total }} 篇）
        </span>

        <div class="flex flex-wrap items-center gap-1.5">
          <button
            :disabled="page <= 1 || loading"
            class="px-3 py-1.5 text-xs font-medium rounded-lg border border-slate-200 bg-white text-slate-600 hover:bg-slate-50 disabled:opacity-40 disabled:cursor-not-allowed transition-colors"
            @click="goToPage(page - 1)"
          >上一页</button>

          <template v-for="(p, idx) in visiblePages" :key="`${p}-${idx}`">
            <span v-if="p === '…'" class="px-1.5 text-xs text-slate-400 select-none">…</span>
            <button
              v-else
              :disabled="loading"
              class="min-w-[30px] px-2 py-1.5 text-xs font-medium rounded-lg border transition-colors"
              :class="p === page
                ? 'border-indigo-600 bg-indigo-600 text-white'
                : 'border-slate-200 bg-white text-slate-600 hover:bg-slate-50'"
              @click="goToPage(p)"
            >{{ p }}</button>
          </template>

          <button
            :disabled="page >= totalPages || loading"
            class="px-3 py-1.5 text-xs font-medium rounded-lg border border-slate-200 bg-white text-slate-600 hover:bg-slate-50 disabled:opacity-40 disabled:cursor-not-allowed transition-colors"
            @click="goToPage(page + 1)"
          >下一页</button>

          <form v-if="totalPages > 7" class="inline-flex items-center gap-1 ml-1" @submit.prevent="handleJumpPage">
            <input
              v-model="jumpInput"
              type="number"
              min="1"
              :max="totalPages"
              placeholder="页码"
              class="w-14 px-2 py-1 text-xs rounded-lg border border-slate-200 bg-white text-center focus:outline-none focus:ring-2 focus:ring-indigo-200"
            />
            <button
              type="submit"
              class="px-2.5 py-1 text-xs font-medium rounded-lg border border-slate-200 bg-white text-slate-600 hover:bg-slate-50"
            >跳转</button>
          </form>
        </div>
      </div>
    </div>

    <ContentDetailModal
      :visible="detailVisible"
      :content-id="detailId"
      :current-index="globalModalIndex"
      :total-count="currentModalIndex >= 0 ? total : 0"
      :has-prev="modalHasPrev"
      :has-next="modalHasNext"
      @prev="handleModalPrev"
      @next="handleModalNext"
      @close="closeDetail"
      @favorite="handleModalFavorite"
    />

    <MarkdownImportModal
      :visible="importVisible"
      kind="doc"
      @close="importVisible = false"
      @imported="fetchDocs"
    />

    <RecordEditorModal
      :visible="editorVisible"
      kind="doc"
      :record="editingRecord"
      @close="editorVisible = false"
      @saved="fetchDocs"
    />
  </div>
</template>
