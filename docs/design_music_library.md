# 技术方案: 音乐资料库 (Music Library)

> 版本: v1.0 | 日期: 2026-12-19 | 状态: Phase 1 已上线生产（2026-12-26 切换，见 §8 切换门）；Phase 2 待开发（决策见 the-one `_spec/决策记录.md` D43）
> 先例: `design_film_library.md`（影视库）。本方案复刻其模式：Songloft 扮演 Emby 的角色。

---

## 1. 背景与目标

Songloft 是家庭音乐服务（home-server `192.168.1.103:58091`，小米音箱 MIoT 插件 + Web 播放），只知道"盘上有什么、播过什么"。用户要的不是 Songloft 的镜像，而是：

1. **曲库与播放事实**同步进 allin-one，作为行动证据（与影视库同构）。
2. **行为记录**（跳过/暂停/完成度）长期留存——Songloft 容器日志只保留 ~28 天（10MB×3 轮转），API 不提供行为数据，过期不可再生。
3. **推荐闭环**：基于行为证据定期刷新专属推荐歌单、推荐歌曲；存量策展歌单由用户主动触发更新。

非目标：allin-one 不做播放控制（播放/音箱控制留在 Songloft）；不自动改写手工策展歌单；不依赖外部元数据服务（FLAC 本地标签即元数据源）；不建口味画像缓存（推荐一律现拉最新库与事件，继承影视库口径）。

### 核心原则

- **复用现有体系**：曲目是 ContentItem 的一种（`kind=music`），走注册表（`kinds.py` + `source_types.py`）+ BaseSyncFetcher 同步框架 + item_events 事件体系，不引入新顶层实体。第一期预计**零新表、零迁移**（kind 是字符串列；标记走通用 set:* 投影）。
- **事实与主张分层**：Songloft 的播放聚合是行动证据（raw_data），用户收藏/评分/标签是主张（set:* 事件），分开存、投影规则保证同步不覆盖手动。
- **聚合不冒充事件**：play_history 是按上下文聚合的（无逐次时间戳），只进 raw_data，**不写 played 事件**。逐次 played 事件只来自行为日志的真实时间戳。这是"事件为真相"的硬边界。
- **只读曲库同步**：同步器只调 Songloft GET 接口。写入仅限推荐闭环的专属歌单通道（§7），且只走 REST。
- **浏览零外部调用**：封面同步时落地 assets（字节内容地址共享，§2.6），列表/详情只读本地——继承影视海报代理拖死后端的教训。

### 业界参照与偏离（设计方法：参考通行方案，确立新边界）

| 参照 | 借鉴 | 因数据主权偏离 |
|---|---|---|
| ListenBrainz / Last.fm scrobble | 逐次播放事件模型（时间戳 + 曲目 + 收听时长），即本方案的 `played` 事件 | 不用外部 scrobble 服务；事件源是自有服务器日志，全部落本地 |
| MusicBrainz / ISRC | 标准录音标识符作为未来富化身份键（对应影视的 TMDb 角色）；Songloft 表已有 isrc/fingerprint 字段 | 首期不依赖：本地 FLAC 标签已是富元数据，外部富化是双向门、推迟 |
| 音乐推荐隐式反馈（completion/skip/replay，Spotify 等通行信号） | 信号分类学：完成度、跳过率、重播、时段模式 | 策展由阿凡达 agent 承担并留变更报告（可解释），不是云端黑盒；推荐写回**本地** Songloft 歌单而非云 feed |
| 事件溯源 / CQRS（本架构已有） | 信号 = 事件的读时投影，不新增写路径 | — |

---

## 2. 数据模型

### 2.1 注册表扩展（唯一改动点）

`kinds.py`：

```python
MUSIC = "music"   # 本地曲库曲目（Songloft 库存）；播客/在线音频仍是 post（D33 边界）

_define(ContentKind.MUSIC, LIBRARY, label="音乐",
    record_types=("played",),
    search_fields=("title", "author", "raw.album", "raw.genre"),
    timeline="media")
```

