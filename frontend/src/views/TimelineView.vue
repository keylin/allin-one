<script setup>
import { ref, computed, watch, onMounted } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { getTimeline, getActiveDates } from '@/api/timeline'
import { toggleFavorite, incrementView } from '@/api/content'
import { localDateStr, renderMarkdown } from '@/utils/markdown'
import { useToast } from '@/composables/useToast'
import ContentDetailModal from '@/components/content-detail-modal.vue'

const route = useRoute()
const router = useRouter()
const toast = useToast()

const selectedDate = ref(
  typeof route.query.date === 'string' && /^\d{4}-\d{2}-\d{2}$/.test(route.query.date)
    ? route.query.date
    : localDateStr()
)
const loading = ref(false)
const feedLoading = ref(false)
const feedExpanded = ref(false)
const timeline = ref({
  date: selectedDate.value,
  summary: { events: 0, items: 0, feed_posts: 0, series: 0, points: 0 },
  events: [],
  items: [],
  feed_posts: [],
  feed_posts_count: 0,
  data_points: [],
  prev_active_date: null,
  next_active_date: null,
})

const monthDates = ref({})
const currentMonth = computed(() => selectedDate.value.slice(0, 7))

// 详情弹窗状态
const detailModalVisible = ref(false)
const detailContentId = ref(null)

const WEEKDAYS = ['周日', '周一', '周二', '周三', '周四', '周五', '周六']

const dateMetaLabel = computed(() => {
  const parts = selectedDate.value.split('-').map(Number)
  if (parts.length !== 3) return ''
  const dt = new Date(parts[0], parts[1] - 1, parts[2])
  const wk = WEEKDAYS[dt.getDay()]
  const today = localDateStr()
  if (selectedDate.value === today) return `${wk} · 今天`
  const diffDays = Math.round((new Date(today + 'T00:00:00') - dt) / 86400000)
  if (diffDays === 1) return `${wk} · 昨天`
  if (diffDays > 1) return `${wk} · ${diffDays} 天前`
  if (diffDays < 0) return `${wk} · ${Math.abs(diffDays)} 天后`
  return wk
})

const EVENT_TYPE_META = {
  watched: { label: '观影', cls: 'bg-rose-50 text-rose-700 border-rose-200/70' },
  played: { label: '播放', cls: 'bg-violet-50 text-violet-700 border-violet-200/70' },
  highlight: { label: '划线', cls: 'bg-amber-50 text-amber-700 border-amber-200/70' },
  note: { label: '批注', cls: 'bg-emerald-50 text-emerald-700 border-emerald-200/70' },
  judged: { label: '研判', cls: 'bg-violet-100/80 text-violet-800 border-violet-200' },
  opened: { label: '阅读', cls: 'bg-sky-50 text-sky-700 border-sky-200/70' },
  finished: { label: '读完', cls: 'bg-emerald-100/80 text-emerald-800 border-emerald-200' },
  'set:favorite': { label: '收藏', cls: 'bg-amber-50 text-amber-700 border-amber-200/70' },
  'set:lead': { label: '线索', cls: 'bg-indigo-50 text-indigo-700 border-indigo-200/70' },
  'set:status': { label: '状态', cls: 'bg-slate-100 text-slate-600 border-slate-200' },
  'set:rating': { label: '评分', cls: 'bg-amber-50 text-amber-700 border-amber-200/70' },
  'set:note': { label: '短评', cls: 'bg-teal-50 text-teal-700 border-teal-200/70' },
  'set:tags': { label: '标签', cls: 'bg-slate-100 text-slate-600 border-slate-200' },
}

function eventMeta(ev) {
  if (ev.type === 'set:favorite' && !ev.meta?.value) {
    return { label: '取消收藏', cls: 'bg-slate-100 text-slate-500 border-slate-200' }
  }
  if (ev.type === 'set:lead' && !ev.meta?.value) {
    return { label: '取消线索', cls: 'bg-slate-100 text-slate-500 border-slate-200' }
  }
  if (ev.type === 'set:status') {
    const val = ev.meta?.value
    const map = { read: '已读', inbox: '记入待办', processed: '处理完成', watched: '标记看过', want: '想看/想读', reading: '在读', watching: '在看' }
    return { label: map[val] || `状态→${val || '清空'}`, cls: 'bg-slate-100 text-slate-600 border-slate-200' }
  }
  return EVENT_TYPE_META[ev.type] || { label: ev.type, cls: 'bg-slate-100 text-slate-600 border-slate-200' }
}

