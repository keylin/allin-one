# Allin-One

个人信息聚合与智能分析平台。从 RSS/YouTube/网页等渠道自动采集内容，通过外部同步脚本接入 Bilibili/微信读书/Apple Books 等个人数据，经 LLM 分析后结构化呈现。

## 核心架构约束

系统有**两条主线**，性质不同、各有一等表达。2026-09 审计前资料库借住在信息流的抽象里，是当时多数混乱的根源（见 `docs/audit_2026-09_architecture.md`）。

| | 信息流 (stream) | 资料库 (library) |
|---|---|---|
| 内容 | RSS / 播客 / 网页抓取等时效性内容 | 影视、电子书、书签、笔记、上传文件、同步来的视频 |
| 进入方式 | **采集**（Collector，增量追加，可调度） | **同步**（内置 Syncer 全量对账 / 外部推送）或手工添加 |
| 后续处理 | 入库即 READY；手动收藏触发 `post -> doc` 异步晋升落地 | 入库即 READY；元数据补全各领域自理 |
| 清理 | 按保留期自动清理，收藏 / 有笔记 / 被引用条目受保护 | **永不自动清理** |

- **内容的领域身份与策略只看 `backend/app/models/kinds.py`（`content_items.kind`）**：9 个已登记领域（`post` / `doc` / `film` / `music` / `book` / `note` / `brief` / `bookmark` / `file`）共享一张 `content_items` 表，各自的保留期、状态词表、事件词表、检索字段与收藏晋升规则（`post -> doc`）全部声明在 `kinds.py` 注册表。禁止从 `source_type`、媒体 MIME 或 `raw_data` 的键去反推领域身份。
- **事件为真相，状态为投影**：一切用户表态与互动事实只追加写入 `item_events`（修改与撤销走 `amend` / `retract`，绝不原地 UPDATE/DELETE），`item_states` 的表态字段由 `services/item_events.py` 按优先级（`manual`/`avatar:*` > `sync:*`）确定性投影生成；观测字段（`progress` / `extra.position`）直接写 `item_states`。
- **双后端去重存储与从属资源（`captures` + `assets`）**：关于我的原始载荷写 `captures`（本体存 `data/blobs/<sha256>`）；条目从属资源写 `assets`（`referenced -> landed`），`< 5MB` 内联存 PostgreSQL `assets.data`（`bytea`, `STORAGE EXTERNAL`），`>= 5MB` 存 `data/blobs/<sha256>`，统一经 `/api/assets/{asset_id}`（支持 ETag 与 HTTP Range）读取，不再有独立 `media_items` 表或 `/media` 页面。内容寻址别名 `/api/assets/blob/<sha256>`：同字节跨条目共享一个 immutable URL（浏览器缓存去重），供高重复资源（音乐封面）使用。远程视频/网页封面另经**同源代理** `/api/content/thumb/<token>`（`token=urlsafe_b64(封面URL)`，仅放行 `ytimg/youtube/ggpht/googleusercontent` 白名单，5MB 上限，auth 豁免以便 `<img>` 直读）转发——后端容器能直连这些主机，浏览器只跟本站通信，规避国内直连 Google 失败导致的卡片空白。
- **通用接口与分层清理**：REST 统一收敛到 `/api/content`（列表 / 分面 `/facets` / 事件 `/events` / 检索 `/search` / 标记 `/{id}/mark`）与 `/api/sync/push`；MCP 统一为 `list_items` / `get_item` / `search_items` / `mark_items` / `get_series`。流过期条目在 `services/content_retention.py` 中分层处理：无事件直接删除，有事件压缩为轻量壳（保留标题与事件时间线，回收正文与文件）。
- **信息流口径统一带 `FEED_SCOPE`**：通用内容列表（未指定 `kind` 时）、未读数、仪表盘默认作用域均读取 `kinds.py` 中 `in_feed=True` 的类型。
- **关于「源类型」的知识只在 `backend/app/models/source_types.py` 定义一次**：执行器（collector / syncer / push / none）、默认 kind、能否调度、是否需凭证、所属领域、自动同步间隔、是否已实现。新增源类型 = 在注册表加一条 + 写执行器；禁止在别处自维护类型名单或按 `sync.` 前缀判断。`COLLECTOR_MAP` / `SYNC_FETCHERS` 在导入时与注册表对账。
- **「能不能采集」由注册表在入口处强制**：调度器、采集任务、采集端点对非采集型数据源一律拒绝（400），不写采集记录、不动调度状态。同步型由同步面板 / 自动同步驱动，运行记录在 `sync_task_progress`（内置同步、外部推送都写）；采集型的运行记录在 `collection_records`，它同时是调度算法的输入。
- **异步任务取代通用步骤编排器（D38）**: 通用 JSON 模板编排流水线（`pipeline_templates` / `pipeline_executions` / `pipeline_steps` / `prompt_templates`）已裁撤；普通采集与录入直接入库为 `READY`，全文抓取与资源落地由收藏晋升（`services/promotion.py`）和手动视频下载直接通过 Procrastinate `pipeline` 队列任务执行。
- **全文抓取分级**: L1 HTTP → L2 Crawl4AI → L3 Browserless，按需升级。
- **时序数据走 `data_points`**：无主语的时间序列（金融指标等）登记于 `backend/app/models/series_registry.py`，统一写 `data_points` 列式表、不产出 `ContentItem`。
- **数据目录**: `data/` 在项目根目录（非 backend/data/），backend 和 worker 共享同一挂载
- **迁移先于切换**: `deploy-home-server.sh` 用新镜像跑迁移成功后才重建容器，所以迁移必须对旧代码向后兼容（加列 / 加表 / 加索引）；破坏性变更拆两次发布。