- LIBRARY 预设：永不清理、不进信息流（FEED_SCOPE 不受影响，intel-query 口径不变）。
- `state_vocab=()`：**无手动状态词表**。"听没听过"由播放事实回答；手动表态只用通用 `set:favorite / set:rating / set:tags`（用户 2026-12-19 定）。
- `RECORD_META_FIELDS["played"]` 扩展：`("duration", "position", "migrated", "outcome", "context", "device")`。语义：`duration`=实际收听秒数，`position`=结束位置秒，`outcome` ∈ completed / skipped / stopped / unknown，`context`={type,key}（播放上下文），`device` ∈ speaker / web / voice / unknown。**事件 meta 词表是单向门，现在定**。

`source_types.py`：

```python
SYNC_SONGLOFT = "sync.songloft"   # USER / SYNCER / MUSIC
#   captures_raw=True, credential_required=True, accepts_push=False（D45：提取在 worker 内部，外部推送双向门推迟）,
#   domain="music", auto_sync_minutes=30,
#   panel=SyncPanel("Songloft", "music", "从 Songloft 同步曲库与播放事实（只读，每 30 分钟）；行为日志由 worker 每日提取（ro 挂载）", "internal")
USER_MUSIC = "user.music"         # USER / NONE / MUSIC，手工归属容器（对齐 user.film）
```

`sync_panel_plugins` 的 domain 排序表加 `"music"`。

### 2.2 身份键（单向门）

```
external_id = songloft:<song_id>
二次匹配键 = raw_data.file_path（文件路径比自增 id 更稳；重扫描 id 变化时按路径升级改写，
            同 emby:<id> → tmdb:* 的先例）
```

ISRC/fingerprint 存 raw_data 备用，不依赖（实测基本为空）。MusicBrainz 富化与 `item_identifiers` 映射推迟（双向门）。

唯一性边界（已核实）：现靠通用 `uq_source_external`(source_id, external_id)，单源（sync.songloft）够用。影视的 `kind='film'` 全局 partial unique index 是为跨源同 TMDb id；音乐若将来 user.music 手工条目要与 songloft 条目跨源合并，才需要类似 partial index——届时一次迁移，现在不加（双向门）。

### 2.3 ContentItem 映射

```
title        = 曲目名
author       = 艺人（冗余展示）
published_at = 年份（仅知年份取 YYYY-01-01；无年份留空）
url          = 空（本地文件，无公网身份）
source_id    → sync.songloft / user.music
status       = READY（不走流水线）
raw_data     = 见 2.4
```

**粒度：曲目 = ContentItem**（2154 首本地曲目，2026-12-19 核实）。专辑/艺人是 raw_data 字段 + 分面，不建专辑实体——播放事实天然是曲目级（play_history.song_id），影视"不做单集级"先例在此不适用。**电台（type=radio，72 条）不入曲库**：流不是收藏，会污染分面。

### 2.4 raw_data 结构

```jsonc
{
  "album": "21", "artist": "Adele", "year": 2011, "genre": "",
  "duration": 223, "track": "2/11", "disc": null, "format": "flac",
  "file_path": "/app/music/Adele/21 (2011)/02 - Rumour Has It.flac",
  "isrc": "", "cover_hash": "<专辑封面版本哈希>",
  "songloft": {                        // 每次同步整体覆盖（聚合事实，不是事件）
    "song_id": 79,
    "in_library": true,
    "contexts": [                      // 分上下文明细；跨上下文不 sum（会重复计数）
      {"type": "playlist", "key": "369", "name": "居家背景音乐",
       "play_count": 1, "played_at": "2026-12-19T11:21:05Z"}
    ],
    "last_played_at": "...",           // 各上下文 max
    "last_synced_at": "..."
  },
  "source": "songloft"
}
```

### 2.5 收藏双向投影与写穿

