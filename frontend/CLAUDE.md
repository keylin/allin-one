# 前端开发规范

## UI 设计规范（强制）

所有前端代码必须遵守以下设计原则，等同于 `design-expert` skill 的要求：

### 核心理念
- **拒绝平庸**: 不使用默认浏览器样式或过时的 Bootstrap 风格
- **极简主义**: 注重留白，让内容呼吸
- **移动优先**: 始终从小屏幕写起，用响应式扩展到大屏（`class="p-4 md:p-8"`）
- **排版层级**: 用不同大小、字重、颜色建立视觉层级（`text-gray-500` vs `text-gray-900`）
- **细腻质感**: 柔和阴影 (`shadow-sm`, `shadow-lg`)、圆角 (`rounded-xl`, `rounded-2xl`)、微妙边框 (`border-gray-100`)

### Tailwind 默认写法
- **背景**: `bg-gray-50/50` 或 `bg-white` 搭配大面积留白
- **标题**: `font-bold tracking-tight text-gray-900`
- **正文**: `text-gray-600 leading-relaxed`
- **交互**: 按钮必须有 hover/active 态，使用 `transition-all duration-200`
- **容器**: `max-w-7xl mx-auto px-4 sm:px-6 lg:px-8`
- **图标**: 使用 `lucide-vue-next`（现代线条风格）

### 设计流程
编写任何页面/组件前，先完成设计思考：
1. **分析**: 理解页面目的和用户行为
2. **视觉定义**: 确定色调（推荐 Indigo/Violet/Emerald/Rose）、布局方式（Grid/Flex）、整体氛围
3. **编码**: 产出高质量 Vue 组件

## 组件约定

必须使用 `<script setup>` Composition API:
```vue
<script setup>
import { ref, onMounted } from 'vue'
import { listSources } from '@/api/sources'

const items = ref([])
const loading = ref(false)

onMounted(async () => {
  loading.value = true
  try {
    const res = await listSources({ page: 1, page_size: 20 })
    items.value = res.data
  } finally {
    loading.value = false
  }
})
</script>

<template>
  <div class="p-6">
    <!-- 内容 -->
  </div>
</template>
```

## API 调用

`src/api/index.js` 中的 Axios 实例会自动解包 `response.data`。
后端返回 `{code, data, message}`，经过拦截器后直接拿到这个结构。

**推荐用法**: 从模块化 API 文件导入命名函数（`src/api/` 下有 sources.js、content.js、pipelines.js、media.js、ebook.js、sync.js 等 13 个模块）：
```javascript
import { listSources, createSource } from '@/api/sources'
import { listContent, toggleFavorite } from '@/api/content'

const res = await listSources({ page: 1, page_size: 20 })  // res = {code, data, message}
```

底层 axios 实例 `import api from '@/api'` 仅在少数场景直接使用。

## 页面路由

| 路径              | 视图                  | 说明             |
|-------------------|----------------------|------------------|
| /                 | → /feed              | 重定向到信息流     |
| /login            | LoginView.vue        | API Key 认证     |
| /feed             | FeedView.vue         | 卡片式信息流（顶栏·首页） |
| /favorites        | FavoritesView.vue    | 精选收藏视图（顶栏·收藏） |
| /reading          | ReadingView.vue      | 阅读标注流（顶栏·阅读） |
| /memos            | MemosView.vue        | 个人备忘录入与沉淀，按备忘时间倒排（顶栏·备忘，D39；待办功能已退役 D50） |
| /timeline         | TimelineView.vue     | 单日回看与行为状态聚合（顶栏·穿越，D39） |
| /dashboard        | DashboardView.vue    | 统计概览、告警（侧栏·仪表盘） |
| /finance          | FinanceView.vue      | 行情与宏观时序展示（侧栏·数据仓，D40） |
| /content          | ContentView.vue      | 内容收件箱表格管理（侧栏·信息箱，D40） |
| /library          | LibraryView.vue      | 永久留存文章与文档（侧栏·文档库，D40） |
| /ebook            | EbookView.vue        | 书架管理（侧栏·图书馆） |
| /ebook/:id        | ebook-detail-view.vue | 书籍详情         |
| /films            | FilmsView.vue        | 影视资料库（侧栏·影视库） |
| /music            | MusicView.vue        | 音乐资料库（侧栏·内容库，D43） |
| /sources          | SourcesView.vue      | 数据源管理：采集源 + 同步源双页签（侧栏·数据源，D40） |
| /settings         | SettingsView.vue     | 设置（侧栏底栏·设置，与登录/登出并列，D40） |