function formatEventClock(isoStr) {
  if (!isoStr) return ''
  const s = isoStr.endsWith('Z') ? isoStr : isoStr + 'Z'
  const d = new Date(s)
  if (Number.isNaN(d.getTime())) return ''
  return `${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}`
}

const DOMAIN_LABELS = {
  finance: '金融与宏观',
  health: '身体与健康',
  location: '时空轨迹',
  env: '环境指标',
}

const groupedSeries = computed(() => {
  const groups = {}
  for (const s of timeline.value.data_points || []) {
    const d = s.domain || 'other'
    if (!groups[d]) groups[d] = []
    groups[d].push(s)
  }
  return Object.entries(groups).map(([domain, list]) => ({
    domain,
    label: DOMAIN_LABELS[domain] || domain,
    list,
  }))
})

const activeMonthDays = computed(() => {
  return Object.entries(monthDates.value || {})
    .map(([d, counts]) => ({
      date: d,
      dayNum: d.slice(8, 10),
      total: (counts.events || 0) + (counts.items || 0) + (counts.points || 0),
      counts,
    }))
    .filter(x => x.total > 0)
    .sort((a, b) => a.date.localeCompare(b.date))
})

const briefItems = computed(() => (timeline.value.items || []).filter(i => i.kind === 'brief'))
const personalItems = computed(() => (timeline.value.items || []).filter(i => i.kind !== 'brief'))

async function loadTimeline(opts = {}) {
  const withFeed = opts.withFeed ?? feedExpanded.value
  if (opts.onlyFeed) {
    feedLoading.value = true
  } else {
    loading.value = true
  }
  try {
    const res = await getTimeline({
      date: selectedDate.value,
      include_feed_posts: withFeed,
    })
    if (res.code === 0 && res.data) {
      timeline.value = res.data
    } else {
      toast.error(res.message || '加载穿越数据失败')
    }
  } catch {
    toast.error('网络错误，无法加载穿越视图')
  } finally {
    loading.value = false
    feedLoading.value = false
  }
}

async function loadMonthDots(month) {
  try {
    const res = await getActiveDates(month)
    if (res.code === 0 && res.data) {
      monthDates.value = res.data.dates || {}
    }
  } catch {
    // ignore dot errors
  }
}

function shiftDate(deltaDays) {
  const [y, m, d] = selectedDate.value.split('-').map(Number)
  const next = new Date(y, m - 1, d + deltaDays)
  selectedDate.value = localDateStr(next)
}

function goToday() {
  selectedDate.value = localDateStr()
}

function jumpToDate(d) {
  if (d) selectedDate.value = d
}

async function toggleFeedPosts() {
  feedExpanded.value = !feedExpanded.value
  if (feedExpanded.value && (!timeline.value.feed_posts || timeline.value.feed_posts.length === 0)) {
    await loadTimeline({ withFeed: true, onlyFeed: true })
  }
}

function openItem(item) {
  if (!item?.id) return
  if (item.kind === 'book') {
    router.push(`/ebook/${item.id}`)
    return
  }
  if (item.kind === 'film') {
    router.push({ path: '/films', query: { q: item.title } })
    return
  }
  if (item.kind === 'music') {
    router.push({ path: '/music', query: { q: item.title } })
    return
  }
  detailContentId.value = item.id
  detailModalVisible.value = true
  incrementView(item.id).catch(() => {})
}

async function handleModalFavorite(id) {
  try {
    await toggleFavorite(id)
  } catch {
    toast.error('收藏操作失败')
  }
}

function formatSeriesValue(s) {
  if (s.value == null) return '—'
  if (typeof s.value === 'object' && s.value.close != null) {
    return `${s.value.close} (H:${s.value.high} L:${s.value.low})`
  }
  return String(s.value)
}