- **Songloft → allin-one**：Songloft「收藏」歌单（playlist id=1，音箱侧"收藏"语音/按钮的落点）成员资格 → `set:favorite`（`origin=sync:songloft`）。当音箱/Songloft 侧相比上次同步基线确实发生了收藏翻转（加入或移出），同步器更新 `sync:songloft` 事件并自动 `retract` 本地旧反向高优先级 `set:favorite` 事件，使音箱侧操作能正常投影生效。
- **allin-one → Songloft**：在库同步曲目经 `/api/content/{id}/mark`（或 MCP `mark_items`）变更 `favorite` 时，同步写穿 Songloft「收藏」歌单（`POST /api/v1/playlists/1/songs` / `DELETE /api/v1/playlists/1/songs/{song_id}`）并即时对齐本地 `sync:songloft` 基线事件。手工记录与已不在库曲目仅写本地。**不新建 watch_records 类似物**。

### 2.6 封面（2026-12-19 修正：引用过时先例已纠正）

跟随影视**当前**实现（`ensure_poster_asset` → `assets(role='poster', state='landed')`）。注意 `design_film_library.md` §2.6 的 `DATA_DIR/posters/` 落盘模式是审计前旧先例，代码已收编进 assets，不再引用。

音乐封面每曲目一行 `assets(role='cover')`（级联删除与通用读取路径全复用），**字节绕过 5MB 内联阈值、一律走内容地址 blobs**（`assets.path=sha256`，`data=NULL`）：

- 实测 Songloft 封面平均 150KB、最大 1.2MB，全库仅 **87 张不同图片**（源端已按内容哈希去重）。`land_asset_bytes` 内联无跨行去重 → 每曲目内联拷贝 ≈ **320MB 重复 bytea 进 PG**（25 倍冗余），列表页读封面压 DB。
- blob 路由共享存储 ≈ 13MB；引用计数 GC（`assets.path` + `captures.sha256`）现成，删单曲不误收共享 blob。
- 先例：captures「不看阈值一律 blob」（blob_store 教义）。**这是路由策略选择，不是 schema 改造**，可逆（重新落地即回内联）。落地需给 `land_asset_bytes` 加 force-blob 参数或独立落地函数（代码扩展）。
- 拉取按 `cover_url` 的 `?v=` 版本哈希去重：同专辑同版本只拉一次；浏览零外部调用。
  **读取走内容寻址别名 `/api/assets/blob/<sha256>`（2026-12-26 生产切换后发现）**：每曲目一行 asset 意味着 per-asset_id URL 下 1305 行共享的仅 ~4 种字节图片（大头 738 曲共用一张 769KB 默认封面），浏览器按 URL 缓存不去重 → 首屏 ~25MB 加载缓慢。blob 别名使同字节全库共用一个 immutable URL，4 次下载封顶；`cover_src` 字段承载（旧 `cover_asset_id` 退役），鉴权豁免正则同步放开 `/api/assets/blob/` 段。

---

## 3. Songloft 同步（SongloftFetcher）

### 3.1 凭证

`PlatformCredential`：`platform="songloft"`，`credential_data`={username, password}（Fernet 加密），`extra_info={"base_url": "http://192.168.1.103:58091"}`。base_url 必须容器可达 LAN 地址（同 Emby 坑）。每次同步 `POST /api/v1/auth/login` 换短期 token。管理员密码以**运行中容器 env 为准**（磁盘 .env 已不一致，见 the-one 家庭网络运维手册 §6.4）。

### 3.2 拉取（已验证的 API 面，2026-12-19）

```
GET /api/v1/songs?limit=200&offset=…        全量分页（total=2226，过滤 type=local）
GET /api/v1/playlists?limit=500             歌单列表
GET /api/v1/play-history?context_type=<playlist|artist|album|…>&context_key=<key>
                                            → {items:[{song, played_at, play_count}], total}
GET /api/v1/songs/{id}/cover?v=<hash>       版本化封面
```

流程：登录 → 全量 songs → upsert（无变化不写库，忽略 last_synced_at，同 `upsert_films`）→ 封面落地 → 播放事实对账：遍历歌单 + 曲库 distinct 艺人/专辑上下文（~300 请求，秒级）拉 play-history，合并进 `raw_data.songloft.contexts` → 收藏歌单投影 → 缺席条目置 `in_library=false`（**不删除**，资料库永不清理、不镜像源删除）。进度走 SSE，运行记录写 `sync_task_progress`。

