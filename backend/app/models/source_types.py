"""数据源类型注册表 —— 关于「源类型」（从哪来）的全部知识只在这里定义一次

设计依据:
  - docs/design_data_model.md §5 (v1.3.2)
  - the-one `_spec/决策记录.md` D17（system.notification -> brief）、D22、D33（article/audio/video 合并为 post）

本模块是叶子模块：不依赖 SQLAlchemy ORM，任何地方都可以安全导入。
"""

from dataclasses import dataclass
from enum import Enum

from app.models.kinds import ContentKind, get_kind_spec


class SourceType(str, Enum):
    """数据源类型 —— 纯粹描述信息来源渠道，两段式命名 {Category}.{Specific}"""

    # RSS 类
    RSS_HUB = "rss.hub"
    RSS_STANDARD = "rss.standard"
    # 时序接口
    API_AKSHARE = "api.akshare"
    # 网页抓取
    WEB_SCRAPER = "web.scraper"
    # 文件
    FILE_UPLOAD = "file.upload"
    # 账号授权
    ACCOUNT_GENERIC = "account.generic"
    # 播客
    PODCAST_APPLE = "podcast.apple"
    # 同步
    SYNC_APPLE_BOOKS = "sync.apple_books"
    SYNC_WECHAT_READ = "sync.wechat_read"
    SYNC_BILIBILI = "sync.bilibili"
    SYNC_KINDLE = "sync.kindle"
    SYNC_SAFARI_BOOKMARKS = "sync.safari_bookmarks"
    SYNC_CHROME_BOOKMARKS = "sync.chrome_bookmarks"
    SYNC_DOUBAN_BOOKS = "sync.douban_books"
    SYNC_DOUBAN_MOVIES = "sync.douban_movies"
    SYNC_ZHIHU = "sync.zhihu"
    SYNC_GITHUB_STARS = "sync.github_stars"
    SYNC_TWITTER = "sync.twitter"
    SYNC_EMBY = "sync.emby"
    SYNC_SONGLOFT = "sync.songloft"
    # 本人记录与系统投递归属容器
    USER_NOTE = "user.note"
    USER_FILM = "user.film"
    USER_DOC = "user.doc"
    USER_FILE = "user.file"
    USER_MUSIC = "user.music"
    SYSTEM_NOTIFICATION = "system.notification"


class SourceCategory(str, Enum):
    """数据源大类"""

    NETWORK = "network"  # 网络公共采集源
    USER = "user"        # 关于我的数据或本人录入容器


class Runner(str, Enum):
    """数据怎么进来 —— 决定这个数据源能被谁驱动"""

    COLLECTOR = "collector"  # 采集器：增量追加，可被调度器/「采集」按钮驱动
    SYNCER = "syncer"        # 内置同步器：由同步面板或自动同步触发
    PUSH = "push"            # 外部推送：本机脚本 / Fountain 客户端通过 API 写入
    NONE = "none"            # 无执行器：纯归属容器或尚未实现


@dataclass(frozen=True)
class SyncPanel:
    """同步管理面板上的展示信息（有这个才会出现在 /api/sync/status）"""

    name: str
    domain: str        # ebook / video / film / bookmark
    description: str
    sync_mode: str     # internal（Worker 内置同步器）/ script（本机脚本或 Fountain）


@dataclass(frozen=True)
class SourceTypeSpec:
    type: SourceType
    label: str
    category: SourceCategory
    runner: Runner
    kind: ContentKind                 # 该类型数据源产出内容的默认领域
    captures_raw: bool = False        # 是否保存关于我的数据的采集原件（D18、D19）
    schedulable: bool = False         # 能否进定时调度（仅对 COLLECTOR 有意义）
    credential_required: bool = False
    accepts_push: bool = False        # 是否接受外部推送 API 写入
    domain: str | None = None         # 推送/初始化端点所属领域
    panel: SyncPanel | None = None
    auto_sync_minutes: int | None = None
    implemented: bool = True


_N, _U = SourceCategory.NETWORK, SourceCategory.USER
_K = ContentKind

