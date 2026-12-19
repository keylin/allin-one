# 技术方案: 音乐资料库 (Music Library)

> 版本: v1.0 | 日期: 2026-12-19 | 状态: 设计定案，待实施（决策见 the-one `_spec/决策记录.md` D43）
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
#   captures_raw=True, credential_required=True, accepts_push=True,
#   domain="music", auto_sync_minutes=30,
#   panel=SyncPanel("Songloft", "music", "从 Songloft 同步曲库与播放事实（只读，每 30 分钟）；行为日志由宿主机脚本推送", "internal")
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

### 2.5 收藏投影

Songloft「收藏」歌单（playlist id=1，音箱侧"收藏"语音/按钮的落点）成员资格 → `set:favorite`，`origin=sync:songloft`；移出歌单 → 对既有 sync 事件追加 `retract`。投影优先级现有规则保证 manual 永不被覆盖。**不新建 watch_records 类似物**。

### 2.6 封面（2026-12-19 修正：引用过时先例已纠正）

跟随影视**当前**实现（`ensure_poster_asset` → `assets(role='poster', state='landed')`）。注意 `design_film_library.md` §2.6 的 `DATA_DIR/posters/` 落盘模式是审计前旧先例，代码已收编进 assets，不再引用。

音乐封面每曲目一行 `assets(role='cover')`（级联删除与通用读取路径全复用），**字节绕过 5MB 内联阈值、一律走内容地址 blobs**（`assets.path=sha256`，`data=NULL`）：

- 实测 Songloft 封面平均 150KB、最大 1.2MB，全库仅 **87 张不同图片**（源端已按内容哈希去重）。`land_asset_bytes` 内联无跨行去重 → 每曲目内联拷贝 ≈ **320MB 重复 bytea 进 PG**（25 倍冗余），列表页读封面压 DB。
- blob 路由共享存储 ≈ 13MB；引用计数 GC（`assets.path` + `captures.sha256`）现成，删单曲不误收共享 blob。
- 先例：captures「不看阈值一律 blob」（blob_store 教义）。**这是路由策略选择，不是 schema 改造**，可逆（重新落地即回内联）。落地需给 `land_asset_bytes` 加 force-blob 参数或独立落地函数（代码扩展）。
- 拉取按 `cover_url` 的 `?v=` 版本哈希去重：同专辑同版本只拉一次；读取走通用 `/api/assets/{asset_id}`（ETag/Range 现成），浏览零外部调用。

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

### 3.3 触发

自动同步 30 分钟（注册表 `auto_sync_minutes`，与 Emby 同节奏）+ 同步面板/页面手动按钮，走 `services/sync/runner.start_sync` 同一路径。

---

## 4. 行为日志管线（一期核心，不是二期存档）

**为什么必须新建**：跳过/暂停/完成度只在容器日志里，API 与 DB 都没有；日志 10MB×3 轮转，当前窗口 2026-11-21 起 ~28 天，过期不可再生。**提取脚本最先上线**（Phase 0），每晚一天少一天历史。

### 4.1 提取（the-one 侧，hs 本机脚本）

- 位置：`the-one/project/家庭网络/scripts/music-lib/`（music-lib 先例目录），每日定时（cron/systemd timer，hs 本机）。
- 输入：`docker logs songloft --since <checkpoint>`。已验证的事件痕迹：
  - `POST /api/v1/jsplugin/miot/api/player/{next,toggle,seek,song/remove}`（access log，带 remote IP = 操作设备）
  - `[PlaylistManager] Playing song index=… title=… duration=…`（播放开始）
  - `[PlaylistManager] Song finished / Timer fired / Playback stopped / External stop confirmed`
  - `GET /api/v1/songs/{id}/play … dur_ms=…`（音箱拉流实际时长，remote=音箱 IP）
  - `[VoiceMemoryV2] / [VoiceEngine]`（语音 query 原文）