已知边界：已删除上下文的歷史无法经 API 枚举（play-history 必须指定 context）；接受，行为日志归档是更完整的长期证据。上下文遍历优化是双向门，推迟。

**play_count 语义（2026-12-19 核实）**：miot 跳过**不产生** play_history 记录（跳过时无 POST /played）；web 播放在开始时记、miot 在完成时记。故 API/DB 的 play_count ≈ miot 完成数 + web 起始数，**不含被跳过的播放**——跳过与实听时长只能来自行为管线（§4）。raw_data.songloft 消费时按此口径标注。

### 3.3 触发

自动同步 30 分钟（注册表 `auto_sync_minutes`，与 Emby 同节奏）+ 同步面板/页面手动按钮，走 `services/sync/runner.start_sync` 同一路径。

---

## 4. 行为日志管线（一期核心；D45：集成进 allin-one worker，不做宿主 stray cron）

**为什么必须新建**：跳过/暂停/完成度只在日志里，API 与 DB 都没有（miot 跳过不写 play_history）；日志会轮转/裁剪，过期不可再生。

**运行形态（D45）**：allin-one Procrastinate periodic 任务 `extract_songloft_behavior`（每日 04:10 CST，scheduled 队列，queueing_lock），服务层 `app/services/sync/songloft_behavior.py`。解析/因果排序/保守重建逻辑已在宿主原型 `the-one/project/家庭网络/scripts/music-lib/behavior-extract.py` 实测验证（2026-12-19），移植进 worker。

**双源，经两个只读挂载进 worker**（机器本地 compose，最小权限——只挂这两个子目录，不挂整个 /opt/songloft/data，避免暴露含 jwt_secret/tokens 的 songloft.db；路径 env 可配，缺挂载任务显式报错并进 system_health；部署脚本按 ensure_code_mounts 模式幂等注入）：

- **源 A：stats 插件事件文件** `/opt/songloft/data/jsplugins_data/stats/data/play_history`——「播放统计」插件持久化的逐次 **finish 事件**（songId / timestamp 毫秒 / duration / source），窗口 2026-11-06 起。每日全量快照进 captures（插件端裁剪策略未核实，快照兜底）+ 增量去重。
- **源 B：Songloft 每日日志文件** `/opt/songloft/data/logs/songloft-YYYY-MM-DD.log`——**格式与 docker logs 完全一致**（已核对含全部 access/插件事件），**保留仅 8 天**，每日提取余量充足。checkpoint 续接 + 跨日重叠去重。原子事件：PlayEvent(play/finish)、URLBuilder songId、Playing song、player 动作（next/toggle/seek/song/remove）、拉流结束（dur_ms，**含科学计数法**）、Song finished / stopped、`POST /songs/{id}/played`、语音 query；其余插件行全量归档为 plugin_log（Timer/devicePosition/MinaClient/ConversationMonitor 是未来细化原料）。轮询 access 是噪音，不归档。

**已核实的关键语义**：
- **miot 跳过不写 play_history**（跳过时无 POST /played）——DB/API 的 play_count = miot 完成播放 + web 起始播放，**跳过证据只在日志里**，本管线是跳过数据的唯一来源。
- web 播放器（songloft-player）在播放**开始**时 POST /played；miot 在**完成**时 POST。play_history.played_at 语义混合，消费时注意。
- `Tail probe advancing early: loop detected` = 插件检测到设备在曲尾循环（position reset），**判定自然完成**（紧随 Song finished），不是跳过。
- 音箱暂停保持拉流连接（dur_ms 可达数十分钟）；拉流时长 ≠ 实听时长；completed 会话以曲目全长为权威，非 completed 用 min(拉流时长, 墙钟+2s) 封顶。

