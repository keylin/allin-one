"""内容领域注册表 —— 关于「是什么」(kind) 的全部知识只在这里定义一次

设计依据:
  - docs/design_data_model.md §5 (v1.3.2)
  - the-one `_spec/决策记录.md` D13–D17, D20, D25, D26, D33, D34

规矩:
  - 内容的领域身份只看 `content_items.kind`，不得从 `source_type`、`mime`、`raw_data` 反推。
  - 策略字段采用「预设 (STREAM / LIBRARY) + 差异」定义，消费方代码只读展开后的字段（retention / in_feed），不判断预设名。
  - 首批只登记有数据或闭环必需的 kind；远期领域在接入数据时再登记（D20）。
  - 本模块是叶子模块：不依赖 SQLAlchemy ORM，任何地方都可以安全导入。
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum


class ContentKind(str, Enum):
    """内容的领域身份 —— 表示「它在我生活中是什么」，不表示文件载体（D33）"""

    POST = "post"          # 创作者的一次发布：文章、播客单集、在线视频（媒体在 assets）
    BRIEF = "brief"        # the-one 认知产物的投递副本（简报、市场扫描）
    FILM = "film"          # 影视（有 TMDb / Emby 身份的电影、剧集）
    BOOK = "book"          # 图书（微信读书、Apple Books、Kindle）
    DOC = "doc"            # 文档库（手动收藏 post 晋升、或外部导入的永久文章）
    NOTE = "note"          # 备忘（原始记录，inbox -> processed）
    BOOKMARK = "bookmark"  # 浏览器书签
    FILE = "file"          # 真正独立的文件（上传、手动视频下载、收藏提升出的图片）
    MUSIC = "music"        # 本地曲库曲目（Songloft 库存，D43）；播客/在线音频仍是 post（D33 边界）


@dataclass(frozen=True)
class Policy:
    retention: str  # "period" | "forever"
    in_feed: bool


STREAM = Policy(retention="period", in_feed=True)
LIBRARY = Policy(retention="forever", in_feed=False)


@dataclass(frozen=True)
class KindSpec:
    kind: ContentKind
    label: str
    retention: str                        # "period"（按保留期删除或压缩，允许 referenced）| "forever"（永不清理，资源须全部 landed）
    in_feed: bool                         # 是否进通用信息流口径
    state_vocab: tuple[str, ...] = ()     # set:status 合法取值
    record_types: tuple[str, ...] = ()    # 允许的发生类事件类型
    promote_to: ContentKind | None = None # 手动收藏后晋升目标 kind
    search_fields: tuple[str, ...] = ("title", "body", "author")
    timeline: str = "card"                # 穿越视图渲染方式: card / media / compact


def _define(
    kind: ContentKind,
    preset: Policy,
    *,
    label: str,
    retention: str | None = None,
    in_feed: bool | None = None,
    state_vocab: tuple[str, ...] = (),
    record_types: tuple[str, ...] = (),
    promote_to: ContentKind | None = None,
    search_fields: tuple[str, ...] = ("title", "body", "author"),
    timeline: str = "card",
) -> KindSpec:
    eff_retention = retention if retention is not None else preset.retention
    assert eff_retention in ("period", "forever"), f"非法 retention: {eff_retention}"
    return KindSpec(
        kind=kind,
        label=label,
        retention=eff_retention,
        in_feed=preset.in_feed if in_feed is None else in_feed,
        state_vocab=state_vocab,
        record_types=record_types,
        promote_to=promote_to,
        search_fields=search_fields,
        timeline=timeline,
    )


FILM_WATCH_STATUSES = ("unmarked", "backlog", "want", "watching", "watched", "dropped")
BOOK_READ_STATUSES = ("want", "reading", "read", "dropped")
NOTE_STATUSES = ("inbox", "processed")

KINDS: dict[str, KindSpec] = {
    s.kind.value: s
    for s in [
        _define(
            ContentKind.POST,
            STREAM,
            label="发布",
            state_vocab=("read",),
            record_types=("opened", "played", "judged"),
            promote_to=ContentKind.DOC,
            search_fields=("title", "body", "author"),
            timeline="card",
        ),
        _define(
            ContentKind.BRIEF,
            STREAM,
            label="简报",
            state_vocab=("read",),
            record_types=("opened",),
            search_fields=("title", "body"),
            timeline="card",
        ),
        _define(
            ContentKind.FILM,
            LIBRARY,
            label="影视",
            state_vocab=FILM_WATCH_STATUSES,
            record_types=("watched", "played"),
            search_fields=("title", "author", "raw.original_title", "raw.overview"),
            timeline="media",
        ),
        _define(
            ContentKind.BOOK,
            LIBRARY,
            label="图书",
            state_vocab=BOOK_READ_STATUSES,
            record_types=("highlight", "note", "finished"),
            search_fields=("title", "author", "body"),
            timeline="media",
        ),
        _define(
            ContentKind.DOC,
            LIBRARY,
            label="文档库",
            state_vocab=("read",),
            record_types=("opened", "highlight", "note", "judged"),
            search_fields=("title", "body", "author"),
            timeline="card",
        ),
        _define(
            ContentKind.NOTE,
            LIBRARY,
            label="备忘",
            state_vocab=NOTE_STATUSES,
            record_types=("judged",),
            search_fields=("title", "body"),
            timeline="compact",
        ),
        _define(
            ContentKind.BOOKMARK,
            LIBRARY,
            label="书签",
            state_vocab=(),
            record_types=("opened",),
            search_fields=("title", "url", "body"),
            timeline="compact",
        ),
        _define(
            ContentKind.FILE,
            LIBRARY,
            label="文件",
            state_vocab=(),
            record_types=("played", "opened"),
            search_fields=("title", "body"),
            timeline="media",
        ),
        # D43: 音乐——曲目级条目，专辑/艺人是 raw_data 字段 + 分面；无手动状态词表
        # （"听没听过"由播放事实回答），手动表态只用通用 set:favorite/rating/tags
        _define(
            ContentKind.MUSIC,
            LIBRARY,
            label="音乐",
            state_vocab=(),
            record_types=("played",),
            search_fields=("title", "author", "raw.album", "raw.genre"),
            timeline="media",
        ),
    ]
}

assert set(KINDS) == {k.value for k in ContentKind}, "KINDS 必须覆盖 ContentKind 的每一个值"


# ============ 资源、关系与事件词表 ============

ASSET_ROLES = ("cover", "poster", "inline", "enclosure", "file")
ASSET_STATES = ("referenced", "landed")

LINK_RELS = ("derived_from", "duplicate_of")

# 表态字段（全部由 set:<field> 事件投影到 item_states）
ATTITUDE_FIELDS = ("status", "rating", "favorite", "lead", "note", "tags")
SET_EVENT_TYPES = tuple(f"set:{f}" for f in ATTITUDE_FIELDS)

# 发生类事件与补偿更正事件
OCCURRENCE_EVENT_TYPES = ("watched", "played", "highlight", "note", "judged", "opened", "finished")
CORRECTION_EVENT_TYPES = ("amend", "retract")
ALL_EVENT_TYPES = SET_EVENT_TYPES + OCCURRENCE_EVENT_TYPES + CORRECTION_EVENT_TYPES

# 各发生类事件允许携带的 meta 键登记（解 Q6）
RECORD_META_FIELDS: dict[str, tuple[str, ...]] = {
    "watched": ("rating", "rewatch", "migrated"),
    # D43/D45: 音乐逐次播放扩展——duration=实听秒数, position=结束位置秒,
    # outcome ∈ completed/skipped/stopped/unknown, context={type,key}, device ∈ speaker/web/voice/unknown
    "played": ("duration", "position", "migrated", "outcome", "context", "device"),
    "highlight": ("color", "cfi_range", "section_index", "migrated"),
    "note": ("color", "cfi_range", "section_index", "migrated"),
    "judged": ("verdict", "tracking_line", "ref"),
    "opened": ("migrated",),
    "finished": ("migrated",),
}


# ============ 查询与校验函数 ============

def get_kind_spec(kind: str | None) -> KindSpec | None:
    return KINDS.get(kind or "")


def in_feed_kinds() -> tuple[str, ...]:
    return tuple(k for k, s in KINDS.items() if s.in_feed)


def readable_kinds() -> tuple[str, ...]:
    """具备已读/未读语义（state_vocab 含 'read'）的领域"""
    return tuple(k for k, s in KINDS.items() if "read" in s.state_vocab)


def is_readable_kind(kind: str | None) -> bool:
    spec = get_kind_spec(kind)
    return bool(spec and "read" in spec.state_vocab)


def period_retention_kinds() -> tuple[str, ...]:
    return tuple(k for k, s in KINDS.items() if s.retention == "period")


def forever_retention_kinds() -> tuple[str, ...]:
    return tuple(k for k, s in KINDS.items() if s.retention == "forever")


def is_valid_status(kind: str, status: str | None) -> bool:
    if status is None:
        return True
    spec = get_kind_spec(kind)
    if not spec or not spec.state_vocab:
        return False
    return status in spec.state_vocab


def is_valid_origin(origin: str | None) -> bool:
    """origin 取值: manual / avatar:<skill> / sync:<source>（D17）"""
    if not origin:
        return False
    if origin == "manual":
        return True
    if origin.startswith("avatar:") and len(origin) > len("avatar:"):
        return True
    if origin.startswith("sync:") and len(origin) > len("sync:"):
        return True
    return False


def is_high_priority_origin(origin: str | None) -> bool:
    """投影优先级: manual 与 avatar:* 同级（高），高于 sync:*（D15、D17）"""
    if not origin:
        return False
    return origin == "manual" or origin.startswith("avatar:")