## 技术栈

后端 Python 3.11+ (FastAPI + PostgreSQL + Procrastinate)，前端 Vue 3 + Vite + TailwindCSS，部署 Docker Compose。
RSSHub 生成非标准平台 feed，RSS 采集通过 feedparser 直连。

## 常用命令

```bash
# 开发
cd backend && uvicorn app.main:app --reload --port 8000
cd frontend && npm run dev

# 任务 Worker (两个进程，队列隔离)
cd backend && procrastinate --app=app.tasks.procrastinate_app.proc_app worker --concurrency=4 --queues=pipeline
cd backend && procrastinate --app=app.tasks.procrastinate_app.proc_app worker --concurrency=2 --queues=scheduled

# 数据库迁移
cd backend && alembic revision --autogenerate -m "description"
cd backend && alembic upgrade head

# 部署（本地开发容器）
docker compose up -d --build

# 部署到家庭服务器生产环境（在服务器本机执行）
./deploy-home-server.sh          # 全流程：rsync → 构建 → 用新镜像跑迁移 → up -d → 健康检查；镜像源拉不动时自动切换候选源
./deploy-home-server.sh quick    # 增量：rsync + force-recreate 四个应用容器，秒级生效（仅纯后端代码改动，见下）
./deploy-home-server.sh status   # 容器状态

# 开发环境（本机 dev 实例，与生产完全隔离，见下「开发环境」段）
./deploy-dev.sh                  # 部署主工作树当前分支到 dev（API 8010 / MCP 8011）
./deploy-dev.sh deploy <branch>  # 部署指定分支（独立 detached worktree，不动主工作树）
./deploy-dev.sh quick [branch]   # 增量：纯后端代码改动，秒级
./deploy-dev.sh sync-data        # 生产 → dev 单向数据同步（手动触发，重建 dev 库）
./deploy-dev.sh status           # dev 容器状态
```

**增量 vs 全量**：四个应用容器（`allin-one` / 两 worker / `allin-mcp`）的 compose 已配 `./backend/app:/app/app:ro` 只读代码卷（mcp 另挂 `mcp_server.py`），代码来自挂载而非镜像。**纯后端代码、无 requirements/前端/迁移变更**走 `quick`（rsync + recreate，跳过构建，~30s）；涉及依赖、前端产物或数据库迁移一律走全流程 `deploy`。`quick` 会**自愈代码卷挂载**：compose 缺挂载时由 `ensure_code_mounts` 幂等注入（备份 `.pre-mounts.bak` → 注入 → `compose config` 校验 → 失败回滚），全新环境可直接跑 quick，无需手工编辑机器本地 compose。代码卷配置随仓库脚本走，机器本地 compose 仍被 rsync 排除、不被覆盖。

生产目录 `/opt/allin-one` 是仓库的 rsync 镜像，不是 git checkout；其中 `docker-compose.home-server.yml`、`.env`、`.restic-password`、`.backup.env` 是机器本地文件，不在仓库、不会被同步覆盖。**发版一律跑 `deploy-home-server.sh`（全流程或 quick），不要手工 rsync / docker build**。备份脚本 `scripts/backup-home-server.sh`（pg_dump + data/ → restic，见 `docs/system_design.md` §9.3）**手动运行**；systemd timer 已装但按用户决定停用。