**会话重建（保守）**：因果排序——access log 时间戳是请求**完成**时刻，动作按 request_start（毫秒精度）排序，否则跳过会错归到新歌。speaker_play 开会话 → finish=completed / next=skipped / stopped=stopped / 证据链不闭合=**unknown，不臆造**。web 预览播放是独立上下文，Phase 0 只归档原子事件不重建。会话键 (song_id, started_at) 幂等，可重跑。

**实测（2026-11-21→12-19 窗口）**：10882 原子事件、232 会话 = 170 completed / 17 skipped / 13 stopped / 32 unknown；17 次跳过与日志 17 次 next 调用一致；已知案例（明月杭州夜 52.3s 被跳过）精确还原；二次运行全幂等；格式守卫 0 未识别。

**输出（worker 服务层直写，不经 HTTP push）**：
- 原始每日日志文件（当日完结后）与 stats 快照 → `captures`（blob_store，sha256 去重，D18/D19 原件原则）
- 原子事件 → 按日 jsonl 落 captures（重建原料；当日文件在 data/ 工作目录累积，日完结后固化）
- 会话 → `item_events` played（origin=sync:songloft，external_id=会话键哈希，meta 见 §2.1），`append_event` 内建幂等（无变化返回原事件、有变化自动 amend，D34）；unknown 会话也写（播放本身有证据，只是 outcome 存疑，不臆造分类）
- checkpoint → data/ 状态文件（worker rw 卷）；运行记录 → sync_task_progress（trigger=auto）
- 格式守卫：打算解析的行解析失败计数告警（Songloft 升级改格式时显式暴露，不静默错分类），失败进 system_health

### 4.2 历史回填与过渡（D45）

- 文件日志仅 8 天，**11-21 → 12-11 的历史只存在于 docker logs（28 天窗口）与宿主原型归档**。宿主脚本已提取在手：`behavior-archive/`（gitignored）= 10882 原子事件 + 232 会话 + stats 每日快照（11-06 起）。
- 回填：`scripts/migration/import_songloft_behavior_archive.py`，读宿主归档 → captures 原件（sha 去重）+ played 事件（**insert-only**：已有会话键一律跳过绝不 amend——集成版可能已用更晚证据把 unknown 解析成 completed，重跑回填不得用陈旧 outcome 覆盖）。回填先于集成版首跑，checkpoint 推进到归档末端使集成版续接不重复。**已在测试实例验证，切换后在生产跑**。
- **幂等重放的 meta 键集稳定性规则**（2026-12-20 实测教训）：amend 是合并语义，重放写入方的 meta 键集必须完整稳定（含 `migrated` 来源标记，服务写 False、回填写 True）——缺键会让对方写入的标记永远残留、每次重放都判"有变化"而无限 amend。引擎不改，写入方对齐键集。
- 过渡期**不挂任何 cron**（D46 撤回临时 cron）：stats 全量快照已在手 + 裁剪是滑动窗口保最新 + 日志保留期长于开发周期，无丢失风险。宿主原型仅按需手动跑（幂等），作回填源与调试工具；定时能力只由 allin-one periodic 承担。
- **push music 分支裁掉**（D45）：提取在 worker 内部，不需要外部推送通路；`sync.songloft` accepts_push 暂不开（双向门，外部客户端出现再开）。`append_event` 不校验 meta 键（RECORD_META_FIELDS 是声明性登记），outcome/context/device 取值校验在服务层入口做。

### 4.3 任务管理接入（D47：复用现有基建 + periodic 注册表补强）

**执行**：`@proc_app.periodic(cron="10 20 * * *")`（04:10 CST）+ `@proc_app.task(queue="scheduled", queueing_lock="extract_songloft_behavior")`。不走 start_sync 互斥（与曲库同步写集不相交；共用一源互斥会让每日提取吃 409）。

**记录**：sync_task_progress（挂 sync.songloft 源，_trigger=auto，result_data 带 events_new / sessions_new / outcome 分布 / unparsed 计数）→ 数据源页运行记录、recent_failures 自动可见。