旧路由兼容: `/annotations` → `/reading`, `/sync` → `/sources?tab=sync`（`/media` 与 `/pipelines` 已于 v2 裁撤，见 D28/D38）

## URL 状态持久化

列表页的搜索、筛选、排序状态通过 URL query 参数持久化，支持刷新保持和浏览器导航。

```javascript
// 1. 从 route.query 初始化
const searchQuery = ref(route.query.q || '')

// 2. 变更时同步到 URL（仅非默认值，保持 URL 简洁）
function syncQueryParams() {
  const query = {}
  if (searchQuery.value) query.q = searchQuery.value
  router.replace({ query }).catch(() => {})
}
```

已实现: ContentView, FeedView, SourcesView

## 命名规范

- 文件: kebab-case (`source-card.vue`, `feed-filter.vue`)
- 组件: 模板中用 PascalCase (`<SourceCard />`)
- 变量/函数: camelCase (`sourceList`, `handleDelete`)
- 样式: TailwindCSS 工具类为主，尽量不写自定义 CSS
- Store: camelCase 文件名，`useXxxStore` 导出

## Modal 组件模式

全屏 Modal 组件遵循此结构（参考 `source-form-modal.vue`、`pipeline-template-form-modal.vue`）：
- Props: `visible: Boolean`, 资源对象（null=创建，object=编辑）
- Emits: `submit(data)`, `cancel`
- 滚动锁定: `useScrollLock(toRef(props, 'visible'))` — 所有 Modal 必须调用
- 布局: 固定遮罩 (`fixed inset-0`) + backdrop-blur + sticky header + 可滚动内容 + sticky footer
- 宽度: `max-w-2xl`（常规）或 `max-w-3xl`（复杂表单）

## Composables

`src/composables/` 中的可复用组合函数:

### useScrollLock

所有 Modal/Dialog 组件**必须**使用，防止背景页面滚动。支持嵌套弹窗引用计数。

```javascript
import { toRef } from 'vue'
import { useScrollLock } from '@/composables/useScrollLock'

const props = defineProps({ visible: Boolean })
useScrollLock(toRef(props, 'visible'))
```

### useToast

全局 Toast 通知:

```javascript
const { success, error, warning, info } = useToast()
success('保存成功')
error('操作失败', { duration: 5000 })
```

### 其他 Composables

| Composable | 说明 |
|------------|------|
| `useAutoRead` | 自动标记内容已读 |
| `useBodyTranslation` | 桌面阅读辅助翻译（调用浏览器本地 `Translator` / `LanguageDetector` API 生成段落中文对照，译文不入库，D41） |
| `useContentChat` | 内容 AI 对话 |
| `useDebounce` | 防抖 |
| `useIntersectionObserver` | 交叉观察器（懒加载等） |
| `useModelOptions` | LLM 模型选项 |
| `usePullToRefresh` | 下拉刷新 |
| `useSwipe` | 滑动手势 |
| `useDoubleTapClose` | 双击关闭（移动端 Modal/卡片） |
| `useDoubleTapFavorite` | 双击收藏手势 |

## Pinia Store 模式

```javascript
// stores/sources.js
import { defineStore } from 'pinia'
import { ref } from 'vue'
import { listSources, createSource as apiCreate } from '@/api/sources'

export const useSourcesStore = defineStore('sources', () => {
  const sources = ref([])
  const loading = ref(false)

  async function fetchSources(params = {}) {
    loading.value = true
    try {
      const res = await listSources({ page: 1, page_size: 20, ...params })
      sources.value = res.data
    } finally {
      loading.value = false
    }
  }

  return { sources, loading, fetchSources }
})
```