**开发环境（dev 实例，2026-12-26 起，D51）**：`deploy-dev.sh` + `docker-compose.dev.yml`（进仓库）固化本机 dev 实例：目录 `/opt/allin-one-dev`，容器 `allin-dev-*`，镜像 `allin-one:dev`，端口 API **8010** / MCP **8011** / PG 调试 127.0.0.1:5433。分支经独立 detached worktree（`/opt/allin-one-dev-src`，脚本专用）检出，**不动主工作树的分支与未提交内容**；部署的是已提交代码，新文件须先 commit。compose 与部署脚本属基建、恒取当前仓库版本（旧分支不含它们也能部署）。隔离红线：独立网络 / PG 卷 / data 目录；dev compose **不挂 docker.sock、不挂 /project compose/.env**（应用内重建容器的代码路径在 dev 显式降级）；脚本硬性拒绝目标为生产目录。数据经 `scripts/dev-sync-data.sh` **单向手动同步**（生产只读 pg_dump + rsync；不装 timer，用户决定）：重建 dev 库 → restore → rsync data/ → **消毒**（Songloft 凭证 base_url 置空——dev 的音乐收藏/编辑/删除写穿显式 400，绝不写真实 Songloft；`schedule_enabled` 全关——dev 不自动采集，手动采集与 dev UI 重新启用不受影响；清空 Procrastinate 待执行任务——不重放生产队列）→ dev 镜像跑迁移 → 启动 → 行数比对。每次同步重建 dev 库，dev 自造测试数据会被冲掉。`.env`/`certs` 首次运行自动从生产拷贝（`CREDENTIAL_ENCRYPTION_KEY` 必须与生产一致，否则快照中的加密凭证解不开）。

## 代码规范

- Python: PEP 8, type hints, async/await 优先
- Vue: `<script setup>` Composition API
- 命名: snake_case (Python), camelCase (JS), kebab-case (文件名)
- Git: `feat:`, `fix:`, `refactor:`, `docs:`, `chore:` 前缀
- **时间戳**: 全项目使用 `from app.core.time import utcnow`，禁止 `datetime.now(timezone.utc)`（详见 `backend/CLAUDE.md` 时间戳陷阱章节）
- **文档同步**: 完成涉及架构、API、数据模型、枚举、配置、部署方式等变更后，须主动评估并更新 `docs/` 和 `CLAUDE.md` 系列文档。评估标准见 `.claude/agents/doc-maintainer.md` 中的变更类型→文档映射矩阵。有把握的直接更新，不确定的才问用户。文档变更随功能代码同 commit，保持原子性；纯文档维护（定期对齐、批量校正）才用独立 `docs:` commit。

## 项目组织规范

### 脚本与临时文件管理

项目使用标准化目录结构管理脚本和临时文件：

```
allin-one/
├── scripts/          # 脚本目录（提交到 git）
│   ├── init/         # 初始化脚本（数据库设置等）
│   ├── migration/    # 数据迁移脚本（保留历史记录）
│   ├── verify/       # 验证脚本（按功能分子目录，如 verify/timezone/）
│   ├── utils/        # 可复用工具脚本
│   └── README.md     # 脚本目录说明文档
└── .temp/            # 纯临时文件（.gitignore 忽略，不提交）
```

**规则**：
- **验证脚本**: 放在 `scripts/verify/<功能名>/`，有长期价值的提交到 git，一次性的可选择性保留
- **临时文档**: 放在 `.temp/`，内容整理后归档到正式文档或 commit message，不提交到 git
- **工具脚本**: 可复用的放在 `scripts/utils/`，提交到 git
- **迁移脚本**: 放在 `scripts/migration/`，保留历史记录
- **初始化脚本**: 放在 `scripts/init/`，如数据库初始化 SQL

**示例**：
```bash
# 创建验证脚本
mkdir -p scripts/verify/feature-name
vim scripts/verify/feature-name/verify_feature.py

# 临时文档（验证后删除或归档）
echo "临时笔记" > .temp/notes.md

# 工具脚本
vim scripts/utils/cleanup_data.py
```

详细说明见 `scripts/README.md`。

## 关键决策

