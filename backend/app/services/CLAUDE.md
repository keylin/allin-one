# Services 层开发规范

## 目录结构

```
services/
├── collectors/          # 数据采集器（每种 SourceType 一个）
│   ├── base.py          # BaseCollector 接口
│   ├── rss.py           # RSSCollector（统一处理 rss.hub 和 rss.standard）
│   ├── web_scraper.py   # ScraperCollector (L1/L2/L3)
│   ├── akshare.py       # AkShareCollector (金融时序写 data_points)
│   ├── podcast.py       # PodcastCollector (Apple Podcasts)
│   ├── generic_account.py # GenericAccountCollector
│   ├── file_upload.py   # FileUploadCollector
│   └── utils.py         # 采集器工具函数
│   # 注: sync.* 类型无 Collector，由外部脚本或 Worker 内置 Fetcher 通过 API 推送
├── sync/               # 外部数据同步服务
│   ├── base.py          # BaseSyncFetcher 接口
│   ├── bilibili.py      # B站同步
│   ├── wechat_read.py   # 微信读书同步
│   ├── emby.py          # Emby 媒体库只读同步（影视资料库）
│   └── upsert.py        # 通用 upsert 逻辑
├── scheduling/          # 智能调度服务
│   ├── calculator.py    # SchedulingService (间隔计算)
│   ├── config.py        # SchedulingConfig (调度参数)
│   ├── helpers.py       # 辅助函数
│   ├── periodicity.py   # 周期性分析
│   └── hotspot.py       # 热点检测
├── publishers/          # 消息推送
│   ├── email.py
│   └── dingtalk.py
├── blob_store.py        # 双后端去重存储：<5MB 写 assets.data (bytea)，>=5MB 与 captures 写 data/blobs/<sha256> + GC/校验
├── item_events.py       # 事件引擎（append / amend / retract）与 item_states 确定性投影服务
├── promotion.py         # 流→存晋升服务（手动收藏 post 生成独立 doc 副本并落地全部远程资源）与手动视频下载落地
├── search_service.py    # 跨 REST 与 MCP 共享的 ILIKE + pg_trgm 统一检索构建器
├── content_retention.py # 流条目分层清理（无事件物理删除 vs 有事件压缩为轻量壳）
├── chat_service.py      # 内容 AI 对话服务（落库于 item_states.extra.chat_history）
├── dedup.py             # SimHash 去重（重复关联写 item_links rel='duplicate_of'）
├── enrichment.py        # 网页正文提取与反爬识别辅助（供收藏晋升 promotion.py 复用）
├── film_library.py      # 影视资料库：影片 upsert / 用户标记 / TMDb 客户端 / 序列化（路由、Fetcher、MCP 共用）
├── book_metadata.py     # 书籍元数据服务
├── media_detection.py   # 媒体检测
├── rsshub_sync.py       # RSSHub 同步服务
├── scheduling_service.py # 向后兼容入口 → scheduling/
├── source_cleanup.py    # 数据源清理
└── source_service.py    # 数据源共享校验函数（Router 与 MCP server 共用）
```

## 采集与异步晋升流程

### 1. 采集（调度器 → 采集器 → ContentItem `ready`）
```
Procrastinate periodic (每1分钟) → check_and_collect_sources()
  → 查询 next_collection_at <= now 的活跃数据源
  → 对每个到期的源 defer collect_single_source 到 scheduled 队列
  → collect_single_source(source_id):
    → 按 source_type 获取对应的 Collector
    → collector.collect(source) → list[ContentItem] (pipeline_status='ready')
    → SimHash 跨源去重写 item_links(rel='duplicate_of')
    → 更新调度状态与 CollectionRecord
```

### 2. 异步落地（收藏晋升 / 手动视频下载）
```
手动收藏 post → ensure_promotion_skeleton() 创建 doc(pipeline_status='processing') + derived_from 关联
  → Procrastinate pipeline 队列执行 run_post_promotion(doc_id)
  → promotion.execute_promotion(): 抓全文 + 下载插图/主媒体落地 assets + 改写 img 为 /api/assets/<id>
  → 三项判据全部满足后置为 'ready'，否则置为 'failed'
```

## 采集器开发

所有采集器实现此接口:
```python
class BaseCollector(ABC):
    @abstractmethod
    async def collect(self, source: SourceConfig, db: Session) -> list[ContentItem]:
        """从数据源抓取新条目。去重在 DB 层处理。"""
```