### Player Store（全局单例）

`stores/player.js` 是音频/视频后台播放的**唯一所有者**。与普通 Store 的区别：
- 媒体元素放在 **module-level 变量**（非 `ref()`），避免 Vue 代理 DOM 对象的性能问题。音频用 `<audio>`（iOS 锁屏可续播），视频用挂在 `body` 上的隐藏 `<video>`（只有 video 元素能进画中画，且元素常驻 App 级别，切路由不中断）
- **内嵌播客播放器不自带 `<audio>`**：`podcast-player.vue` 通过 `playerStore.load()` 发起播放，自身只是"当前进度的视图 + 控制面板"。面板关闭、切换条目、切路由都不会中断播放；不要再给它加本地 audio 元素
- **视频走 handoff**：`video-player.vue`（Artplayer）在 `destroy()` 时若仍在播放，自动调用 `playerStore.handoff()` 把音轨交给全局 `<video>`（含当时的画中画状态）；重新打开同一视频时 `init()` 从全局进度续播并 `stop()` 全局播放器。消费方（弹窗、信息流、媒体管理）无需自己写 handoff
- `loadGen` 计数器防止 async load 并发撕裂；进度保存（15s 间隔 + visibilitychange + pagehide）由 store 统一负责
- Media Session：设置锁屏/系统媒体控件的元数据与 play/pause/seek 处理器
- 内嵌播放器通过 `registerInline()` 登记自身可见性（IntersectionObserver），当前内容的内嵌播放器在视口内时迷你播放条隐藏，避免双份控件

### 视频嵌入判定（共用工具）

`utils/video-embed.js` 的 `isEmbeddableVideoUrl()` 是三个详情组件（`feed/detail-content.vue`、`content-detail-modal.vue`、`content-detail-panel.vue`）判断「是否渲染 iframe 播放器」的唯一依据，**必须与 `iframe-video-player.vue` 的 embedUrl 转换能力保持一致**：只认 `bilibili.com/video/BVxxx|avxxx`、`youtube.com/watch?v=`、`shorts/`、`youtu.be/`。不要按域名宽泛匹配——`t.bilibili.com` 动态页含 `bilibili.com` 但无法嵌入，宽泛匹配会渲染出「不支持的视频平台」黑框并把普通动态帖正文挤到下面（2026-12-15 修复）。

## 全局组件

`MiniPlayerBar` 挂载在 `App.vue`，通过 `playerStore.showMiniBar` 控制显隐（有活动媒体且其内嵌播放器不在视口内）。显示时 `.main-content` 自动加 `has-mini-player` class（68px padding-bottom），影响所有页面布局。视频类媒体在迷你条上提供画中画按钮（`playerStore.togglePIP()`）。

## defineExpose 跨层通信

当父组件需要**命令式访问**子组件内部状态时（如关闭弹窗时提取播放进度），使用 `ref` + `defineExpose`：

```javascript
// 子组件
defineExpose({ getCurrentTime, isCurrentlyPlaying, pausePlayback })

// 父组件
const playerRef = ref(null)
const time = playerRef.value?.getCurrentTime()
```

已使用: `video-player.vue`（`init/destroy/errorType`，供媒体管理页命令式销毁与弹窗判断编码错误）、`podcast-player.vue`（保留 `getCurrentTime/isCurrentlyPlaying/pausePlayback` 兼容查询，播放状态实际来自 playerStore）

## 时间戳处理

- 后端存 naive UTC 时间戳（无时区信息），序列化为 `"2026-02-14T10:00:00"` 格式
- 前端必须用 `dayjs.utc(t).local()` 先标记为 UTC 再转本地时间:
```javascript
import dayjs from 'dayjs'
// ✅ 正确 — 先标记 UTC 再转本地
dayjs.utc(item.collected_at).local().format('YYYY-MM-DD HH:mm')
// ❌ 错误 — dayjs(t) 会当作本地时间解析
dayjs(item.collected_at).format('YYYY-MM-DD HH:mm')
```
- 推荐使用 `src/utils/time.js` 中的 `formatTimeShort()` / `formatTimeFull()` 工具函数