**状态**：checkpoint 进 SystemSetting kv（last_log_ts / last_stats_ts / stats_hash）；原子事件工作文件在 data/songloft-behavior/（日完结后固化进 captures）。失败语义：挂载缺失 / 格式漂移超阈值 / 读取异常 → 任务 failed，**禁止静默 skip**；重试随每日周期自然发生（auto_sync 同款语义）。

**可复用补强（基建）**：
- `app/tasks/periodic_registry.py` 叶子模块（不 import proc_app，system_health 可安全导入）：声明 {task_name, cron, expected_interval, health_class: heartbeat|standard, source_type?}
- 任务成功写 SystemSetting `periodic_last_success:<task>`（durable，不受作业 7 天清理影响）
- system_health 新鲜度判定：standard 类超 3×interval 未成功或从未成功 → problem；heartbeat 类沿用现有失败判定
- 音乐提取是第一个消费者；Phase 2 策展任务复用。现有 7 个任务 retrofit 推迟（双向门）

**前端零新增**（D47）：仪表盘健康 + 数据源页运行记录 + MCP 已覆盖可见性；任务配置留代码注册表（单一事实源），不做 UI 编辑。只读注册表视图的触发条件见 D47。

---

## 5. 信号计算（allin-one 确定性服务）

读时计算（事件与 raw_data 的投影），**首期不物化、不建新表**（当前量级：67 次播放聚合 + 每日几十条事件；物化是双向门，规模拉动再做）：

- 曲目级：播放次数（聚合）、近期逐次事件、完成度、跳过次数/率、重播、last_played、时段直方图、上下文分布
- 库级：艺人/专辑/风格聚合、收藏集
- 暴露：`GET /api/music/signals` + MCP `get_music_signals`

**冷启动现实（诚实口径）**：当前 28 天窗口仅 17 次手动跳过，绝大多数曲目播放 ≤1 次——跳过率初期无区分度。前几轮推荐主要靠播放事实 + 收藏 + 艺人/风格相邻 + 时段模式；跳过率随归档积累数周后才成为有效信号。

---

## 6. 推荐闭环（写入边界：单向门，用户 2026-12-19 定）

| 通道 | 触发 | 写入 |
|---|---|---|
| **专属推荐歌单**（独立通道，命名实施时定，提案「推荐·发现」） | 定时自动（频率提案每周，双向门） | 整体刷新，additive 先例 `hs-make-playlist.py`（创建一次， thereafter 增删 + reorder） |
| **存量策展歌单**（居家背景音乐五乐章、7 场景歌单、周杰伦·古风、收藏） | **仅用户主动触发** | agent 读信号 + 歌单结构 → 提议 diff → 用户确认 → 写入；算法永不自动改 |
| 电台歌单（type=radio） | 不参与 | — |

机制（用户选定）：**allin-one 算信号 + the-one 定时 agent 策展自动写**。

- 策展 agent 跑在 **hs 本机**（Songloft 仅 LAN 可达，无公网入口，云端 remote agent 不可行）；定时任务驱动 Claude 会话，形态实施时定（对齐 the-one 自动化脚本规范）。
- 流程：读 MCP 信号 → 策展选歌（保留编排判断：风格连贯、时段适配）→ REST 写推荐歌单 → **变更报告**（换入/换出 + 信号证据）投递 allin-one（提案走 system.notification → brief 通道，双向门）。
- 推荐口径继承影视库规则：现拉最新库与事件，不存轮次历史、不存口味画像于 agent 记忆。

---

## 7. API / 前端 / MCP

```
GET  /api/music                列表；分面 artist/album/genre/decade/tag/min_rating/scope；排序 last_played/play_count/rating/added/title/artist；q
GET  /api/music/{id}           详情（ContentItem + songloft 事实/外链 + 近期 played 事件 + 收藏/评分/标签/备注）
GET  /api/music/facets         分面计数（artists/albums/genres/decades/tags + 在库/已移除/手工/已评分计数）
GET  /api/music/signals        信号表（§5，含曲目元数据与 songloft_id）
GET  /api/music/stats          计数 + songloft_base_url（页面头部）
标记走通用 /api/content/{id}/mark（set:favorite 双向写穿 Songloft「收藏」歌单；rating/tags/note 本地事件投影）；封面走通用 /api/assets/{asset_id}
```