SourceType → Collector 映射见 `app/services/collectors/__init__.py` 中的 COLLECTOR_MAP。

没有 BilibiliVideoCollector 或 YouTubeVideoCollector。B站/YouTube 视频通过 RSSHub 发现，登记为 `referenced` 态 `Asset`（`role=enclosure`），在手动收藏晋升（`post -> doc`）或手动视频下载时落地。

**B站动态 feed 的视频提取（2026-12-15）**：RSSHub `followings/dynamic` 路由的条目 link 永远是 `t.bilibili.com` 动态页（图文/纯文字动态也一样），真实视频地址只在源参数 `embed=1` 时以 `<iframe src="player.bilibili.com/player.html?aid=..&bvid=..">` 形式出现在描述 HTML 里。`media_detection.detect_media_from_embed_html` 从 iframe 提取并归一化为 `bilibili.com/video/BVxxx`（bvid 优先，老视频回退 `avxxx`）。**陷阱：feedparser 默认净化会剥掉 `<iframe>`**——RSSCollector 检测到 feed 文本含 `player.bilibili.com` 时额外做一次 `sanitize_html=False` 解析，媒体检测用未净化副本，存储的 `raw_data` 仍是净化后的版本。源参数 `embed=0` 时 feed 里没有任何视频地址，采集端无能为力（「我古子」源曾因此全部视频动态不可播放）。

`sync.*` 类型不走 Collector，通过同步 API 推送数据。支持两种同步模式:
- **internal**（Worker 内置 Fetcher）: 微信读书、B站、Emby 可通过 `/api/sync/run/{source_type}` 在服务端直接触发（均先将原始响应写入 `captures` 再派生条目与事件）
- **script**（外部脚本）: Apple Books 等需要本地数据的走外部脚本推送至 `/api/sync/push`
- 同步 API: `api/routes/sync.py`（统一状态 `/status`、初始化 `/setup`、运行 `/run/{source_type}` 与外部推送 `/push`）

## 三层内容字段

`ContentItem` 有三个内容字段:
1. `raw_data` (JSONB) — 采集或同步时写入的原始结构化载荷
2. `body` (Text) — 干净正文（采集提取、网页富化或收藏晋升改写后的 HTML/Markdown）
3. `analysis_result` (JSONB) — 按需派生分析结果（写入须带 `{model, model_version, prompt_version, produced_at}`，D24）

### ScraperCollector 的去重键（2026-09-20）

`external_id = md5(规范化后的绝对链接)`，没有链接才退回 `md5(源地址|标题)`。规范化 = 补全为绝对地址 + 去掉 `#fragment`。**不要把列表序号掺进去重键**：榜单类页面（如 V2EX 热帖）的排名和 `#replyN` 时刻在变，掺了序号或原始链接，同一条内容每次采集都会被当成新的。L1 抓取带一个固定、自洽的桌面浏览器 UA。

> 背景：RSSHub 给每个出站请求套一组随机生成的浏览器指纹，V2EX 的 Cloudflare 对整个域名返回 403（`/v2ex/*` 全部 503）；关掉随机指纹（`NO_RANDOM_UA`）或固定 UA 又会让 `/reuters/*` 失败——两者在 RSSHub 这一层不可兼得，且开关是全局的。所以「v2ex热帖」曾改用 `web.scraper` 直接抓 `https://www.v2ex.com/?tab=hot`，`item_selector` 用 `:not(:has(a.node[href="/go/promotions"]))` 排掉推广节点。**改 RSSHub 的全局配置前，必须把所有走 RSSHub 的数据源逐个测一遍。**
>
> **后续（2026-12-16）**：上游 #23372（2026-09-24）已按路由修复——v2ex 各路由出站显式指定标准 `user-agent`（`config.ua`）覆盖随机指纹，不动全局开关。RSSHub 镜像升级到 2026-12-16 构建后，「v2ex热帖」已切回 `rss.standard`（`http://rsshub:1200/v2ex/topics/hot`），feed description 自带帖子全文，采集即有全文。升级后全部 9 个活跃 RSSHub 源批量采集验证通过。注意：新版 bilibili `getPublicUserCard`（card API）不带标准 UA，容器冷启动初期偶发 B站 -352 风控（实测数分钟内自愈，正常 UA 直连 10/10 通过）；若复发，上游修法同 v2ex（给该调用显式 UA）。