SOURCE_TYPES: dict[str, SourceTypeSpec] = {
    s.type.value: s
    for s in [
        # ---- 采集型（公共内容，不存 captures 原件）----
        SourceTypeSpec(SourceType.RSS_HUB, "RSSHub", _N, Runner.COLLECTOR, _K.POST, schedulable=True),
        SourceTypeSpec(SourceType.RSS_STANDARD, "RSS/Atom", _N, Runner.COLLECTOR, _K.POST, schedulable=True),
        SourceTypeSpec(SourceType.PODCAST_APPLE, "Apple Podcasts", _N, Runner.COLLECTOR, _K.POST, schedulable=True),
        SourceTypeSpec(SourceType.WEB_SCRAPER, "网页抓取", _N, Runner.COLLECTOR, _K.POST, schedulable=True),
        SourceTypeSpec(SourceType.API_AKSHARE, "AkShare", _N, Runner.COLLECTOR, _K.POST, schedulable=True),
        SourceTypeSpec(SourceType.ACCOUNT_GENERIC, "通用账号", _N, Runner.COLLECTOR, _K.POST, schedulable=True),
        SourceTypeSpec(SourceType.FILE_UPLOAD, "文件上传", _U, Runner.COLLECTOR, _K.FILE),

        # ---- 内置同步型（关于我的数据，存 captures 原件）----
        SourceTypeSpec(
            SourceType.SYNC_WECHAT_READ, "微信读书", _U, Runner.SYNCER, _K.BOOK,
            captures_raw=True, credential_required=True, accepts_push=True, domain="ebook",
            panel=SyncPanel("微信读书", "ebook", "从微信读书同步书籍、阅读进度与标注", "internal"),
        ),
        SourceTypeSpec(
            SourceType.SYNC_BILIBILI, "Bilibili", _U, Runner.SYNCER, _K.POST,
            captures_raw=True, credential_required=True, accepts_push=True, domain="video",
            panel=SyncPanel("Bilibili", "video", "从 B 站同步动态 / 历史 / 收藏视频", "internal"),
        ),
        SourceTypeSpec(
            SourceType.SYNC_EMBY, "Emby", _U, Runner.SYNCER, _K.FILM,
            captures_raw=True, credential_required=True, domain="film", auto_sync_minutes=30,
            panel=SyncPanel("Emby", "film", "从 Emby 媒体库同步电影/剧集与播放事件（只读，每 30 分钟自动同步）", "internal"),
        ),
        # D43/D45: Songloft 曲库同步（只读 REST）；行为日志由 worker periodic 经 ro 挂载提取，
        # 不走外部推送（accepts_push 双向门推迟）
        SourceTypeSpec(
            SourceType.SYNC_SONGLOFT, "Songloft", _U, Runner.SYNCER, _K.MUSIC,
            captures_raw=True, credential_required=True, domain="music", auto_sync_minutes=30,
            panel=SyncPanel("Songloft", "music", "从 Songloft 同步曲库与播放事实（只读，每 30 分钟）；行为日志由 worker 每日提取", "internal"),
        ),

        # ---- 外部推送型（关于我的数据，存 captures 原件）----
        SourceTypeSpec(
            SourceType.SYNC_APPLE_BOOKS, "Apple Books", _U, Runner.PUSH, _K.BOOK,
            captures_raw=True, accepts_push=True, domain="ebook",
            panel=SyncPanel("Apple Books", "ebook", "从 macOS Apple Books 同步书籍与标注", "script"),
        ),
        SourceTypeSpec(
            SourceType.SYNC_KINDLE, "Kindle", _U, Runner.PUSH, _K.BOOK,
            captures_raw=True, accepts_push=True, domain="ebook",
        ),
        SourceTypeSpec(
            SourceType.SYNC_SAFARI_BOOKMARKS, "Safari 书签", _U, Runner.PUSH, _K.BOOKMARK,
            captures_raw=True, accepts_push=True, domain="bookmark",
        ),
        SourceTypeSpec(
            SourceType.SYNC_CHROME_BOOKMARKS, "Chrome 书签", _U, Runner.PUSH, _K.BOOKMARK,
            captures_raw=True, accepts_push=True, domain="bookmark",
        ),

        # ---- 纯归属容器 ----
        SourceTypeSpec(SourceType.USER_NOTE, "备忘", _U, Runner.NONE, _K.NOTE),
        SourceTypeSpec(SourceType.USER_FILM, "手工影片", _U, Runner.NONE, _K.FILM, domain="film"),
        SourceTypeSpec(SourceType.USER_DOC, "文档库", _U, Runner.NONE, _K.DOC),
        SourceTypeSpec(SourceType.USER_FILE, "个人文件", _U, Runner.NONE, _K.FILE),
        SourceTypeSpec(SourceType.USER_MUSIC, "手工音乐", _U, Runner.NONE, _K.MUSIC, domain="music"),
        # D17: system.notification 默认 kind 为 brief（STREAM − 流水线，按保留期清理）
        SourceTypeSpec(SourceType.SYSTEM_NOTIFICATION, "系统简报", _N, Runner.NONE, _K.BRIEF),

        # ---- 预留未实现 ----
        SourceTypeSpec(SourceType.SYNC_DOUBAN_BOOKS, "豆瓣书单", _U, Runner.NONE, _K.BOOK, domain="ebook", implemented=False),
        SourceTypeSpec(SourceType.SYNC_DOUBAN_MOVIES, "豆瓣影单", _U, Runner.NONE, _K.FILM, domain="film", implemented=False),
        SourceTypeSpec(SourceType.SYNC_ZHIHU, "知乎收藏", _U, Runner.NONE, _K.POST, implemented=False),
        SourceTypeSpec(SourceType.SYNC_GITHUB_STARS, "GitHub Star", _U, Runner.NONE, _K.BOOKMARK, implemented=False),
        SourceTypeSpec(SourceType.SYNC_TWITTER, "Twitter/X", _U, Runner.NONE, _K.POST, implemented=False),
    ]
}

