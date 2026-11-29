# Services 层开发规范

## 目录结构

```
services/
├── pipeline/            # 流水线引擎（编排器、执行器、注册表）
│   ├── registry.py      # 步骤定义 + 内置模板
│   ├── orchestrator.py  # 为 ContentItem 创建 PipelineExecution
│   └── executor.py      # 执行步骤，管理状态转换
├── collectors/          # 数据采集器（每种 SourceType 一个）
│   ├── base.py          # BaseCollector 接口
│   ├── rss.py           # RSSCollector（统一处理 rss.hub 和 rss.standard）
│   ├── web_scraper.py   # ScraperCollector (L1/L2/L3)
│   ├── akshare.py       # AkShareCollector (金融数据)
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
├── analyzers/           # LLM 分析
│   └── llm_analyzer.py  # 使用 OpenAI 兼容 SDK 的 LLMAnalyzer
├── publishers/          # 消息推送
│   ├── email.py
│   └── dingtalk.py
├── blob_store.py        # 双后端去重存储：<5MB 写 assets.data (bytea)，>=5MB 与 captures 写 data/blobs/<sha256> + GC/校验
├── item_events.py       # 事件引擎（append / amend / retract）与 item_states 确定性投影服务
├── promotion.py         # 流→存晋升服务（手动收藏 post 生成独立 doc 副本并落地全部远程资源）
├── search_service.py    # 跨 REST 与 MCP 共享的 ILIKE + pg_trgm 统一检索构建器
├── content_retention.py # 流条目分层清理（无事件物理删除 vs 有事件压缩为轻量壳）
├── chat_service.py      # 内容 AI 对话服务（落库于 item_states.extra.chat_history）
├── dedup.py             # SimHash 去重（重复关联写 item_links rel='duplicate_of'）
├── enrichment.py        # 内容富化 (enrich_content 步骤实现)
├── ebook_parser.py      # 电子书解析
├── film_library.py      # 影视资料库：影片 upsert / 用户标记 / TMDb 客户端 / 序列化（路由、Fetcher、MCP 共用）
├── book_metadata.py     # 书籍元数据服务
├── media_detection.py   # 媒体检测
├── rsshub_sync.py       # RSSHub 同步服务
├── scheduling_service.py # 向后兼容入口 → scheduling/
├── source_cleanup.py    # 数据源清理
└── source_service.py    # 数据源共享校验函数（Router 与 MCP server 共用）
```

## 两条独立流程：采集 vs 处理

### 流程 1：采集（调度器 → 采集器 → ContentItem）
```
Procrastinate periodic (每1分钟) → check_and_collect_sources()
  → 查询 next_collection_at <= now 的活跃数据源
  → 对每个到期的源 defer collect_single_source 到 scheduled 队列
  → collect_single_source(source_id):
    → 按 source_type 获取对应的 Collector
    → collector.collect(source) → list[ContentItem]
    → 通过 (source_id, external_id) 唯一约束去重
    → 创建 ContentItem 行 (status=pending)
    → 创建 CollectionRecord
    → SchedulingService.update_next_collection_time(source) 更新下次采集时间
```

### 流程 2：处理（编排器 → 执行器 → 步骤）
```
对每条新 ContentItem:
  → orchestrator.trigger_for_content(content) → PipelineExecution
    → 读取 source.pipeline_template_id → PipelineTemplate
    → 从 template.steps_config 创建 PipelineStep 行（步骤完全来自模板，不再自动注入）
    → 无模板时直接标记 content.status = READY
  → orchestrator.async_start_execution(execution_id)
    → 通过 Procrastinate defer 入队第一个步骤到 pipeline 队列
  → execute_pipeline_step(execution_id, step_index)
    → STEP_HANDLERS[step_type](context) → output_data
    → executor.advance_pipeline() → 下一步或完成
```

**关键**: 这两条流程完全独立。采集器产出 ContentItem，流水线处理 ContentItem。流水线绝不包含 fetch/collect 步骤。

## 采集器开发

所有采集器实现此接口:
```python
class BaseCollector(ABC):
    @abstractmethod
    async def collect(self, source: SourceConfig, db: Session) -> list[ContentItem]:
        """从数据源抓取新条目。去重在 DB 层处理。"""
```

SourceType → Collector 映射见 `app/services/collectors/__init__.py` 中的 COLLECTOR_MAP。

没有 BilibiliVideoCollector 或 YouTubeVideoCollector。B站/YouTube 视频通过 RSSHub 发现，由流水线的 `localize_media` 步骤处理。

`sync.*` 类型不走 Collector，通过同步 API 推送数据。支持两种同步模式:
- **internal**（Worker 内置 Fetcher）: 微信读书、B站、Emby 可通过 `/api/sync/run/{source_type}` 在服务端直接触发（均先将原始响应写入 `captures` 再派生条目与事件）
- **script**（外部脚本）: Apple Books 等需要本地数据的走外部脚本推送至 `/api/sync/push`
- 同步 API: `api/routes/sync.py`（统一状态 `/status`、初始化 `/setup`、运行 `/run/{source_type}` 与外部推送 `/push`）