前端 `/music` → MusicView + 详情抽屉，复用 FilmsView 模式（网格/分面/批量移除模式/无限滚动/URL query 同步）。抽屉包含：头部（收藏/五星评分/去 Songloft 外链）、元数据（同步三字段写穿编辑 / 手工五字段本地编辑）、播放事实（聚合上下文明细 + 近期逐次事件）、我的标签、我的备注（支持全文检索）与两步确认移除/删除。歌单页签展示 `songloft_url` 外链，歌单内曲目关联本地 `content_id` 与封面，点击直开详情抽屉。

MCP：**复用 v2 通用工具并补齐音乐专属分支**——`list_items(kind="music")` 支持 `artist/album/genre/tag/year_from/year_to/in_library/favorites_only/keyword`（上限 500，返回 `songloft_id`、曲目元数据、播放次数与评分/标签/备注）；`get_item` 返回音乐 `raw_data`；`mark_items` 支持音乐收藏写穿 Songloft；新增 `get_music_signals(window_days, content_id, in_library_only)` 读时信号工具（含 `songloft_id/genre/year/duration/in_library/tags/note`）。`get_system_health` 输出含 periodic_tasks 新鲜度判定（D47）。

### 7.1 基本曲库管理（D48：写穿源层 + 记录层，数据双向对齐）

用户定范围：基本管理即可，完整功能用 Songloft 自带页面，数据保持同步对齐。

**写穿源层**（`services/songloft_manage.py`，凭证复用 sync.songloft 源绑定）：
```
PUT    /api/music/{id}/meta        元数据编辑（仅 title/artist/album，D48a 实测范围）→ Songloft PUT /songs/{id} 三字段全集 + 本地即时更新
POST   /api/music/{id}/remove      从曲库移除 → batch-delete {ids:[songloft_id], delete_files:false} → 本地 in_library=false（历史事件保留）
POST   /api/music/batch-remove     批量移除（同上）
GET    /api/music/playlists        歌单列表（只读视图：normal 歌单 + 曲数；radio 只读展示）
GET    /api/music/playlists/{pid}/songs  歌单成员（只读）
```
**记录层**：
```
POST   /api/music/manual           手工添加骨架（title 必填 + artist/album/year 可选）→ user.music 源，external_id=manual:<uuid5>
DELETE /api/music/manual/{id}      删除手工记录（仅限 raw_data.source=manual，级联事件；同步记录拒绝）
```
**红线**：永不 delete_files:true、永不调 organize（物理文件操作留宿主机/Songloft UI）。
**Songloft PUT 语义（D48a 实测）**：只持久化 title/artist/album，其余字段静默忽略；全集替换——payload 缺哪个可写字段清哪个，title 必填。写穿永远三字段全集发送（当前值+变更）。年份/风格/音轨深度编辑用 Songloft 自带页面。
**对齐**：Songloft UI 改动经 30 分钟同步回灌；allin-one 写穿后即时更新本地不等回灌；手工记录 manual:* 命名空间不与同步冲突。
**歌单写入服务**（创建/加歌/排序/删除）Phase 2 推荐写回时建，本期只读。
前端：抽屉编辑表单 + 移除按钮（二次确认）、手工添加弹窗、歌单页签（只读列表+成员）。

---

## 8. 实施顺序（D44：分支隔离验证，实测通过才切换正式版本）

用户 2026-12-19 指令：改动太大，新分支独立开发 + 部署验证，实测通过后切换。沿用 D37 并行实例模式。