- PostgreSQL: 单一 PG 实例，应用数据 + Procrastinate 任务队列共用 `allinone` database
- Procrastinate (非 Celery/Huey): PG-backed 任务队列，同一数据库管所有状态，无额外依赖
- Worker 双进程队列隔离: `pipeline` 队列 (concurrency=4) 跑流水线步骤，`scheduled` 队列 (concurrency=2) 跑定时采集/报告/清理，互不阻塞
- 定时任务由 Procrastinate worker 的 periodic 功能驱动，FastAPI 进程为纯 API 服务器
- 前后端同容器: Vite 构建产物由 FastAPI 静态服务
- 凭证加密: `platform_credentials.credential_data` 使用 Fernet 对称加密 (`CREDENTIAL_ENCRYPTION_KEY` 环境变量)，未配置时透传明文，兼容历史数据
- DB 连接池: `DB_POOL_SIZE`（默认 10）/ `DB_MAX_OVERFLOW`（默认 5）环境变量控制，各容器独立配置
- LLM API Key 加密存储: `system_settings` 中 `api_key/token/password/secret` 关键词的键值与 `credential_data` 同套 Fernet 加密；`GET /api/settings` 返回解密后掩码（显示末 4 位原始字符）
- 源是否在采集 = `is_active AND schedule_enabled` **两个字段的与**（`scheduled_tasks.py` 选源条件，对应索引 `ix_source_next_collection`）。两者语义不同：`is_active` 是源的启停，前端源列表的开关改的是它；`schedule_enabled` 是定时采集开关，只有源类型注册表里 `schedulable` 的类型才可能为 true（建源 / 改源 / 导入时强制，调度器选源时再校验一次）。**排查「某源为何不采集/为何还在采集」必须同时查两个**，只看其一会误判。重新启用时前端会顺带把可调度数据源（接口返回的 `schedulable`）的 `schedule_enabled` 恢复为 true（见 SourcesView 的 restoreSchedule）
- 内容过滤器（无表无字段，三层分离）: **定义层** `system_settings` 的 `content.filters`（`{version, filters[]}`，每个过滤器 = `{id,name,emoji,pinned,order,conditions}`，conditions 覆盖 source_ids / media_type / status / unread / favorited / date_range / tag / q 全部维度）；**状态层** `stores/contentFilter.js` 是数据消费状态的唯一所有者，持有「定义 + 当前激活 + 临时覆盖(overrides)」，其 `params` computed 是列表请求参数的唯一来源；**消费端** FeedView 只渲染 pinned 过滤器的快捷方式并读 store，不自行拼装筛选参数，**配置端** 设置 → 内容过滤器 负责增删改。两端只经 store 与 settings 通信。
  - 筛选条（chip 区）只渲染 `overrides`，绝不渲染过滤器自身的条件——否则选中一个含 55 个来源的过滤器会把它们全铺成标签，这是历史上返工两次的形态。过滤器自身条件由快捷方式高亮表达。
  - 分类是消费视角不是源的属性，**不要给 `source_configs` 加 purpose 之类的字段**；同一个源在不同过滤器里可归不同组。
  - 外部消费方（the-one 的 `scripts/intel-query.py`）读同一个 key，**按名字正列取「情报」过滤器的 source_ids**（2026-09-10 起；早先的「全部源 − 浏览类」排除法已废弃——过滤器允许重叠，排除法会把同时在浏览里的源踢出研判池），只取 source_ids、忽略过滤器的 unread / date_range 等消费条件；未被覆盖的新源在 stderr 提示；`--all-sources` 为逃生阀；旧 `feed.source_groups` 仍可回退
- MCP 金融数据源: 蚂蚁 financial-data API 为主源（`FINANCIAL_DATA_*` 环境变量，key 走基础设施密钥模式，不经 system_settings+Fernet），akshare/雪球为降级路径；`FINANCIAL_DATA_ENABLED=false` 或留空 API key 即一键全量回退，详见 `docs/system_design.md` §10.6

## 文档导航

- the-one `_spec/base/`（`10-立项.md` `20-架构.md` `30-模型.md` `40-流程.md` `50-用例.md` `60-运维.md`，2026-09-28 从本仓库 `docs/` 迁出）— **现状全景**：只写系统今天是什么样（定位与场景、领域与分层、现有表与存储、链路与业务操作、用法与验证、环境 / 部署 / 运行 / 备份 / 监控 / 密钥 / 故障），不写判断逻辑；每章头部有核实日期，改了架构 / 模型 / 流程 / 部署后同步更新
- `docs/product_spec.md` — 产品方案 PRD
- `docs/system_design.md` — 系统架构与 API 规范
- `docs/business_glossary.md` — 业务术语与枚举定义
- `docs/audit_2026-09_architecture.md` — 2026-09 架构审计：现状、根因、目标模型、分阶段对齐记录
- `docs/design_data_model.md` — 个人内容系统的数据模型与存储模型（v1.3.2：灵魂三原则、8 表 + 3 注册表、事件为真相/状态为投影、5MB 双后端存储、5 阶段演进路线）。决策与待定项在 the-one `_spec/决策记录.md`（现状 / 目标规格在 `_spec/base`、`_spec/goal`）
- `backend/CLAUDE.md` — 后端开发规范
- `backend/app/services/CLAUDE.md` — Pipeline/Collector 开发规范
- `frontend/CLAUDE.md` — 前端开发规范