## 步骤处理器开发

步骤处理器在 `app/services/pipeline/steps/` 目录中，每种步骤一个文件。每个处理器接收 context 字典:
```python
context = {
    "execution_id": str,
    "content_id": str,           # 始终存在
    "source_id": str,
    "template_name": str,
    "content_url": str,          # 来自 ContentItem.url
    "content_title": str,
    "step_type": str,
    "step_config": dict,         # 来自模板步骤定义
    "previous_steps": {          # 上游步骤的输出
        "enrich_content": {"full_text": "...", ...},
        ...
    }
}
```

处理器返回的字典成为 `step.output_data`:
```python
def _handle_xxx(context: dict) -> dict:
    # 从 context["step_config"] 读取配置
    # 从 context["previous_steps"] 读取上游输出
    # 执行处理，按需更新 ContentItem 字段
    return {"status": "done", "key": "value"}
```

在 `app/services/pipeline/steps/__init__.py` 的 `STEP_HANDLERS` 字典中注册处理器。`pipeline_tasks.py` 仅向后兼容再导出。

**执行模式**: 一条流水线在同一个 worker slot 内通过内联循环跑完所有步骤（`while current_index is not None`），避免每步之间经过 PG 队列往返带来的延迟。

### localize_media 步骤输出

`localize_media` 处理器遵循 `kinds.py` 的按需落地规则（`post` 仅在收藏晋升或永久保留时下载实体，平时只登记 `referenced` 态 `Asset`；`doc`/`file` 必须落地为 `landed`），其 `output_data` 包含：
- `status`: "done" | "skipped"
- `assets_landed`: 落地的 `Asset` 数量
- `has_video`: 是否包含已落地视频

## 关键步骤 vs 非关键步骤

- `is_critical: True` → 失败则整条流水线停止 (status=failed)
- `is_critical: False` → 失败则标记为 skipped，流水线继续
- 惯例: 模板中第一个处理步骤设为关键，其余为非关键

## 内置流水线模板

内置模板定义见 `app/services/pipeline/registry.py` 中的 BUILTIN_TEMPLATES。
模板包含所有步骤（含 extract_content、localize_media），Orchestrator 不再自动注入预处理步骤。

## 三层内容模型

ContentItem 有三个内容字段，逐步填充:
1. `raw_data` (JSONB) — 采集时由 Collector / Syncer 设置
2. `body` (Text) — 由 extract_content/enrich/translate/transcribe 步骤填充的干净正文
3. `analysis_result` (JSONB) — 由 analyze_content 步骤填充的结构化 AI 结果

## LLM 分析器模式

```python
class LLMAnalyzer:
    def __init__(self):
        # LLM 配置从 system_settings 表读取（非环境变量）
        config = get_llm_config()
        self.client = AsyncOpenAI(
            api_key=config.api_key,
            base_url=config.base_url
        )
        self.model = config.model

    async def analyze(self, content: str, prompt: PromptTemplate) -> dict:
        # 确定响应格式
        output_format = prompt.output_format or "json"
        response_format = {"type": "json_object"} if output_format == "json" else None

        response = await self.client.chat.completions.create(
            model=self.model,
            messages=[
                {"role": "system", "content": prompt.system_prompt},
                {"role": "user", "content": prompt.user_prompt.format(content=content)}
            ],
            response_format=response_format
        )

        result_text = response.choices[0].message.content

        if output_format == "json":
            return json.loads(result_text)
        else:
            return {"content": result_text, "format": output_format}
```

### ScraperCollector 的去重键（2026-09-20）

`external_id = md5(规范化后的绝对链接)`，没有链接才退回 `md5(源地址|标题)`。规范化 = 补全为绝对地址 + 去掉 `#fragment`。**不要把列表序号掺进去重键**：榜单类页面（如 V2EX 热帖）的排名和 `#replyN` 时刻在变，掺了序号或原始链接，同一条内容每次采集都会被当成新的。L1 抓取带一个固定、自洽的桌面浏览器 UA。

> 背景：RSSHub 给每个出站请求套一组随机生成的浏览器指纹，V2EX 的 Cloudflare 对整个域名返回 403（`/v2ex/*` 全部 503）；关掉随机指纹（`NO_RANDOM_UA`）或固定 UA 又会让 `/reuters/*` 失败——两者在 RSSHub 这一层不可兼得，且开关是全局的。所以「v2ex热帖」改用 `web.scraper` 直接抓 `https://www.v2ex.com/?tab=hot`，`item_selector` 用 `:not(:has(a.node[href="/go/promotions"]))` 排掉推广节点。**改 RSSHub 的全局配置前，必须把所有走 RSSHub 的数据源逐个测一遍。**