| 阶段 | 内容 | 隔离与部署 |
|---|---|---|
| **Phase 0（原型已实现并实测 2026-12-19）** | 宿主原型归档已在手（回填源）；提取逻辑移植 worker 服务 + periodic 任务（D45/D46：**只用 allin-one 定时，无 cron**） | 原型仅按需手动跑；worker 版在分支开发 |
| **Phase 1 开发** | 注册表 + SongloftFetcher + 凭证 + 行为提取服务/periodic + ro 挂载注入 + /music 页面 + MCP | **feat/music-library 分支**，不进 main |
| **Phase 1 验证（2026-12-20 完成，ALL PASS）** | hs 独立测试实例（project allin-one-music-test / 端口 8002 / 独立 PG，生产快照 11120 条导入，挂载由 deploy 脚本注入），19 项验收全绿：UI 运行时、源初始化/凭证/同步 2154 曲、FEED_SCOPE 基线 6627 不变、回填幂等（200 会话）、**periodic 任务真实路径**（defer→worker→进度行→成功 kv）、新鲜度判定无问题、缺挂载显式失败、retention 未来 cutoff 不碰 music、生产容器未重启+生产库 music=0。验收脚本 `scripts/verify/music/acceptance_test_instance.py` | **生产实例全程零写入（已核对）** |
| **切换门（2026-12-26 已完成）** | 验收通过（12-26 复跑：API 21 项 + 浏览器 e2e 19 项全绿）→ 合并 main（`99db1b2`）→ deploy 全流程（含挂载注入，四容器重建健康）→ 生产回填（339 会话 + 14305 原子事件 + 39 快照，checkpoint 推进至 12-24）→ 提取任务生产首跑续接 +32 会话（371 played）→ 测试实例下线（12-26 完成：容器/卷/网络/目录/镜像全清） | 生产 FEED_SCOPE 7415 不变、periodic 健康零问题、MCP signals 可用 |
| **Phase 2** | 信号服务 + 策展 agent + 推荐歌单写回 + 变更报告 + 存量触发流程 | 同分支流程；测试期写回只写一次性测试歌单（验证后清理），不碰真实推荐通道与策展歌单 |

**验收清单（实测通过判据）**：
- 曲库同步：2154 本地曲目全量、电台排除、分面正确、封面 blob 共享落地（~87 份）、无变化不写库、缺席置 in_library=false 不删除
- 行为提取（worker）：periodic 任务经 ro 挂载读取运行、played 事件幂等（重跑不重复、变化走 amend）、meta 取值校验、captures 原件落地；缺挂载显式报错且 system_health 可见；宿主归档回填正确（事件数/会话数与原型一致）
- 标记：set:favorite/rating/tags 投影正确；收藏歌单 sync 投影；manual 永不被覆盖
- 口径隔离：FEED_SCOPE 不含 music（信息流/未读/仪表盘与切换前一致）、retention 不碰 music、intel-query 口径不受影响
- /music 页面与 MCP 四工具可用；穿越视图 played 事件渲染正常
- 验证期间生产库与生产容器零写入（核对生产容器重启时间与库 updated_at 分布）

文档同步（business_glossary / system_design / product_spec / the-one 家庭网络文档）随实施 commit。

---

## 9. 风险与待核实

- **日志分类精度**：`Tail probe advancing early` 已核实为曲尾循环检测→自然完成（§4.1），不再是未知项。32 个 unknown 会话为证据链不闭合的保守存疑（窗口边缘/多设备歧义），原料已归档可重跑细化。3 次 next/toggle 来源显示为路由器 IP，device 按 remote 原样记录，不并入确定手动行为。web 预览播放的会话重建推迟（Phase 0 只归档原子事件）。
- **stats 插件裁剪策略未核实**：事件文件是否截断旧事件未知（当前 238 条/43 天）；每日全量快照兜底，裁剪不丢历史。插件升级改文件结构时格式守卫告警。
- **冷启动信号稀疏**（§5）：推荐质量前期有限，随归档积累改善；不为此造数据。
- **Songloft 升级改日志格式**：提取脚本格式守卫 + 失败告警；版本升级记录见 the-one 家庭网络 07-变更记录。
- **play-history 上下文枚举成本**：~300 请求/30 分钟，Go 服务无压力；已删除上下文历史缺失为已知边界。
- **封面去重键**：按专辑归并需处理同专辑多版本封面（cover_hash 变化）与合辑；实施时以 cover_url v= 哈希为准。