- 拼接：播放开始 → 拉流 dur_ms → 后续动作，分类 outcome：
  - `completed`：Song finished 或 dur_ms ≥ ~95% duration
  - `skipped`：manual next 且 dur_ms 明显小于 duration（记录实听秒数）
  - `stopped`：Playback stopped / External stop
  - **拼接不确定 → `outcome=unknown`，不臆造分类**（禁止臆造原则；"Tail probe advancing early" 等语义未核实的痕迹先归 unknown，核实后再细化）
- 输出双写：① 本地 jsonl 归档（提取 checkpoint + 幂等依据，the-one 侧）；② 推送 allin-one（Phase 1 接通后）。
- 幂等：事件 external_id = 日志痕迹稳定哈希（时间戳+歌曲+动作）；checkpoint 记最后处理时间，容器重启/日志轮转按时间戳续接。
- 格式守卫：Songloft 升级可能改日志格式——解析失败要显式报错告警，不静默错分类。

### 4.2 推送入库（allin-one 侧）

走现有 `/api/sync/push` 通路（`sync.songloft` accepts_push=True，Apple Books 脚本先例）：原始日志切片落 `captures`（D18/D19 原件原则），派生逐次 `played` 事件（origin=sync:songloft，meta 见 §2.1），按 `(content_id, origin, external_id)` 幂等（D34，`append_event` 内建：无变化返回原事件、有变化自动 amend）。

**已核实的代码扩展点**（2026-12-19）：
- push 分发当前硬编码 ebook / video / bookmark 三个 domain（else 400），需加 **music 分支 + upsert 函数**：按 `songloft:<id>` 匹配既有曲目 → `append_event`；payload 走 `PushSyncRequest` 通用 items 字段。
- `append_event` 只强校验事件类型与 origin，**不校验 meta 键**（RECORD_META_FIELDS 是声明性登记）——outcome/context/device 的取值校验在 push 入口做。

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
GET  /api/music                列表；分面 artist/album/genre/decade；排序 last_played/play_count/added；q
GET  /api/music/{id}           详情（ContentItem + songloft 事实 + 近期 played 事件）
GET  /api/music/{id}/cover     封面（本地文件，Cache-Control immutable）
GET  /api/music/signals        信号表（§5）
GET  /api/music/stats          计数（页面头部）
标记走通用 /api/content/{id}/mark（set:favorite/rating/tags）
```

前端 `/music` → MusicView + 详情抽屉，复用 FilmsView 模式（网格/分面/无限滚动/URL query 同步）。抽屉三段：元数据（只读）/ Songloft 事实（只读）/ 我的标记（可编辑）。

MCP：`list_music` / `search_music`（搜本地库，非外部）/ `mark_music` / `get_music_signals`。

---

## 8. 实施顺序

| 阶段 | 内容 | 部署 |
|---|---|---|
| **Phase 0（立即）** | 行为提取脚本 + 每日定时，本地 jsonl 归档（不依赖 allin-one 改动） | hs cron，无发版 |
| **Phase 1** | 注册表 + SongloftFetcher + 凭证 + push 接收（played meta 扩展）+ 提取脚本接通 push + /music 页面 + MCP | 全流程 deploy（含前端），用户执行 |
| **Phase 2** | 信号服务 + 策展 agent + 推荐歌单写回 + 变更报告 + 存量触发流程 | 全流程 deploy + hs 定时任务 |

文档同步（business_glossary / system_design / product_spec / the-one 家庭网络文档）随实施 commit。

---

## 9. 风险与待核实

- **日志分类精度**：`Tail probe advancing early`（窗口内 55 次）语义未核实——可能是静音检测提前推进；核实前相关播放归 unknown。3 次 next/toggle 来源显示为路由器 IP，device 标 unknown，不并入确定手动行为。
- **冷启动信号稀疏**（§5）：推荐质量前期有限，随归档积累改善；不为此造数据。
- **Songloft 升级改日志格式**：提取脚本格式守卫 + 失败告警；版本升级记录见 the-one 家庭网络 07-变更记录。
- **play-history 上下文枚举成本**：~300 请求/30 分钟，Go 服务无压力；已删除上下文历史缺失为已知边界。
- **封面去重键**：按专辑归并需处理同专辑多版本封面（cover_hash 变化）与合辑；实施时以 cover_url v= 哈希为准。