assert set(SOURCE_TYPES) == {t.value for t in SourceType}, "SOURCE_TYPES 必须覆盖 SourceType 的每一个值"


# ============ 查询函数 ============

def get_spec(source_type: str | None) -> SourceTypeSpec | None:
    return SOURCE_TYPES.get(source_type or "")


def get_source_category(source_type: str) -> SourceCategory:
    spec = get_spec(source_type)
    return spec.category if spec else SourceCategory.NETWORK


def default_kind_for_source_type(source_type: str | None) -> ContentKind:
    spec = get_spec(source_type)
    return spec.kind if spec else ContentKind.POST


def is_forever_source(source_type: str | None) -> bool:
    """该源默认产出的内容是否为永久保留（源下有内容时拒绝非级联删除）"""
    spec = get_spec(source_type)
    if not spec:
        return False
    kspec = get_kind_spec(spec.kind.value)
    return bool(kspec and kspec.retention == "forever")


def is_collectable(source_type: str | None) -> bool:
    spec = get_spec(source_type)
    return bool(spec and spec.runner == Runner.COLLECTOR)


def is_schedulable(source_type: str | None) -> bool:
    spec = get_spec(source_type)
    return bool(spec and spec.runner == Runner.COLLECTOR and spec.schedulable)


def types_with_runner(runner: Runner) -> set[str]:
    return {t for t, s in SOURCE_TYPES.items() if s.runner == runner}


def push_types_for_domain(domain: str | None = None) -> set[str]:
    return {
        t for t, s in SOURCE_TYPES.items()
        if (domain is None or s.domain == domain) and s.accepts_push and s.implemented
    }


def auto_sync_specs() -> list[SourceTypeSpec]:
    return [s for s in SOURCE_TYPES.values() if s.runner == Runner.SYNCER and s.auto_sync_minutes]


def sync_panel_plugins() -> list[dict]:
    order = {"ebook": 0, "video": 1, "film": 2, "bookmark": 3, "music": 4}
    specs = [s for s in SOURCE_TYPES.values() if s.panel]
    specs.sort(key=lambda s: (order.get(s.panel.domain, 9), 0 if s.panel.sync_mode == "script" else 1))
    return [
        {
            "source_type": s.type.value,
            "name": s.panel.name,
            "category": s.panel.domain,
            "description": s.panel.description,
            "credential_required": s.credential_required,
            "sync_mode": s.panel.sync_mode,
        }
        for s in specs
    ]