watch(selectedDate, (newDate, oldDate) => {
  feedExpanded.value = false
  router.replace({ query: { ...route.query, date: newDate } })
  loadTimeline({ withFeed: false })
  if (!oldDate || newDate.slice(0, 7) !== oldDate.slice(0, 7)) {
    loadMonthDots(newDate.slice(0, 7))
  }
})

onMounted(() => {
  loadTimeline()
  loadMonthDots(currentMonth.value)
})
</script>

<template>
  <div class="h-full overflow-y-auto bg-slate-50/50">
    <div class="max-w-6xl mx-auto px-4 sm:px-6 lg:px-8 py-5 md:py-8 space-y-6">
      <!-- 顶部控制栏 -->
      <section class="bg-white rounded-2xl border border-slate-200/80 shadow-sm p-4 md:p-6 space-y-4">
        <div class="flex flex-col md:flex-row md:items-center justify-between gap-4">
          <div>
            <div class="flex items-center gap-2.5">
              <h1 class="text-xl md:text-2xl font-bold tracking-tight text-slate-900">穿越</h1>
              <span class="text-xs font-medium px-2.5 py-0.5 rounded-full bg-indigo-50 text-indigo-700">
                {{ dateMetaLabel }}
              </span>
            </div>
            <p class="mt-1 text-xs md:text-sm text-slate-500">
              按日回看这一天的个人记录、阅读观影互动痕迹与当日状态序列
            </p>
          </div>

          <!-- 日期切换器 -->
          <div class="flex flex-wrap items-center gap-1.5">
            <button
              :disabled="!timeline.prev_active_date"
              class="px-2.5 py-1.5 text-xs font-medium rounded-lg border border-slate-200 text-slate-600 hover:bg-slate-50 disabled:opacity-35 disabled:cursor-not-allowed transition-all duration-200"
              :title="timeline.prev_active_date ? `跳至上一有痕迹日 ${timeline.prev_active_date}` : '更早无痕迹'"
              @click="jumpToDate(timeline.prev_active_date)"
            >
              ⏮ 上一痕迹
            </button>
            <button
              class="p-1.5 rounded-lg border border-slate-200 text-slate-600 hover:bg-slate-50 transition-all duration-200"
              title="前一天"
              @click="shiftDate(-1)"
            >
              <svg class="w-4 h-4" fill="none" stroke="currentColor" viewBox="0 0 24 24" stroke-width="2">
                <path stroke-linecap="round" stroke-linejoin="round" d="M15.75 19.5L8.25 12l7.5-7.5" />
              </svg>
            </button>
            <input
              v-model="selectedDate"
              type="date"
              class="rounded-lg border border-slate-200 px-3 py-1.5 text-sm font-medium text-slate-800 focus:outline-none focus:ring-2 focus:ring-indigo-200"
            />
            <button
              class="p-1.5 rounded-lg border border-slate-200 text-slate-600 hover:bg-slate-50 transition-all duration-200"
              title="后一天"
              @click="shiftDate(1)"
            >
              <svg class="w-4 h-4" fill="none" stroke="currentColor" viewBox="0 0 24 24" stroke-width="2">
                <path stroke-linecap="round" stroke-linejoin="round" d="M8.25 4.5l7.5 7.5-7.5 7.5" />
              </svg>
            </button>
            <button
              :disabled="!timeline.next_active_date"
              class="px-2.5 py-1.5 text-xs font-medium rounded-lg border border-slate-200 text-slate-600 hover:bg-slate-50 disabled:opacity-35 disabled:cursor-not-allowed transition-all duration-200"
              :title="timeline.next_active_date ? `跳至下一有痕迹日 ${timeline.next_active_date}` : '更晚无痕迹'"
              @click="jumpToDate(timeline.next_active_date)"
            >
              下一痕迹 ⏭
            </button>
            <button
              class="px-3 py-1.5 text-xs font-medium rounded-lg bg-slate-900 text-white hover:bg-slate-800 transition-all duration-200"
              @click="goToday"
            >
              今天
            </button>
          </div>
        </div>

        <!-- 概览统计胶囊 + 本月有痕迹日期快跳 -->
        <div class="pt-3 border-t border-slate-100 flex flex-wrap items-center justify-between gap-3">
          <div class="flex flex-wrap items-center gap-2 text-xs">
            <span class="px-2.5 py-1 rounded-lg bg-indigo-50/80 text-indigo-700 font-medium">
              互动事件 {{ timeline.summary?.events || 0 }}
            </span>
            <span class="px-2.5 py-1 rounded-lg bg-emerald-50/80 text-emerald-700 font-medium">
              个人条目 {{ timeline.summary?.items || 0 }}
            </span>
            <span class="px-2.5 py-1 rounded-lg bg-slate-100 text-slate-600 font-medium">
              当日采集流 {{ timeline.feed_posts_count || 0 }}
            </span>
            <span class="px-2.5 py-1 rounded-lg bg-amber-50/80 text-amber-700 font-medium">
              状态序列 {{ timeline.summary?.series || 0 }}
            </span>
          </div>

          <div v-if="activeMonthDays.length" class="flex items-center gap-1.5 overflow-x-auto max-w-full py-0.5">
            <span class="text-[11px] text-slate-400 shrink-0">{{ currentMonth }} 活跃：</span>
            <button
              v-for="d in activeMonthDays"
              :key="d.date"
              class="px-2 py-0.5 text-[11px] rounded-md tabular-nums transition-all shrink-0"
              :class="d.date === selectedDate
                ? 'bg-indigo-600 text-white font-semibold'
                : 'bg-slate-100 text-slate-600 hover:bg-indigo-50 hover:text-indigo-700'"
              :title="`${d.date}: 事件 ${d.counts.events} / 条目 ${d.counts.items} / 指标点 ${d.counts.points}`"
              @click="jumpToDate(d.date)"
            >
              {{ d.dayNum }}日
            </button>
          </div>
        </div>
      </section>

      <!-- 加载态 -->
      <div v-if="loading" class="bg-white rounded-2xl border border-slate-100 p-16 flex justify-center">
        <div class="w-7 h-7 border-2 border-indigo-500 border-t-transparent rounded-full animate-spin" />
      </div>

      <template v-else>
        <!-- 上半区：当天内容与行为痕迹 -->
        <section class="space-y-5">
          <div class="flex items-center justify-between">
            <h2 class="text-sm font-semibold uppercase tracking-wider text-slate-500">上半区 · 内容与行为痕迹</h2>
          </div>

          <!-- 空状态 -->
          <div
            v-if="!timeline.events.length && !timeline.items.length && !timeline.feed_posts_count"
            class="bg-white rounded-2xl border border-slate-200/70 p-12 text-center"
          >
            <p class="text-sm font-medium text-slate-600">这一天还没有留下个人记录或互动痕迹</p>
            <p class="mt-1 text-xs text-slate-400">可点击「上一痕迹」回看最近活跃的一天，或在顶栏记一条备忘</p>
          </div>

          <!-- 0) 当日简报与综合总结（brief，置顶展示） -->
          <div v-if="briefItems.length" class="space-y-3">
            <div
              v-for="b in briefItems"
              :key="b.id"
              class="bg-white rounded-2xl border border-indigo-200/80 shadow-sm p-5 md:p-6 space-y-3"
            >
              <div class="flex items-center justify-between gap-2">
                <div class="flex items-center gap-2 min-w-0">
                  <span class="text-xs font-semibold px-2.5 py-0.5 rounded-md bg-indigo-50 text-indigo-700 shrink-0">
                    当日简报
                  </span>
                  <h3 class="text-base font-bold text-slate-900 truncate">{{ b.title }}</h3>
                </div>
                <button
                  class="text-xs text-indigo-600 hover:text-indigo-800 shrink-0"
                  @click="openItem(b)"
                >展开详情</button>
              </div>
              <div
                v-if="b.body || b.excerpt"
                class="prose prose-sm max-w-none text-slate-700 leading-relaxed"
                v-html="renderMarkdown(b.body || b.excerpt)"
              />
            </div>
          </div>

          <!-- 1) 当日互动事件流 -->
          <div v-if="timeline.events.length" class="bg-white rounded-2xl border border-slate-200/80 shadow-sm overflow-hidden">
            <div class="px-5 py-3.5 border-b border-slate-100 flex items-center justify-between">
              <h3 class="text-sm font-semibold text-slate-800">当日事件时间线</h3>
              <span class="text-xs text-slate-400">{{ timeline.events.length }} 次记录</span>
            </div>
            <div class="divide-y divide-slate-100">
              <div
                v-for="ev in timeline.events"
                :key="ev.id"
                class="px-5 py-3.5 hover:bg-slate-50/70 transition-colors flex items-start gap-3.5 cursor-pointer"
                @click="ev.item && openItem(ev.item)"
              >
                <span class="text-xs font-mono text-slate-400 tabular-nums pt-0.5 w-11 shrink-0">
                  {{ formatEventClock(ev.at) }}
                </span>
                <span
                  class="shrink-0 px-2 py-0.5 text-[11px] font-medium rounded-md border"
                  :class="eventMeta(ev).cls"
                >
                  {{ eventMeta(ev).label }}
                </span>

                <!-- media 模式缩略海报 -->
                <img
                  v-if="ev.item?.timeline_mode === 'media' && ev.item?.cover_url"
                  :src="ev.item.cover_url"
                  class="w-9 h-12 rounded object-cover shrink-0 bg-slate-100"
                  alt=""
                />

                <div class="flex-1 min-w-0 space-y-1">
                  <div class="flex items-center gap-2 min-w-0">
                    <span v-if="ev.item" class="text-[11px] px-1.5 py-0.5 rounded bg-slate-100 text-slate-500 shrink-0">
                      {{ ev.item.kind_label }}
                    </span>
                    <span class="text-sm font-medium text-slate-800 truncate">
                      {{ ev.item?.title || '关联条目' }}
                    </span>
                    <span v-if="ev.meta?.rating" class="text-xs font-semibold text-amber-600 shrink-0">
                      ★ {{ ev.meta.rating }}/10
                    </span>
                    <span v-if="ev.meta?.verdict" class="text-[11px] px-1.5 py-0.5 rounded bg-violet-100 text-violet-700 font-medium shrink-0">
                      {{ ev.meta.verdict }}
                    </span>
                  </div>
                  <p v-if="ev.text" class="text-xs text-slate-600 leading-relaxed line-clamp-3 border-l-2 border-slate-200 pl-2.5">
                    {{ ev.text }}
                  </p>
                  <p v-if="ev.note" class="text-xs text-slate-500 leading-relaxed">
                    {{ ev.note }}
                  </p>
                  <div v-if="ev.meta?.tracking_line || ev.meta?.ref" class="flex flex-wrap gap-3 text-[11px] text-slate-400">
                    <span v-if="ev.meta.tracking_line">跟踪线：{{ ev.meta.tracking_line }}</span>
                    <span v-if="ev.meta.ref">引用：<code>{{ ev.meta.ref }}</code></span>
                  </div>
                </div>
              </div>
            </div>
          </div>

          <!-- 2) 当天新增/产出的个人条目（按 kinds.timeline 模式分层展示） -->
          <div v-if="personalItems.length" class="space-y-3">
            <h3 class="text-sm font-semibold text-slate-800 px-1">当日个人记录与入藏 ({{ personalItems.length }})</h3>
            <div class="grid grid-cols-1 md:grid-cols-2 gap-3.5">
              <div
                v-for="it in personalItems"
                :key="it.id"
                class="bg-white rounded-xl border border-slate-200/80 p-4 hover:border-indigo-200 hover:shadow-sm transition-all duration-200 cursor-pointer flex gap-3.5"
                @click="openItem(it)"
              >
                <img
                  v-if="it.timeline_mode === 'media' && it.cover_url"
                  :src="it.cover_url"
                  class="w-14 h-20 rounded-lg object-cover shrink-0 bg-slate-100"
                  alt=""
                />
                <div class="flex-1 min-w-0">
                  <div class="flex items-center gap-2 mb-1">
                    <span class="text-[11px] font-medium px-2 py-0.5 rounded-md bg-indigo-50 text-indigo-700 shrink-0">
                      {{ it.kind_label }}
                    </span>
                    <span v-if="it.source_name" class="text-xs text-slate-400 truncate">{{ it.source_name }}</span>
                  </div>
                  <h4 class="text-sm font-semibold text-slate-900 line-clamp-1">{{ it.title }}</h4>
                  <p v-if="it.excerpt && it.timeline_mode !== 'compact'" class="mt-1 text-xs text-slate-500 leading-relaxed line-clamp-2">
                    {{ it.excerpt }}
                  </p>
                </div>
              </div>
            </div>
          </div>

          <!-- 3) 当天信息流采集折叠区 -->
          <div v-if="timeline.feed_posts_count > 0" class="bg-white rounded-2xl border border-slate-200/80 overflow-hidden">
            <button
              class="w-full px-5 py-3.5 flex items-center justify-between text-left hover:bg-slate-50 transition-colors"
              @click="toggleFeedPosts"
            >
              <div class="flex items-center gap-2">
                <span class="text-sm font-medium text-slate-700">当日采集信息流</span>
                <span class="text-xs px-2 py-0.5 rounded-full bg-slate-100 text-slate-600">{{ timeline.feed_posts_count }} 篇</span>
              </div>
              <span class="text-xs text-indigo-600 font-medium">
                {{ feedLoading ? '加载中…' : (feedExpanded ? '收起' : '展开回看') }}
              </span>
            </button>
            <div v-if="feedExpanded" class="border-t border-slate-100 divide-y divide-slate-100 max-h-96 overflow-y-auto">
              <div
                v-for="post in timeline.feed_posts"
                :key="post.id"
                class="px-5 py-2.5 hover:bg-slate-50 cursor-pointer flex items-center justify-between gap-3"
                @click="openItem(post)"
              >
                <div class="min-w-0 flex-1">
                  <p class="text-sm text-slate-800 truncate">{{ post.title }}</p>
                  <p v-if="post.excerpt" class="text-xs text-slate-400 truncate">{{ post.excerpt }}</p>
                </div>
                <span class="text-xs text-slate-400 shrink-0">{{ post.source_name }}</span>
              </div>
            </div>
          </div>
        </section>

        <!-- 下半区：当天 data_points 日聚合指标 -->
        <section class="space-y-4 pt-2">
          <div class="flex items-center justify-between">
            <h2 class="text-sm font-semibold uppercase tracking-wider text-slate-500">下半区 · 当日状态与外部序列</h2>
          </div>

          <div
            v-if="!groupedSeries.length"
            class="bg-white rounded-2xl border border-slate-200/70 p-8 text-center text-xs text-slate-400"
          >
            当日暂无时序指标点（金融宏观、健康或环境序列在当日落点后将自动按日聚合展示）
          </div>

          <div v-for="grp in groupedSeries" :key="grp.domain" class="space-y-2.5">
            <h3 class="text-xs font-semibold text-slate-500 px-1">{{ grp.label }}</h3>
            <div class="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-3">
              <div
                v-for="s in grp.list"
                :key="s.series"
                class="bg-white rounded-xl border border-slate-200/80 p-4 shadow-sm"
              >
                <div class="flex items-center justify-between text-xs text-slate-400">
                  <span class="truncate font-medium text-slate-500">{{ s.label }}</span>
                  <span class="uppercase text-[10px] px-1.5 py-0.5 rounded bg-slate-100 text-slate-500">{{ s.aggregation }}</span>
                </div>
                <div class="mt-2 flex items-baseline gap-1.5">
                  <span class="text-xl font-bold tracking-tight text-slate-900 tabular-nums">
                    {{ formatSeriesValue(s) }}
                  </span>
                  <span v-if="s.unit" class="text-xs text-slate-500">{{ s.unit }}</span>
                </div>
                <p class="mt-1 text-[11px] text-slate-400">当日样本 {{ s.count }} 点</p>
              </div>
            </div>
          </div>
        </section>
      </template>
    </div>

    <ContentDetailModal
      :visible="detailModalVisible"
      :content-id="detailContentId"
      @close="detailModalVisible = false"
      @favorite="handleModalFavorite"
    />
  </div>
</template>
