"""Allin-One MCP Server -- 信息流数据服务

复用 backend ORM 模型，直连 PostgreSQL。
供 Claude Code / Cursor 等 AI CLI 查询个人信息流数据。

传输模式：
- 默认 stdio（本地开发）
- MCP_TRANSPORT=http → streamable-http (stateless JSON)，监听 0.0.0.0:8001/mcp
"""

import asyncio
import json
import logging
import os
import sys
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta

import pandas as pd

# 确保 backend/ 在 sys.path 中，使 import app.* 可用
sys.path.insert(0, os.path.dirname(__file__))

import app.models  # noqa: F401 — 确保 mapper 初始化

from mcp.server.fastmcp import FastMCP
from sqlalchemy import create_engine, func
from sqlalchemy.orm import joinedload, sessionmaker

from app.core.config import settings
from app.core.time import utcnow
from app.models.source_types import is_schedulable
from app.models.content import (
    FEED_SCOPE,
    Asset,
    ContentItem,
    ContentStatus,
    DataPoint,
    ItemEvent,
    ItemLink,
    ItemState,
    SourceCategory,
    SourceConfig,
    SourceType,
    get_source_category,
)
from app.models.kinds import (
    ATTITUDE_FIELDS,
    KINDS as KIND_SPECS,
    OCCURRENCE_EVENT_TYPES,
    ContentKind,
    get_kind_spec,
    in_feed_kinds,
)
from app.models.series_registry import get_series_spec, list_registered_series
from app.services.dedup import is_not_duplicate_clause
from app.services.item_events import (
    append_event,
    resolve_effective_events,
    set_attitude,
)
from app.services.promotion import ensure_promotion_skeleton, execute_promotion, find_promoted_doc
from app.services.search_service import apply_search_filter, search_items as run_shared_search
from app.services.financial_data_client import (
    FinancialDataClient,
    get_financial_client,
    tool_enabled,
)
from app.services.financial_symbols import a_share_suffix, from_fd_symbol, to_fd_symbol
from app.services import system_health
from app.services.source_cleanup import SourceDeleteBlocked, cascade_delete_source
from app.services.source_service import (
    validate_source_config,
    validate_source_name_unique,
    validate_source_type,
)

logger = logging.getLogger(__name__)

# ============ 数据库连接（独立 engine） ============

mcp_engine = create_engine(
    settings.DATABASE_URL,
    pool_size=3,
    max_overflow=2,
    pool_recycle=3600,
    pool_pre_ping=True,
)
MCPSession = sessionmaker(bind=mcp_engine)

_TIME_RANGE_DAYS = {"1d": 1, "3d": 3, "7d": 7, "30d": 30}

_VALID_STATUSES = {s.value for s in ContentStatus}


@contextmanager
def get_db():
    db = MCPSession()
    try:
        yield db
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


# ============ 错误返回 ============
#
# 所有工具的失败都长一个样：{"error": "<给人看的文案>", "error_code": "<稳定的机器码>", ...附加字段}
# - error 保持为字符串（早期工具就是这个形状，已有的调用方 / skill 提示词按它判断失败）
# - error_code 供 agent 分支决策，取值只有下面这几个；新增前先想想现有的是否够用
# - 附加字段按码约定: AMBIGUOUS → candidates；INVALID_ARGUMENT → 可选 valid_values；
#   UPSTREAM_UNAVAILABLE → retryable；任何码都可带 hint（下一步该怎么做）
# 批量工具里逐条的 {"ok": false, "error": ...} 是结果的一部分，不走这里。

ERROR_CODES = {
    "INVALID_ARGUMENT",      # 参数缺失 / 取值不合法，改参数重试
    "NOT_FOUND",             # 指定的对象不存在
    "AMBIGUOUS",             # 模糊匹配命中多个，从 candidates 里挑一个精确指定
    "CONFLICT",              # 与现有状态冲突（重名、受保护的数据源不能非级联删除）
    "NOT_CONFIGURED",        # 依赖的外部服务未配置 Key
    "UPSTREAM_UNAVAILABLE",  # 外部接口暂不可用
    "INTERNAL",              # 未预期异常，详情在 allin-mcp 容器日志
}


def _err(code: str, message: str, **extra) -> str:
    assert code in ERROR_CODES, code
    return json.dumps({"error": message, "error_code": code, **extra}, ensure_ascii=False, default=str)


def _internal_error(tool: str, e: Exception) -> str:
    logger.error("%s failed: %s", tool, e, exc_info=True)
    return _err("INTERNAL", f"{tool} 内部错误: {type(e).__name__}: {e}",
                hint="未预期异常，堆栈在 allin-mcp 容器日志里")


# ============ 辅助函数 ============

def _parse_date(date_str: str | None) -> datetime | None:
    """解析 YYYY-MM-DD 日期字符串为 naive datetime"""
    if not date_str:
        return None
    try:
        return datetime.strptime(date_str, "%Y-%m-%d")
    except ValueError:
        return None


def _extract_analysis(item: ContentItem) -> dict:
    """安全解析 analysis_result JSONB 字段"""
    data = item.analysis_result if isinstance(item.analysis_result, dict) else {}
    if data:
        return {
            "summary": data.get("summary") or data.get("content", ""),
            "tags": data.get("tags", []),
            "sentiment": data.get("sentiment", ""),
        }
    return {"summary": "", "tags": [], "sentiment": ""}


def _time_range_to_dates(time_range: str | None) -> tuple[datetime | None, datetime | None]:
    """将快捷时间范围转换为 (start_date, end_date)"""
    if not time_range:
        return None, None
    now = utcnow()
    days = _TIME_RANGE_DAYS.get(time_range)
    if days is None:
        return None, None
    start = (now - timedelta(days=days)).replace(hour=0, minute=0, second=0, microsecond=0)
    return start, now


def _resolve_source(db, source_id: str | None, source_name: str | None) -> tuple[SourceConfig | None, str | None]:
    """通过 ID 或名称定位数据源。

    返回: (source, error_json) — 恰好一个为 None。
    - source_id 优先精确匹配
    - source_name 使用模糊匹配，多个匹配时返回候选列表的 error_json
    """
    if not source_id and not source_name:
        return None, _err("INVALID_ARGUMENT", "需要提供 source_id 或 source_name")
    if source_id:
        source = db.get(SourceConfig, source_id)
        if not source:
            return None, _err("NOT_FOUND", f"数据源不存在: {source_id}")
        return source, None
    # 按名称模糊查找
    matches = db.query(SourceConfig).filter(SourceConfig.name.ilike(f"%{source_name}%")).all()
    if not matches:
        return None, _err("NOT_FOUND", f"找不到名称匹配 '{source_name}' 的数据源", hint="用 get_sources 查看现有数据源")
    if len(matches) > 1:
        candidates = [{"id": s.id, "name": s.name, "source_type": s.source_type} for s in matches]
        return None, _err("AMBIGUOUS", f"找到 {len(matches)} 个匹配，请用 source_id 精确指定", candidates=candidates)
    return matches[0], None


# ============ MCP Server ============

mcp = FastMCP(
    "allin-one",
    host="0.0.0.0",
    port=int(os.environ.get("MCP_PORT", "8001")),
    transport_security={
        "enable_dns_rebinding_protection": False,
    },
)


@mcp.tool(annotations={"readOnlyHint": True})
def list_items(
    kind: str = "",
    time_range: str = "",
    start_date: str = "",
    end_date: str = "",
    source_name: str = "",
    keyword: str = "",
    status: str = "",
    pipeline_status: str = "",
    favorites_only: bool = False,
    leads_only: bool = False,
    unread_only: bool = False,
    film_kind: str = "",
    artist: str = "",
    album: str = "",
    genre: str = "",
    tag: str = "",
    year_from: int = 0,
    year_to: int = 0,
    in_emby: str = "",
    in_library: str = "",
    limit: int = 20,
    offset: int = 0,
) -> str:
    """List items across any domain (`kind`) from the unified content store.

    - Leave `kind` empty to query the information feed (`post`, `brief`, `note`).
    - Pass `kind="film"` for the personal film library (supports `status` in unmarked/backlog/want/watching/watched/dropped, `film_kind` in movie/series, `genre`, `year_from`, `year_to`, `in_emby`, `limit` up to 500).
    - Pass `kind="music"` for the music library (supports `artist`, `album`, `genre`, `tag`, `year_from`, `year_to`, `in_library`, `favorites_only`, `keyword`, `limit` up to 500; returns track metadata, `songloft_id`, play counts, rating/tags/note).
    - Pass `kind="book"`, `"doc"`, `"note"` (e.g. `status="inbox"` for unprocessed memos), `"bookmark"`, `"file"`, or comma-separated kinds / `"all"`.
    """
    import sqlalchemy as sa
    from sqlalchemy import or_

    is_film_only = kind.strip() == ContentKind.FILM.value
    is_music_only = kind.strip() == ContentKind.MUSIC.value
    max_lim = 500 if (is_film_only or is_music_only) else 100
    limit = max(1, min(limit, max_lim))
    offset = max(0, offset)

    try:
        with get_db() as db:
            if is_film_only:
                from app.services.film_library import (
                    IS_FILM,
                    KINDS as FILM_SUBKINDS,
                    WATCH_STATUSES,
                    serialize_film,
                )

                query = (
                    db.query(ContentItem, ItemState)
                    .outerjoin(ItemState, ItemState.content_id == ContentItem.id)
                    .filter(IS_FILM)
                )
                if status:
                    wanted = [x.strip() for x in status.split(",") if x.strip() in WATCH_STATUSES]
                    if wanted:
                        non_unmarked = [s for s in wanted if s != "unmarked"]
                        conds = []
                        if non_unmarked:
                            conds.append(ItemState.status.in_(non_unmarked))
                        if "unmarked" in wanted:
                            conds.append(
                                or_(
                                    ItemState.content_id.is_(None),
                                    ItemState.status.is_(None),
                                    ItemState.status == "unmarked",
                                )
                            )
                        if conds:
                            query = query.filter(or_(*conds))
                if film_kind in FILM_SUBKINDS:
                    query = query.filter(ContentItem.raw_data["kind"].astext == film_kind)
                if genre:
                    query = query.filter(ContentItem.raw_data["genres"].contains([genre]))
                if year_from:
                    query = query.filter(ContentItem.raw_data["year"].astext.cast(sa.Integer) >= year_from)
                if year_to:
                    query = query.filter(ContentItem.raw_data["year"].astext.cast(sa.Integer) <= year_to)
                if in_emby.lower() == "true":
                    query = query.filter(ContentItem.raw_data["emby"]["in_library"].astext == "true")
                elif in_emby.lower() == "false":
                    query = query.filter(
                        or_(
                            ContentItem.raw_data["emby"]["in_library"].astext.is_(None),
                            ContentItem.raw_data["emby"]["in_library"].astext != "true",
                        )
                    )
                if keyword:
                    query = apply_search_filter(
                        query, keyword, kinds=[ContentKind.FILM.value], hide_promoted_post=False
                    )
                total_count = query.count()
                rows = (
                    query.order_by(
                        ContentItem.raw_data["year"].astext.cast(sa.Integer).desc().nulls_last(),
                        ContentItem.title.asc(),
                    )
                    .offset(offset)
                    .limit(limit)
                    .all()
                )
                cids = [c.id for c, _ in rows]
                ev_map: dict[str, list[ItemEvent]] = {cid: [] for cid in cids}
                if cids:
                    for ev in (
                        db.query(ItemEvent)
                        .filter(
                            ItemEvent.content_id.in_(cids),
                            ItemEvent.type.in_(["watched", "amend", "retract"]),
                        )
                        .all()
                    ):
                        ev_map.setdefault(ev.content_id, []).append(ev)
                items = []
                for content, st in rows:
                    f = serialize_film(content, state=st, events=ev_map.get(content.id, []), brief=True)
                    f.pop("poster_url", None)
                    items.append(f)
                return json.dumps(
                    {
                        "items": items,
                        "total_count": total_count,
                        "offset": offset,
                        "returned": len(items),
                        "has_more": offset + len(items) < total_count,
                    },
                    ensure_ascii=False,
                    default=str,
                )

            if is_music_only:
                from app.services.music_library import serialize_music

                query = (
                    db.query(ContentItem, ItemState)
                    .outerjoin(ItemState, ItemState.content_id == ContentItem.id)
                    .filter(ContentItem.kind == ContentKind.MUSIC.value)
                )
                if artist:
                    query = query.filter(ContentItem.raw_data["artist"].astext == artist)
                if album:
                    query = query.filter(ContentItem.raw_data["album"].astext == album)
                if genre:
                    query = query.filter(ContentItem.raw_data["genre"].astext == genre)
                if tag:
                    query = query.filter(ItemState.tags.any(tag))
                if year_from:
                    query = query.filter(ContentItem.raw_data["year"].astext.cast(sa.Integer) >= year_from)
                if year_to:
                    query = query.filter(ContentItem.raw_data["year"].astext.cast(sa.Integer) <= year_to)
                if in_library.lower() == "true":
                    query = query.filter(ContentItem.raw_data["songloft"]["in_library"].astext == "true")
                elif in_library.lower() == "false":
                    query = query.filter(
                        or_(
                            ContentItem.raw_data["songloft"]["in_library"].astext.is_(None),
                            ContentItem.raw_data["songloft"]["in_library"].astext != "true",
                        )
                    )
                if favorites_only:
                    query = query.filter(ItemState.favorited_at.isnot(None))
                if keyword:
                    query = apply_search_filter(
                        query, keyword, kinds=[ContentKind.MUSIC.value], hide_promoted_post=False
                    )
                total_count = query.count()
                rows = (
                    query.order_by(
                        ContentItem.raw_data["songloft"]["last_played_at"].astext.desc().nulls_last(),
                        ContentItem.title.asc(),
                        ContentItem.id.asc(),
                    )
                    .offset(offset)
                    .limit(limit)
                    .all()
                )
                items = []
                for content, st in rows:
                    m = serialize_music(content, state=st)
                    m.pop("contexts", None)
                    m.pop("cover_asset_id", None)
                    m.pop("songloft_url", None)
                    items.append(m)
                return json.dumps(
                    {
                        "items": items,
                        "total_count": total_count,
                        "offset": offset,
                        "returned": len(items),
                        "has_more": offset + len(items) < total_count,
                    },
                    ensure_ascii=False,
                    default=str,
                )

            query = (
                db.query(ContentItem, ItemState)
                .options(joinedload(ContentItem.source))
                .outerjoin(SourceConfig, ContentItem.source_id == SourceConfig.id)
                .outerjoin(ItemState, ItemState.content_id == ContentItem.id)
                .filter(is_not_duplicate_clause())
            )

            selected_kinds: list[str] | None = None
            if kind and kind.strip() != "all":
                selected_kinds = [k.strip() for k in kind.split(",") if k.strip() in KIND_SPECS]
                if not selected_kinds:
                    return _err("INVALID_ARGUMENT", f"Unknown kind '{kind}'", valid_values=sorted(KIND_SPECS))
                query = query.filter(ContentItem.kind.in_(selected_kinds))
            elif not kind:
                query = query.filter(FEED_SCOPE)
                selected_kinds = list(in_feed_kinds())

            # Date filtering: library kinds default to all time unless specified; feed defaults to today
            is_default_feed = not kind
            if time_range:
                start_dt, end_dt = _time_range_to_dates(time_range)
            elif start_date or end_date:
                start_dt = _parse_date(start_date) if start_date else None
                end_dt = _parse_date(end_date) if end_date else None
                if end_dt:
                    end_dt = end_dt.replace(hour=23, minute=59, second=59)
            elif is_default_feed and not (favorites_only or leads_only):
                today = utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
                start_dt = today
                end_dt = today.replace(hour=23, minute=59, second=59)
            else:
                start_dt, end_dt = None, None

            if start_dt:
                query = query.filter(ContentItem.collected_at >= start_dt)
            if end_dt:
                query = query.filter(ContentItem.collected_at <= end_dt)

            if pipeline_status:
                if pipeline_status not in _VALID_STATUSES:
                    return _err(
                        "INVALID_ARGUMENT",
                        f"Invalid pipeline_status '{pipeline_status}'",
                        valid_values=sorted(_VALID_STATUSES),
                    )
                query = query.filter(ContentItem.pipeline_status == pipeline_status)
            elif is_default_feed and not status:
                query = query.filter(
                    ContentItem.pipeline_status.in_([ContentStatus.ANALYZED.value, ContentStatus.READY.value])
                )

            if status:
                if status in _VALID_STATUSES and not pipeline_status and is_default_feed:
                    query = query.filter(ContentItem.pipeline_status == status)
                else:
                    query = query.filter(ItemState.status == status)

            if source_name:
                query = query.filter(SourceConfig.name.ilike(f"%{source_name}%"))
            if keyword:
                query = apply_search_filter(
                    query,
                    keyword,
                    kinds=selected_kinds,
                    hide_promoted_post=(selected_kinds != [ContentKind.POST.value]),
                )
            if favorites_only:
                query = query.filter(ItemState.favorited_at.isnot(None))
            if leads_only:
                query = query.filter(ItemState.lead_at.isnot(None))
            if unread_only:
                query = query.filter(
                    or_(ItemState.content_id.is_(None), ItemState.status.is_(None), ItemState.status != "read")
                )

            total_count = query.count()
            rows = (
                query.order_by(ContentItem.collected_at.desc(), ContentItem.id.desc())
                .offset(offset)
                .limit(limit)
                .all()
            )

            result_items = []
            judged_map: dict[str, dict] = {}
            row_ids = [item.id for item, _ in rows]
            if row_ids:
                jev_by: dict[str, list[ItemEvent]] = {}
                for ev in (
                    db.query(ItemEvent)
                    .filter(
                        ItemEvent.content_id.in_(row_ids),
                        ItemEvent.type.in_(["judged", "amend", "retract"]),
                    )
                    .all()
                ):
                    jev_by.setdefault(ev.content_id, []).append(ev)
                for jcid, jevs in jev_by.items():
                    js = [e for e in resolve_effective_events(jevs) if e.type == "judged"]
                    if js:
                        last = max(js, key=lambda e: (e.at or datetime.min, e.created_at))
                        judged_map[jcid] = {
                            "text": last.text,
                            "verdict": last.meta.get("verdict"),
                            "tracking_line": last.meta.get("tracking_line"),
                            "ref": last.meta.get("ref"),
                            "at": str(last.at) if last.at else None,
                        }
            for item, st in rows:
                analysis = _extract_analysis(item)
                summary = analysis["summary"] or (item.body or "")[:300]
                result_items.append(
                    {
                        "id": item.id,
                        "kind": item.kind,
                        "ref": f"content:{item.id}",
                        "title": item.title,
                        "author": item.author,
                        "source_name": item.source.name if item.source else None,
                        "published_at": str(item.published_at) if item.published_at else None,
                        "collected_at": str(item.collected_at) if item.collected_at else None,
                        "summary": summary[:300],
                        "tags": list(dict.fromkeys([*(analysis["tags"] or []), *(st.tags if st and st.tags else [])])),
                        "sentiment": analysis["sentiment"],
                        "url": item.url,
                        "status": st.status if st else None,
                        "is_favorited": bool(st and st.favorited_at is not None),
                        "is_lead": bool(st and st.lead_at is not None),
                        "is_read": bool(st and st.status == "read"),
                        "latest_judgment": judged_map.get(item.id),
                    }
                )

            return json.dumps(
                {
                    "items": result_items,
                    "total_count": total_count,
                    "offset": offset,
                    "returned": len(result_items),
                    "has_more": offset + len(result_items) < total_count,
                },
                ensure_ascii=False,
                default=str,
            )
    except Exception as e:
        return _internal_error("list_items", e)


@mcp.tool(annotations={"readOnlyHint": True})
def get_item(content_id: str) -> str:
    """Get full details of any item (`post`, `doc`, `film`, `book`, `note`, `brief`, `bookmark`, `file`)
    including `body`, projected `state`, effective `events`, `assets`, and `links`.
    """
    cid = content_id.removeprefix("content:").strip()
    try:
        with get_db() as db:
            item = db.get(ContentItem, cid)
            if not item:
                return _err("NOT_FOUND", "Content not found", content_id=cid)

            st = db.get(ItemState, cid)
            raw_events = db.query(ItemEvent).filter(ItemEvent.content_id == cid).all()
            eff_events = resolve_effective_events(raw_events)
            assets_rows = (
                db.query(
                    Asset.id,
                    Asset.role,
                    Asset.source_url,
                    Asset.filename,
                    Asset.mime,
                    Asset.size,
                    Asset.state,
                )
                .filter(Asset.content_id == cid)
                .all()
            )

            body_text = item.body or ""
            truncated = len(body_text) > 20000
            if truncated:
                body_text = body_text[:20000]

            promoted_doc = find_promoted_doc(db, cid)
            payload = {
                "id": item.id,
                "ref": f"content:{item.id}",
                "kind": item.kind,
                "title": item.title,
                "author": item.author,
                "url": item.url,
                "source_name": item.source.name if item.source else None,
                "published_at": str(item.published_at) if item.published_at else None,
                "collected_at": str(item.collected_at) if item.collected_at else None,
                "pipeline_status": item.pipeline_status,
                "body": body_text,
                "truncated": truncated,
                "raw_data": item.raw_data if item.kind in ("film", "music", "book", "bookmark", "brief") else None,
                "analysis_result": _extract_analysis(item),
                "state": {
                    "status": st.status,
                    "rating": st.rating,
                    "favorited_at": st.favorited_at,
                    "lead_at": st.lead_at,
                    "note": st.note,
                    "tags": list(st.tags or []),
                    "progress": st.progress,
                }
                if st
                else None,
                "events": [
                    {
                        "id": ev.id,
                        "type": ev.type,
                        "origin": ev.origin,
                        "at": ev.at,
                        "precision": ev.precision,
                        "text": ev.text,
                        "note": ev.note,
                        "location": ev.location,
                        "meta": ev.meta,
                    }
                    for ev in eff_events
                    if not ev.type.startswith("set:")
                ],
                "assets": [
                    {
                        "id": a.id,
                        "role": a.role,
                        "mime": a.mime,
                        "size": a.size,
                        "state": a.state,
                        "url": f"/api/assets/{a.id}" if a.state == "landed" else a.source_url,
                    }
                    for a in assets_rows
                ],
                "promoted_doc_id": promoted_doc.id if promoted_doc else None,
            }
            return json.dumps(payload, ensure_ascii=False, default=str)
    except Exception as e:
        return _internal_error("get_item", e)


@mcp.tool(annotations={"readOnlyHint": True})
def search_items(
    q: str,
    kind: str = "",
    favorites_only: bool = False,
    leads_only: bool = False,
    limit: int = 20,
    offset: int = 0,
) -> str:
    """Unified full-text search across item fields (`kinds.search_fields`) AND user event text
    (watch notes, book highlights/notes, memo text, `judged` conclusions).
    Promoted source `post` items are automatically hidden in favor of their permanent `doc` copies unless `kind="post"`.
    """
    if not q or not q.strip():
        return _err("INVALID_ARGUMENT", "q must be non-empty")
    limit = max(1, min(limit, 50))
    offset = max(0, offset)
    kinds = [k.strip() for k in kind.split(",") if k.strip()] if kind else None
    try:
        with get_db() as db:
            res = run_shared_search(
                db,
                q,
                kinds=kinds,
                favorites_only=favorites_only,
                leads_only=leads_only,
                limit=limit,
                offset=offset,
            )
            return json.dumps(res, ensure_ascii=False, default=str)
    except Exception as e:
        return _internal_error("search_items", e)


@mcp.tool(annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True})
def mark_items(
    items: list[dict],
    origin: str = "avatar:mcp",
) -> str:
    """Batch write attitudes (`status`, `rating`, `favorite`, `lead`, `note`, `tags`) or occurrence events
    (`watched`, `judged`, `highlight`, `note`, `opened`, `finished`) through the append-only event & projection engine.

    - Every item dict locates the target by `content_id` (or `id`), OR for films not yet in DB by `tmdb_id` (+`kind`: movie/series) or `title` (+`year`).
    - Common batch read: `[{"content_id": "...", "status": "read"}, ...]`
    - Memo processed: `[{"content_id": "...", "status": "processed"}]` with `origin="avatar:digest"`
    - Record judgment: `[{"content_id": "...", "judged": {"text": "一句话结论", "verdict": "track", "tracking_line": "...", "ref": "topics/..."}}]`
    - Film marks: `[{"tmdb_id": "603", "kind": "movie", "status": "watched", "my_rating": 9, "watched_at": "2026-09", "comment": "..."}]` (pass `origin="manual"` when recording an explicit user statement; manual `favorite=True` on `post` also triggers `doc` promotion).
    """
    from app.models.kinds import is_valid_origin
    from app.services.film_library import apply_film_mark, resolve_or_create_film

    if not isinstance(items, list) or not items:
        return _err("INVALID_ARGUMENT", "items must be a non-empty list")
    if not is_valid_origin(origin):
        return _err("INVALID_ARGUMENT", f"Invalid origin '{origin}'. Expected 'manual' or 'avatar:<skill>'")

    results = []
    docs_to_promote: list[str] = []
    try:
        with get_db() as db:
            for entry in items:
                if not isinstance(entry, dict):
                    results.append({"ok": False, "error": "entry must be a dict"})
                    continue

                raw_cid = entry.get("content_id") or entry.get("id")
                cid = str(raw_cid).removeprefix("content:").strip() if raw_cid else None
                content = db.get(ContentItem, cid) if cid else None

                # 支持按 tmdb_id 或 title+year 解析/新建影片
                if content is None and (entry.get("tmdb_id") or entry.get("title")):
                    content, err = resolve_or_create_film(
                        db,
                        tmdb_id=str(entry["tmdb_id"]) if entry.get("tmdb_id") else None,
                        kind=entry.get("kind"),
                        title=entry.get("title"),
                        year=int(entry["year"]) if entry.get("year") else None,
                    )
                    if err or not content:
                        results.append({"ok": False, "error": err or "resolve failed", "input": entry})
                        continue

                if content is None:
                    results.append({"ok": False, "error": "item not found", "content_id": cid})
                    continue

                item_origin = str(entry.get("origin") or origin)
                try:
                    if content.kind == ContentKind.FILM.value and any(
                        k in entry for k in ("status", "my_rating", "watched_at", "comment", "rewatch", "tags")
                    ):
                        errs = apply_film_mark(db, content, entry, origin=item_origin)
                        if errs:
                            db.rollback()
                            results.append({"ok": False, "error": "; ".join(errs), "content_id": content.id})
                            continue
                    else:
                        if (
                            content.kind == ContentKind.MUSIC.value
                            and "favorite" in entry
                            and entry["favorite"] is not None
                            and not item_origin.startswith("sync:")
                        ):
                            import asyncio
                            from app.services import songloft_manage
                            asyncio.run(
                                songloft_manage.sync_favorite_to_songloft(db, content, bool(entry["favorite"]))
                            )
                        for f in ATTITUDE_FIELDS:
                            if f in entry:
                                set_attitude(db, content, f, entry[f], origin=item_origin)

                    if entry.get("favorite") is True and item_origin == "manual":
                        doc = ensure_promotion_skeleton(db, content)
                        if doc and doc.pipeline_status != "ready":
                            docs_to_promote.append(doc.id)

                    if isinstance(entry.get("judged"), dict):
                        j = entry["judged"]
                        append_event(
                            db,
                            content.id,
                            "judged",
                            origin=item_origin,
                            at=utcnow(),
                            text=j.get("text"),
                            note=j.get("note"),
                            meta={
                                k: v
                                for k, v in {
                                    "verdict": j.get("verdict"),
                                    "tracking_line": j.get("tracking_line"),
                                    "ref": j.get("ref"),
                                }.items()
                                if v is not None
                            },
                        )

                    if isinstance(entry.get("event"), dict):
                        ev = entry["event"]
                        ev_type = ev.get("type")
                        if ev_type not in OCCURRENCE_EVENT_TYPES:
                            raise ValueError(f"Unsupported event type: {ev_type}")
                        append_event(
                            db,
                            content.id,
                            ev_type,
                            origin=item_origin,
                            at=_parse_date(ev.get("at")) or utcnow(),
                            precision=ev.get("precision"),
                            text=ev.get("text"),
                            note=ev.get("note"),
                            location=ev.get("location"),
                            meta=ev.get("meta"),
                        )

                    db.commit()
                    st = db.get(ItemState, content.id)
                    results.append(
                        {
                            "ok": True,
                            "content_id": content.id,
                            "kind": content.kind,
                            "title": content.title,
                            "status": st.status if st else None,
                            "is_favorited": bool(st and st.favorited_at is not None),
                        }
                    )
                except ValueError as ve:
                    db.rollback()
                    results.append({"ok": False, "error": str(ve), "content_id": content.id})

            for doc_id in docs_to_promote:
                execute_promotion(db, doc_id)

        ok_cnt = sum(1 for r in results if r["ok"])
        return json.dumps({"processed": len(results), "ok": ok_cnt, "results": results}, ensure_ascii=False, default=str)
    except Exception as e:
        return _internal_error("mark_items", e)


@mcp.tool(annotations={"readOnlyHint": True})
def get_series(
    series: str = "",
    domain: str = "",
    start_date: str = "",
    end_date: str = "",
    limit: int = 120,
) -> str:
    """Query subjectless time-series `data_points` (financial indicators, health metrics, environment).
    Leave `series` empty to list all registered/stored series and their point counts.
    """
    limit = max(1, min(limit, 1000))
    try:
        with get_db() as db:
            if not series.strip():
                agg_rows = (
                    db.query(
                        DataPoint.series,
                        func.count(DataPoint.id).label("cnt"),
                        func.max(DataPoint.ts).label("latest_ts"),
                    )
                    .group_by(DataPoint.series)
                    .all()
                )
                counts_map = {r.series: (r.cnt, r.latest_ts) for r in agg_rows}
                specs = {s.series: s for s in list_registered_series()}
                for sk in counts_map:
                    if sk not in specs and (sp := get_series_spec(sk)):
                        specs[sk] = sp
                out = []
                for key in sorted(specs):
                    sp = specs[key]
                    if domain and sp.domain != domain:
                        continue
                    cnt, lts = counts_map.get(key, (0, None))
                    out.append(
                        {
                            "series": sp.series,
                            "label": sp.label,
                            "unit": sp.unit,
                            "domain": sp.domain,
                            "aggregation": sp.aggregation,
                            "count": cnt,
                            "latest_ts": str(lts) if lts else None,
                        }
                    )
                return json.dumps({"series": out, "count": len(out)}, ensure_ascii=False)

            spec = get_series_spec(series.strip())
            if not spec:
                return _err("NOT_FOUND", f"Unregistered series '{series}'")

            q = db.query(DataPoint).filter(DataPoint.series == spec.series)
            if start_date and (sdt := _parse_date(start_date)):
                q = q.filter(DataPoint.ts >= sdt)
            if end_date and (edt := _parse_date(end_date)):
                q = q.filter(DataPoint.ts <= edt.replace(hour=23, minute=59, second=59))

            pts = q.order_by(DataPoint.ts.desc()).limit(limit).all()
            pts.reverse()
            return json.dumps(
                {
                    "series": spec.series,
                    "label": spec.label,
                    "unit": spec.unit,
                    "domain": spec.domain,
                    "aggregation": spec.aggregation,
                    "points": [
                        {
                            "ts": p.ts.isoformat(),
                            "value": p.value,
                            "meta": p.meta,
                        }
                        for p in pts
                    ],
                    "count": len(pts),
                },
                ensure_ascii=False,
                default=str,
            )
    except Exception as e:
        return _internal_error("get_series", e)


@mcp.tool(annotations={"readOnlyHint": True})
def get_sources(
    status: str = "",
    keyword: str = "",
) -> str:
    """List all content sources with their status, last collection time,
    and today's content count. Use this to check system health or find source names.

    Args:
        status: Filter by "active", "inactive", or "failing".
        keyword: Search source name.
    """
    try:
        with get_db() as db:
            query = db.query(SourceConfig)

            if status == "active":
                query = query.filter(SourceConfig.is_active == True)  # noqa: E712
            elif status == "inactive":
                query = query.filter(SourceConfig.is_active == False)  # noqa: E712
            elif status == "failing":
                query = query.filter(SourceConfig.consecutive_failures > 0)

            if keyword:
                query = query.filter(SourceConfig.name.ilike(f"%{keyword}%"))

            sources = query.order_by(SourceConfig.name).all()
            source_ids = [s.id for s in sources]

            # Batch aggregate: today's content count per source
            today_start = utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
            today_counts = {}
            if source_ids:
                rows = (
                    db.query(ContentItem.source_id, func.count(ContentItem.id))
                    .filter(
                        ContentItem.source_id.in_(source_ids),
                        ContentItem.collected_at >= today_start,
                    )
                    .group_by(ContentItem.source_id)
                    .all()
                )
                today_counts = dict(rows)

            result_sources = []
            total_active = 0
            total_failing = 0
            for s in sources:
                if s.is_active:
                    total_active += 1
                if s.consecutive_failures and s.consecutive_failures > 0:
                    total_failing += 1
                result_sources.append({
                    "id": s.id,
                    "name": s.name,
                    "source_type": s.source_type,
                    "is_active": s.is_active,
                    "last_collected_at": str(s.last_collected_at) if s.last_collected_at else None,
                    "next_collection_at": str(s.next_collection_at) if s.next_collection_at else None,
                    "consecutive_failures": s.consecutive_failures or 0,
                    "content_count_today": today_counts.get(s.id, 0),
                })

            return json.dumps({
                "sources": result_sources,
                "summary": {
                    "total": len(sources),
                    "active": total_active,
                    "failing": total_failing,
                },
            }, ensure_ascii=False, default=str)
    except Exception as e:
        return _internal_error("get_sources", e)


# (toggle_favorite 与 mark_read 已统一收编至 mark_items，D27)


@mcp.tool(annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False})
def create_source(
    name: str,
    url: str = "",
    source_type: str = "",
    rsshub_route: str = "",
    description: str = "",
    schedule_interval_minutes: int = 0,
) -> str:
    """Create a new data source for content collection.

    Supports smart type inference: provide url for RSS feeds, rsshub_route for RSSHub sources.

    Args:
        name: Display name for the source (must be unique).
        url: RSS/Atom feed URL or webpage URL. Required for rss.standard sources.
        source_type: Source type code (e.g. "rss.standard", "rss.hub", "web.scraper").
                     Auto-inferred from url/rsshub_route if omitted.
        rsshub_route: RSSHub route path (e.g. "/bilibili/user/video/123"). Required for rss.hub sources.
        description: Optional description.
        schedule_interval_minutes: Collection interval in minutes (0 = auto mode).
    """
    try:
        with get_db() as db:
            # 智能推导 source_type
            inferred_type = source_type.strip()
            if not inferred_type:
                if rsshub_route:
                    inferred_type = "rss.hub"
                elif url:
                    inferred_type = "rss.standard"
                else:
                    valid = sorted(e.value for e in SourceType)
                    return _err("INVALID_ARGUMENT", "无法推导 source_type，请明确提供", valid_values=valid)

            # 校验 source_type
            err = validate_source_type(inferred_type)
            if err:
                return _err("INVALID_ARGUMENT", err)

            # 构造 config_json
            config_json: dict = {}
            if rsshub_route:
                config_json["rsshub_route"] = rsshub_route.strip()

            # 校验必填配置
            err = validate_source_config(inferred_type, url or None, config_json)
            if err:
                return _err("INVALID_ARGUMENT", err)

            # 名称唯一性
            err = validate_source_name_unique(name, db)
            if err:
                return _err("CONFLICT", err)

            # 构造数据源对象
            source_data = {
                "id": uuid.uuid4().hex,
                "name": name.strip(),
                "source_type": inferred_type,
                "url": url.strip() or None,
                "description": description.strip() or None,
                "config_json": config_json if config_json else None,
                "schedule_enabled": is_schedulable(inferred_type),
                "schedule_mode": ("auto" if schedule_interval_minutes == 0 else "fixed") if is_schedulable(inferred_type) else "manual",
                "schedule_interval_override": schedule_interval_minutes if schedule_interval_minutes > 0 else None,
            }
            source = SourceConfig(**source_data)
            db.add(source)
            db.commit()
            db.refresh(source)

            logger.info("MCP create_source: %s (%s, type=%s)", source.id, source.name, source.source_type)
            return json.dumps({
                "created": True,
                "source": {"id": source.id, "name": source.name, "source_type": source.source_type, "url": source.url},
            }, ensure_ascii=False)
    except Exception as e:
        return _internal_error("create_source", e)


@mcp.tool(annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True})
def update_source(
    source_id: str = "",
    source_name: str = "",
    name: str = "",
    url: str = "",
    description: str = "",
    schedule_interval_minutes: int = -1,
) -> str:
    """Update an existing data source configuration.

    Locate the source by source_id (exact) or source_name (fuzzy match).

    Args:
        source_id: Source ID (exact match, preferred).
        source_name: Source name (fuzzy match, used if source_id not provided).
        name: New display name (leave empty to keep current).
        url: New feed/webpage URL (leave empty to keep current).
        description: New description (leave empty to keep current).
        schedule_interval_minutes: New interval in minutes (-1 = keep current, 0 = switch to auto mode).
    """
    try:
        with get_db() as db:
            source, err = _resolve_source(db, source_id or None, source_name or None)
            if err:
                return err

            updates = {}
            if name.strip():
                err = validate_source_name_unique(name.strip(), db, exclude_id=source.id)
                if err:
                    return _err("CONFLICT", err)
                updates["name"] = name.strip()
            if url.strip():
                updates["url"] = url.strip()
            if description.strip():
                updates["description"] = description.strip()
            if schedule_interval_minutes == 0:
                updates["schedule_mode"] = "auto"
                updates["schedule_interval_override"] = None
            elif schedule_interval_minutes > 0:
                updates["schedule_mode"] = "fixed"
                updates["schedule_interval_override"] = schedule_interval_minutes

            if not updates:
                return _err("INVALID_ARGUMENT", "没有提供任何要更新的字段")

            for k, v in updates.items():
                setattr(source, k, v)
            db.commit()

            logger.info("MCP update_source: %s (%s)", source.id, source.name)
            return json.dumps({
                "updated": True,
                "source_id": source.id,
                "source_name": source.name,
                "changes": list(updates.keys()),
            }, ensure_ascii=False)
    except Exception as e:
        return _internal_error("update_source", e)


@mcp.tool(annotations={"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False})
def delete_source(
    source_id: str = "",
    source_name: str = "",
    cascade: bool = False,
) -> str:
    """Delete a data source.

    By default keeps associated content items (only removes the source config).
    Set cascade=True to also delete all associated content.

    Args:
        source_id: Source ID (exact match, preferred).
        source_name: Source name (fuzzy match, used if source_id not provided).
        cascade: If True, delete all associated content items. Default False (keep content).
    """
    try:
        with get_db() as db:
            source, err = _resolve_source(db, source_id or None, source_name or None)
            if err:
                return err

            sid = source.id
            sname = source.name

            try:
                cascade_delete_source([sid], db, cascade=cascade)
            except SourceDeleteBlocked as e:
                return _err("CONFLICT", str(e), hint="该数据源下有用户数据；确认要连内容一起删除时传 cascade=True")
            db.commit()

            logger.info("MCP delete_source: %s (%s) cascade=%s", sid, sname, cascade)
            return json.dumps({
                "deleted": True,
                "source_id": sid,
                "source_name": sname,
                "content_deleted": cascade,
                "note": "关联内容已删除" if cascade else "关联内容已保留（source_id 已置空）",
            }, ensure_ascii=False)
    except Exception as e:
        return _internal_error("delete_source", e)


@mcp.tool(annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True})
def toggle_source(
    source_id: str = "",
    source_name: str = "",
    action: str = "enable",
) -> str:
    """Enable or disable a data source.

    Disabled sources are not collected automatically but their content is preserved.

    Args:
        source_id: Source ID (exact match, preferred).
        source_name: Source name (fuzzy match, used if source_id not provided).
        action: "enable" or "disable".
    """
    if action not in ("enable", "disable"):
        return _err("INVALID_ARGUMENT", f"Invalid action '{action}'. Use 'enable' or 'disable'.")

    try:
        with get_db() as db:
            source, err = _resolve_source(db, source_id or None, source_name or None)
            if err:
                return err

            source.is_active = (action == "enable")
            db.commit()

            logger.info("MCP toggle_source: %s (%s) -> %s", source.id, source.name, action)
            return json.dumps({
                "updated": True,
                "source_id": source.id,
                "source_name": source.name,
                "is_active": source.is_active,
            }, ensure_ascii=False)
    except Exception as e:
        return _internal_error("toggle_source", e)


# ============ 运行健康度（只读） ============

def _health_window(time_range: str) -> tuple[datetime | None, str | None]:
    days = _TIME_RANGE_DAYS.get(time_range)
    if days is None:
        return None, _err("INVALID_ARGUMENT", f"Invalid time_range '{time_range}'",
                          valid_values=sorted(_TIME_RANGE_DAYS))
    return utcnow() - timedelta(days=days), None


@mcp.tool(annotations={"readOnlyHint": True})
def get_music_signals(window_days: int = 30, content_id: str = "", in_library_only: bool = False) -> str:
    """Music listening signals computed read-time from play events + aggregate facts (D43/D45).

    Per track: `songloft_id`, metadata (`title/artist/album/genre/year/duration/in_library`),
    plays in window, outcome counts (completed/skipped/stopped/unknown), skip_rate
    (denominator = completed+skipped only), avg listened seconds, last played, CST hour histogram,
    aggregate play_count (CAVEAT: miot completions + web starts, skips NOT included — per-play
    events are the only skip evidence), favorited/rating/tags/note.
    Library: totals, outcome distribution, top artists by plays.
    Use for recommendation curation; always pull fresh (no cached taste profiles).

    Args:
        window_days: Event window (1-365, default 30).
        content_id: Optional single track; empty = whole library.
        in_library_only: If True, exclude removed/manual tracks not playable in Songloft.
    """
    try:
        from app.services.music_signals import compute_music_signals
        with get_db() as db:
            return json.dumps(
                compute_music_signals(
                    db, max(1, min(window_days, 365)), content_id or None, in_library_only=in_library_only
                ),
                ensure_ascii=False, default=str,
            )
    except Exception as e:
        return _internal_error("get_music_signals", e)


@mcp.tool(annotations={"readOnlyHint": True})
def get_system_health(time_range: str = "7d") -> str:
    """One-call answer to "is anything silently broken?". Start here for any ops question.

    Returns only what needs attention (healthy parts are just counted):
    - overall: "healthy" / "warning" / "error"
    - sources.problems: collecting sources that keep failing or have a high 7-day failure rate
      (reasons included). Source health always uses a fixed 7-day window.
    - sync.problems: sync/push sources (Emby, Bilibili, WeChat Read, Songloft, ...) whose last sync
      failed, is stalled, lacks a credential, or whose auto-sync has fallen behind.
    - background_jobs.failed: periodic tasks (daily report, cleanup, scheduler heartbeat...) that
      failed within time_range. still_failing=true means it has not succeeded since — these are
      failures no source-level record would ever show. retired=true means the task no longer
      exists in code (leftover history, ignored by overall). The queue keeps no exception text; the
      reason is in the worker container logs.
    - background_jobs.stuck: jobs in "doing" for over an hour.
    - periodic_tasks.problems: registered low-frequency tasks (periodic_registry, D47) that should
      have run but did not — last durable success older than 3x interval, or never succeeded.
      Covers the "silently never ran" hole that background_jobs (failure-only) cannot see.

    Follow up with get_source_health (one source, with run history) or get_recent_failures
    (chronological error messages).

    Args:
        time_range: Window for background job failures: "1d/3d/7d". Finished jobs are purged
            after 7 days, so "30d" sees no more than "7d".
    """
    since, err = _health_window(time_range)
    if err:
        return err
    try:
        with get_db() as db:
            return json.dumps(system_health.system_health(db, since), ensure_ascii=False)
    except Exception as e:
        return _internal_error("get_system_health", e)


@mcp.tool(annotations={"readOnlyHint": True})
def get_source_health(
    source_id: str = "",
    source_name: str = "",
    problems_only: bool = True,
    runs: int = 10,
) -> str:
    """Health of data sources. Same verdicts as the web dashboard.

    Without source_id/source_name: lists sources with their 7-day verdict
    (error / warning / healthy / disabled / sync), reasons, failure rate, last collected time
    and last time new content arrived.
    With a source: adds that source's recent run history including error messages —
    collection runs for collector sources, sync runs for sync/push sources. Use this to answer
    "why did source X stop updating".

    Note a source is only collected when is_active AND schedule_enabled are both true; both
    are returned for a single source.

    Args:
        source_id: Source ID (exact match, preferred).
        source_name: Source name (fuzzy match, used if source_id not provided).
        problems_only: List mode only — return just error/warning sources (default True).
            The summary counts always cover all sources.
        runs: Single-source mode only — number of recent runs to include (default 10, max 50).
    """
    try:
        with get_db() as db:
            overview = system_health.source_health(db)

            if not source_id and not source_name:
                sources = overview["sources"]
                if problems_only:
                    sources = [s for s in sources if s["health"] in ("error", "warning")]
                return json.dumps({
                    "window_days": overview["window_days"],
                    "summary": overview["summary"],
                    "sources": sources,
                }, ensure_ascii=False)

            source, err = _resolve_source(db, source_id or None, source_name or None)
            if err:
                return err
            verdict = next(s for s in overview["sources"] if s["id"] == source.id)
            history = system_health.source_runs(db, source, limit=max(1, min(runs, 50)))
            return json.dumps({
                **verdict,
                "schedule_enabled": source.schedule_enabled,
                "schedule_mode": source.schedule_mode,
                "next_collection_at": source.next_collection_at.isoformat() if source.next_collection_at else None,
                **history,
            }, ensure_ascii=False, default=str)
    except Exception as e:
        return _internal_error("get_source_health", e)


@mcp.tool(annotations={"readOnlyHint": True})
def get_recent_failures(
    time_range: str = "1d",
    source_id: str = "",
    source_name: str = "",
    limit: int = 30,
) -> str:
    """Chronological failure events with error messages, newest first.

    Merges three kinds of run records: "collection" (collector sources), "sync" (built-in sync
    and external push) and "background_job" (periodic tasks; no error text is stored for
    these — check worker container logs). Filtering by source excludes background jobs.

    Args:
        time_range: "1d/3d/7d/30d" (default "1d"). Background jobs only go back 7 days.
        source_id: Only failures of this source (exact match, preferred).
        source_name: Source name (fuzzy match, used if source_id not provided).
        limit: Max events to return (default 30, max 100).
    """
    since, err = _health_window(time_range)
    if err:
        return err
    try:
        with get_db() as db:
            sid = None
            if source_id or source_name:
                source, err = _resolve_source(db, source_id or None, source_name or None)
                if err:
                    return err
                sid = source.id
            events = system_health.recent_failures(db, since, limit=max(1, min(limit, 100)), source_id=sid)
            return json.dumps({
                "time_range": time_range,
                "count": len(events),
                "failures": events,
            }, ensure_ascii=False, default=str)
    except Exception as e:
        return _internal_error("get_recent_failures", e)


# ============ 非通用领域外部检索与收藏统计 ============

@mcp.tool(annotations={"readOnlyHint": True})
def search_tmdb(q: str, year: int = 0) -> str:
    """Search TMDb for a film/series to get its `tmdb_id` before calling `mark_items` on a new film.
    Requires the TMDb API key configured in system settings; otherwise fall back to `mark_items` with `title`+`year`.
    """
    from app.services.film_library import get_tmdb_api_key, tmdb_search

    try:
        with get_db() as db:
            api_key = get_tmdb_api_key(db)
        if not api_key:
            return _err("NOT_CONFIGURED", "TMDb API key not configured; use mark_items with title+year instead")
        results = tmdb_search(api_key, q, year or None)
        for r in results:
            r.pop("poster_path", None)
        return json.dumps({"results": results}, ensure_ascii=False)
    except Exception as e:
        return _internal_error("search_tmdb", e)


@mcp.tool(annotations={"readOnlyHint": True})
def get_favorites_summary(
    time_range: str = "all",
) -> str:
    """Get statistics and summary of favorited items across all domains (`item_states.favorited_at`)."""
    try:
        with get_db() as db:
            since = None
            if time_range and time_range != "all":
                days_map = {"7d": 7, "30d": 30, "90d": 90}
                days = days_map.get(time_range)
                if days is None:
                    return _err("INVALID_ARGUMENT", f"Invalid time_range '{time_range}'. Use '7d', '30d', '90d', or 'all'.")
                since = utcnow() - timedelta(days=days)

            base_filters = [ItemState.favorited_at.isnot(None)]
            if since is not None:
                base_filters.append(ItemState.favorited_at >= since)

            total = (
                db.query(func.count(ContentItem.id))
                .join(ItemState, ItemState.content_id == ContentItem.id)
                .filter(*base_filters)
                .scalar()
                or 0
            )
            if total == 0:
                return json.dumps({"total_favorites": 0, "by_source": [], "by_kind": [], "by_month": [], "recent": []})

            source_counts = (
                db.query(SourceConfig.name, func.count(ContentItem.id))
                .select_from(ContentItem)
                .join(ItemState, ItemState.content_id == ContentItem.id)
                .outerjoin(SourceConfig, ContentItem.source_id == SourceConfig.id)
                .filter(*base_filters)
                .group_by(SourceConfig.name)
                .order_by(func.count(ContentItem.id).desc())
                .limit(10)
                .all()
            )
            by_source = [{"source_name": name or "未知来源", "count": cnt} for name, cnt in source_counts]

            kind_counts = (
                db.query(ContentItem.kind, func.count(ContentItem.id))
                .join(ItemState, ItemState.content_id == ContentItem.id)
                .filter(*base_filters)
                .group_by(ContentItem.kind)
                .all()
            )
            by_kind = [{"kind": k, "count": cnt} for k, cnt in kind_counts]

            month_counts = (
                db.query(
                    func.to_char(ItemState.favorited_at, "YYYY-MM").label("month"),
                    func.count(ContentItem.id),
                )
                .join(ItemState, ItemState.content_id == ContentItem.id)
                .filter(*base_filters)
                .group_by(func.to_char(ItemState.favorited_at, "YYYY-MM"))
                .order_by(func.to_char(ItemState.favorited_at, "YYYY-MM").desc())
                .limit(12)
                .all()
            )
            by_month = [{"month": month, "count": cnt} for month, cnt in month_counts]

            recent_rows = (
                db.query(ContentItem, ItemState)
                .options(joinedload(ContentItem.source))
                .join(ItemState, ItemState.content_id == ContentItem.id)
                .filter(*base_filters)
                .order_by(ItemState.favorited_at.desc())
                .limit(10)
                .all()
            )
            recent = [
                {
                    "id": item.id,
                    "kind": item.kind,
                    "title": item.title,
                    "source_name": item.source.name if item.source else None,
                    "favorited_at": str(st.favorited_at) if st.favorited_at else None,
                    "url": item.url,
                }
                for item, st in recent_rows
            ]

            return json.dumps(
                {
                    "total_favorites": total,
                    "time_range": time_range,
                    "by_source": by_source,
                    "by_kind": by_kind,
                    "by_month": by_month,
                    "recent": recent,
                },
                ensure_ascii=False,
                default=str,
            )
    except Exception as e:
        return _internal_error("get_favorites_summary", e)


# ============ 金融数据工具 ============

_finance_cache: dict[str, tuple[float, pd.DataFrame]] = {}


def _finance_get_cached(key: str, ttl: int = 30) -> pd.DataFrame | None:
    if key in _finance_cache:
        ts, df = _finance_cache[key]
        if time.time() - ts < ttl:
            return df
    return None


def _finance_set_cache(key: str, df: pd.DataFrame):
    _finance_cache[key] = (time.time(), df)


def _safe_val(val, as_str: bool = False):
    """安全提取 DataFrame 值"""
    if val is None or (isinstance(val, float) and pd.isna(val)):
        return None
    if as_str:
        return str(val)
    try:
        return round(float(val), 4)
    except (ValueError, TypeError):
        return str(val)


def _df_to_records(
    df: pd.DataFrame,
    field_map: dict[str, str],
    str_fields: set[str] | None = None,
) -> list[dict]:
    """DataFrame → list[dict]，按 field_map {输出键: 源列名} 映射"""
    str_fields = str_fields or set()
    records = []
    for _, row in df.iterrows():
        rec = {}
        for out_key, src_col in field_map.items():
            if src_col not in row.index:
                rec[out_key] = None
                continue
            rec[out_key] = _safe_val(row[src_col], as_str=(out_key in str_fields))
        records.append(rec)
    return records


async def _ak_call(func, *args, timeout: int = 15, retries: int = 2, **kwargs) -> pd.DataFrame | None:
    """带超时和重试退避的 akshare 调用"""
    for attempt in range(retries):
        try:
            df = await asyncio.wait_for(
                asyncio.to_thread(func, *args, **kwargs),
                timeout=timeout,
            )
            return df if df is not None and not df.empty else None
        except (asyncio.TimeoutError, Exception) as e:
            logger.warning("akshare call %s attempt %d/%d failed: %s", func.__name__, attempt + 1, retries, e)
            if attempt < retries - 1:
                await asyncio.sleep(2 ** attempt)  # 1s, 2s 指数退避
    return None


# --- 列映射 ---

_SPOT_FIELDS = {
    "code": "代码", "name": "名称", "price": "最新价",
    "change_pct": "涨跌幅", "change_amount": "涨跌额",
    "volume": "成交量", "amount": "成交额",
    "high": "最高", "low": "最低", "open": "今开", "prev_close": "昨收",
    "turnover_rate": "换手率", "pe_ratio": "市盈率-动态",
    "pb_ratio": "市净率", "market_cap": "总市值",
}
_SPOT_STR = {"code", "name"}

_INDEX_SPOT_FIELDS = {
    "code": "代码", "name": "名称", "price": "最新价",
    "change_pct": "涨跌幅", "change_amount": "涨跌额",
    "volume": "成交量", "amount": "成交额",
    "high": "最高", "low": "最低", "open": "今开", "prev_close": "昨收",
}

_KLINE_FIELDS_CN = {
    "date": "日期", "open": "开盘", "close": "收盘",
    "high": "最高", "low": "最低", "volume": "成交量",
    "amount": "成交额", "change_pct": "涨跌幅", "turnover": "换手率",
}

_KLINE_FIELDS_EN = {
    "date": "date", "open": "open", "close": "close",
    "high": "high", "low": "low", "volume": "volume",
}

_CRYPTO_FIELDS = {
    "name": "交易品种", "price": "最近报价",
    "change_amount": "涨跌额", "change_pct": "涨跌幅",
    "high_24h": "24小时最高", "low_24h": "24小时最低",
    "volume_24h": "24小时成交量", "market": "市场",
    "updated_at": "更新时间",
}

# --- 宏观指标定义 ---

_MACRO_MAP: dict[str, tuple] = {
    "cpi": ("macro_china_cpi_monthly", {}, "日期", "今值", "CPI 月率"),
    "ppi": ("macro_china_ppi", {}, "月份", "当月", "PPI 工业品出厂价格指数"),
    "pmi": ("macro_china_pmi", {}, "月份", "制造业-指数", "PMI 采购经理指数"),
    "gdp": ("macro_china_gdp", {}, "季度", "国内生产总值-绝对值", "GDP 国内生产总值"),
    "m2":  ("macro_china_money_supply", {}, "月份", "货币和准货币(M2)-数量(亿元)", "M2 货币供应量"),
    "shibor": (
        "rate_interbank",
        {"market": "上海银行同业拆借市场", "symbol": "Shibor人民币", "indicator": "隔夜"},
        "报告日", "利率", "Shibor 隔夜利率",
    ),
}

# 蚂蚁宏观指标 seed（探针经 macro_recall + macro_query 数值验证，口径与 _MACRO_MAP 一致）
# (indicator_code, 每条数据覆盖天数——用于按 count 推算 start_date)
# cpi/shibor 不在此表：蚂蚁无全国 CPI 月率口径、无 Shibor 定盘利率，无限期保持 akshare
_MACRO_FD_SEED: dict[str, tuple[str, int, str]] = {
    # (indicator_code, 每条数据覆盖天数, 精确口径名)
    "ppi": ("110002644", 31, "工业生产者出厂价格指数（上年同月=100，月度）"),
    "pmi": ("110166523", 31, "制造业采购经理指数（季调，月度）"),
    "gdp": ("110000001", 92, "GDP 现价累计值（季度，亿元）"),
    "m2":  ("110111410", 31, "M2 期末值（月度，亿元）"),
}


# --- 加密货币 CoinGecko ---

# 常用币种 symbol → CoinGecko ID 映射
_COIN_IDS = {
    "BTC": "bitcoin", "ETH": "ethereum", "BNB": "binancecoin",
    "SOL": "solana", "XRP": "ripple", "DOGE": "dogecoin",
    "ADA": "cardano", "DOT": "polkadot", "AVAX": "avalanche-2",
    "MATIC": "matic-network", "LINK": "chainlink", "UNI": "uniswap",
    "LTC": "litecoin", "ATOM": "cosmos", "FIL": "filecoin",
    "TRX": "tron", "NEAR": "near", "APT": "aptos",
    "ARB": "arbitrum", "OP": "optimism", "SUI": "sui",
    "PEPE": "pepe", "SHIB": "shiba-inu", "TON": "the-open-network",
}

_COINGECKO_API = "https://api.coingecko.com/api/v3"


async def _crypto_quote(symbols: str, keyword: str, limit: int) -> str:
    """通过 CoinGecko 查询加密货币行情"""
    import httpx

    cache_key = "crypto_coingecko"
    cached = _finance_get_cached(cache_key, ttl=120)  # 2 分钟缓存，避免 rate limit

    if cached is not None:
        records = cached  # 缓存的是 list[dict]
    else:
        # 请求 Top 100 币种（含重试退避）
        data = None
        for attempt in range(3):
            try:
                async with httpx.AsyncClient(timeout=15) as client:
                    r = await client.get(f"{_COINGECKO_API}/coins/markets", params={
                        "vs_currency": "usd", "order": "market_cap_desc",
                        "per_page": 100, "page": 1, "sparkline": "false",
                        "price_change_percentage": "24h",
                    })
                    if r.status_code == 429:
                        await asyncio.sleep(2 ** attempt * 5)  # 5s, 10s, 20s
                        continue
                    r.raise_for_status()
                    data = r.json()
                    break
            except Exception as e:
                logger.warning("CoinGecko API attempt %d failed: %s", attempt + 1, e)
                if attempt < 2:
                    await asyncio.sleep(2 ** attempt * 5)
        if data is None:
            return _err("UPSTREAM_UNAVAILABLE", "加密货币接口暂不可用（CoinGecko rate limit），请稍后重试", retryable=True)

        records = []
        for coin in data:
            records.append({
                "symbol": (coin.get("symbol") or "").upper(),
                "name": coin.get("name", ""),
                "price": _safe_val(coin.get("current_price")),
                "change_pct": _safe_val(coin.get("price_change_percentage_24h")),
                "market_cap": _safe_val(coin.get("market_cap")),
                "volume_24h": _safe_val(coin.get("total_volume")),
                "high_24h": _safe_val(coin.get("high_24h")),
                "low_24h": _safe_val(coin.get("low_24h")),
            })
        _finance_set_cache(cache_key, records)

    # 过滤
    if symbols:
        keys = {s.strip().upper() for s in symbols.split(",") if s.strip()}
        records = [r for r in records if r["symbol"] in keys]
    elif keyword:
        kw = keyword.lower()
        records = [r for r in records if kw in r["symbol"].lower() or kw in r["name"].lower()]

    records = records[:limit]
    return json.dumps({"stocks": records, "count": len(records), "market": "crypto"},
                      ensure_ascii=False, default=str)


_SNAPSHOT_INDICES = [
    # (雪球 symbol, 代码, 市场, 名称)；蚂蚁 symbol 由 to_fd_symbol(code, "index") 派生，
    # 唯一数据源是 financial_symbols.INDEX_FD_SYMBOLS
    ("SH000001", "000001", "A", "上证指数"),
    ("SZ399001", "399001", "A", "深证成指"),
    ("SZ399006", "399006", "A", "创业板指"),
    ("SH000300", "000300", "A", "沪深300"),
    ("SH000905", "000905", "A", "中证500"),
    ("SH000688", "000688", "A", "科创50"),
    ("HKHSI", "HSI", "HK", "恒生指数"),
    ("HKHSCEI", "HSCEI", "HK", "国企指数"),
    ("HKHSTECH", "HSTECH", "HK", "恒生科技"),
    (".DJI", "DJI", "US", "道琼斯"),
    (".IXIC", "IXIC", "US", "纳斯达克"),
]


def _get_fd_client(tool: str) -> "FinancialDataClient | None":
    """按工具级开关获取主源 client；关闭/未配置/冷却中返回 None（调用方走 legacy）"""
    return get_financial_client() if tool_enabled(tool) else None


def _fd_price(row: dict) -> float | str | None:
    """行情价格 coalesce：盘中 close 可能为 None（港股实测）"""
    for key in ("last", "close", "previous_close"):
        val = row.get(key)
        if val is not None:
            return _safe_val(val)
    return None


def _fd_spot_record(code: str, row: dict) -> dict:
    """蚂蚁 basic(+derived) 快照行 → 既有行情契约字段"""
    rec = {
        "code": code, "name": str(row.get("name") or ""),
        "price": _fd_price(row),
        "change_pct": _safe_val(row.get("pct_chg")),
        "change_amount": _safe_val(row.get("price_change")),
        "volume": _safe_val(row.get("volume")),
        "amount": _safe_val(row.get("amount")),
        "high": _safe_val(row.get("high")),
        "low": _safe_val(row.get("low")),
        "open": _safe_val(row.get("open")),
        "prev_close": _safe_val(row.get("previous_close")),
    }
    if "pe_ttm" in row:
        turnover = _safe_val(row.get("turnover_rate"))
        rec.update({
            "pe_ratio": _safe_val(row.get("pe_ttm")),
            "pb_ratio": _safe_val(row.get("pb")),
            "market_cap": _safe_val(row.get("total_mv")),
            # 蚂蚁换手率是小数（0.0036=0.36%），对齐既有百分比口径
            "turnover_rate": round(turnover * 100, 4) if turnover is not None else None,
            "pe_lyr": _safe_val(row.get("pe_lyr")),
            "pe_fwd": _safe_val(row.get("pe_fwd")),
        })
    # 廉价合理性断言：拦截静默单位错位
    if rec["change_pct"] is not None and abs(rec["change_pct"]) > 30:
        logger.warning("financial_data suspicious pct_chg=%s for %s", rec["change_pct"], code)
    return rec


# 雪球动态 token：akshare 内置 xq_a_token 已过期（接口返回 error_code 400016），
# 改为运行时访问 xueqiu.com/hq 获取新鲜 token 并缓存
_xq_token_cache: dict[str, tuple[float, str]] = {}
_XQ_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)


def _fetch_xq_token() -> str | None:
    """访问雪球行情页获取新鲜 xq_a_token（首页 / 不再下发，须用 /hq）"""
    import requests
    try:
        s = requests.Session()
        s.headers.update({"User-Agent": _XQ_UA})
        s.get("https://xueqiu.com/hq", timeout=10)
        return s.cookies.get("xq_a_token")
    except Exception as e:
        logger.warning("fetch xueqiu token failed: %s", e)
        return None


async def _xq_get_token(force: bool = False, ttl: int = 1800) -> str | None:
    """带缓存的雪球 token 获取（默认 30 分钟）；获取失败时回退旧 token"""
    cached = _xq_token_cache.get("token")
    if not force and cached and time.time() - cached[0] < ttl:
        return cached[1]
    token = await asyncio.to_thread(_fetch_xq_token)
    if token:
        _xq_token_cache["token"] = (time.time(), token)
        return token
    return cached[1] if cached else None


async def _xq_spot(symbol: str) -> dict | None:
    """通过雪球查询单只标的行情（token 失效时刷新一次重试）"""
    import akshare as ak
    for attempt in range(2):
        token = await _xq_get_token(force=(attempt == 1))
        df = await _ak_call(
            ak.stock_individual_spot_xq, symbol=symbol, token=token, timeout=10, retries=1
        )
        if df is not None:
            return dict(zip(df["item"], df["value"]))
    return None


@mcp.tool(annotations={"readOnlyHint": True})
async def get_market_snapshot() -> str:
    """获取主要市场指数实时行情概览。

    返回 A 股主要指数（上证、深证、创业板、沪深300、中证500、科创50）、
    港股指数（恒生、国企、恒生科技）和美股指数（道琼斯、纳斯达克）。
    非交易时段返回最近收盘数据。主数据源：蚂蚁 financial-data，降级：雪球。
    响应含 data_source 字段：financial_data=主源 | legacy=降级链 | mixed=批量中部分标的降级。
    """
    cache_key = "market_snapshot"
    cached = _finance_get_cached(cache_key, ttl=30)
    if cached is not None:
        return cached  # 缓存的是 JSON 字符串

    results: list[dict] = []
    fd_hit = legacy_hit = 0

    # 主路径：一次批量拿全部 11 个指数（任何异常都降级，不外抛破坏 JSON 契约）
    fd = _get_fd_client("snapshot")
    snap: dict[str, dict] = {}
    if fd is not None:
        try:
            snap = await fd.basic_snapshot(
                [to_fd_symbol(code, "index") for _, code, _, _ in _SNAPSHOT_INDICES])
        except Exception as e:
            logger.warning("get_market_snapshot fallback to legacy: %s", e)

    for xq_sym, code, mkt, name in _SNAPSHOT_INDICES:
        row = snap.get(to_fd_symbol(code, "index") or "")
        if row is not None:
            rec = _fd_spot_record(code, row)
            rec["market"] = mkt
            rec["name"] = rec["name"] or name
            results.append(rec)
            fd_hit += 1
            continue
        # 逐条降级：主源缺哪个指数补哪个
        data = await _xq_spot(xq_sym)
        if data:
            legacy_hit += 1
            results.append({
                "code": code, "name": data.get("名称", name), "market": mkt,
                "price": _safe_val(data.get("现价")),
                "change_pct": _safe_val(data.get("涨幅")),
                "change_amount": _safe_val(data.get("涨跌")),
                "open": _safe_val(data.get("今开")),
                "prev_close": _safe_val(data.get("昨收")),
                "high": _safe_val(data.get("最高")),
                "low": _safe_val(data.get("最低")),
                "volume": _safe_val(data.get("成交量")),
                "amount": _safe_val(data.get("成交额")),
            })

    if not results:
        return _err("UPSTREAM_UNAVAILABLE", "行情接口暂不可用，请稍后重试", retryable=True)

    data_source = ("financial_data" if not legacy_hit else "mixed") if fd_hit else "legacy"
    if legacy_hit and fd is not None:
        logger.info("get_market_snapshot degraded: fd=%d legacy=%d", fd_hit, legacy_hit)
    result_json = json.dumps(
        {"indices": results, "count": len(results), "data_source": data_source},
        ensure_ascii=False, default=str,
    )
    _finance_set_cache(cache_key, result_json)
    return result_json


_XQ_PREFIX = {"A": {"SH": "6", "SZ": "0,3"}, "HK": {}, "US": {}}


def _to_xq_symbol(code: str, market: str) -> str:
    """将代码转换为雪球 symbol 格式（交易所判定复用 financial_symbols.a_share_suffix，
    与蚂蚁 symbol 映射共享同一份规则，避免两处漂移）"""
    if market == "A":
        return f"{a_share_suffix(code)}{code}"
    return code  # HK: 00700 / US: AAPL 原样


@mcp.tool(annotations={"readOnlyHint": True})
async def get_stock_quote(
    symbols: str = "",
    keyword: str = "",
    market: str = "A",
    limit: int = 10,
) -> str:
    """查询个股实时行情。

    支持 A 股、港股、美股和加密货币。通过代码查询（推荐）或名称关键词搜索。
    主数据源：蚂蚁 financial-data（行情+估值一次拿全），降级：雪球/东方财富。
    加密货币走 CoinGecko。
    响应含 data_source 字段：financial_data=主源 | legacy=降级链 | mixed=批量中部分标的降级。

    Args:
        symbols: 代码，逗号分隔。A股 "600519,000001"；港股 "00700"；美股 "AAPL,MSFT"
        keyword: 名称关键词，如 "茅台"、"Apple"。支持 A/HK/US 三市场（实体识别解析），
            主源不可用时自动降级旧接口（仅 A 股，依赖东方财富）
        market: "A"（A股，默认）| "HK"（港股）| "US"（美股）| "crypto"（加密货币）
        limit: 最大返回条数（默认 10，上限 50）
    """
    if not symbols and not keyword:
        return _err("INVALID_ARGUMENT", "请提供 symbols（代码）或 keyword（关键词）")

    import akshare as ak

    market = market.upper() if market != "crypto" else "crypto"
    limit = max(1, min(limit, 50))

    try:
        # 加密货币 — CoinGecko 免费 API
        if market == "crypto":
            return await _crypto_quote(symbols, keyword, limit)

        if market not in ("A", "HK", "US"):
            return _err("INVALID_ARGUMENT", f"不支持的市场: {market}，可选: A, HK, US, crypto")

        fd = _get_fd_client("quote")

        # 按代码查询 — 主路径：蚂蚁批量（行情+估值一次往返），按 symbol 部分降级雪球
        if symbols:
            codes = [s.strip() for s in symbols.split(",") if s.strip()][:limit]
            fd_map: dict[str, str] = {}
            quotes: dict[str, dict] = {}
            if fd is not None:
                for code in codes:
                    fd_sym = to_fd_symbol(code, market)
                    if fd_sym is None and market == "US":
                        fd_sym = await fd.resolve_us_symbol(code)
                    if fd_sym:
                        fd_map[code] = fd_sym
                if fd_map:
                    try:
                        quotes = await fd.quote_with_valuation(list(fd_map.values()))
                    except Exception as e:
                        logger.warning("get_stock_quote fallback to legacy: %s", e)

            records = []
            fd_hit = legacy_hit = 0
            for code in codes:
                row = quotes.get(fd_map.get(code, ""))
                if row is not None:
                    records.append(_fd_spot_record(code, row))
                    fd_hit += 1
                    continue
                # 逐只降级雪球
                data = await _xq_spot(_to_xq_symbol(code, market))
                if data:
                    legacy_hit += 1
                    records.append({
                        "code": code, "name": str(data.get("名称", "")),
                        "price": _safe_val(data.get("现价")),
                        "change_pct": _safe_val(data.get("涨幅")),
                        "change_amount": _safe_val(data.get("涨跌")),
                        "volume": _safe_val(data.get("成交量")),
                        "amount": _safe_val(data.get("成交额")),
                        "high": _safe_val(data.get("最高")),
                        "low": _safe_val(data.get("最低")),
                        "open": _safe_val(data.get("今开")),
                        "prev_close": _safe_val(data.get("昨收")),
                        "pe_ratio": _safe_val(data.get("市盈率(动)")),
                        "pb_ratio": _safe_val(data.get("市净率")),
                        "market_cap": _safe_val(data.get("资产净值/总市值")),
                    })
            # 统一 schema：mixed 时主源/降级记录的键集合保持一致（缺失显式 None）
            for rec in records:
                for k in ("pe_ratio", "pb_ratio", "market_cap", "turnover_rate", "pe_lyr", "pe_fwd"):
                    rec.setdefault(k, None)
            data_source = ("financial_data" if not legacy_hit else "mixed") if fd_hit else "legacy"
            if legacy_hit and fd is not None:
                logger.info("get_stock_quote degraded: fd=%d legacy=%d", fd_hit, legacy_hit)
            return json.dumps(
                {"stocks": records, "count": len(records), "market": market, "data_source": data_source},
                ensure_ascii=False, default=str)

        # 关键词搜索 — 主路径：entity_recognition 解析名称再批量查行情
        if fd is not None:
            try:
                entities = await fd.recognize(keyword, asset_type="股票")
                suffix_ok = {"A": (".SH", ".SZ", ".BJ"), "HK": (".HK",), "US": (".O", ".N", ".A")}[market]
                syms = [e["symbol"] for e in entities
                        if str(e.get("symbol", "")).endswith(suffix_ok)][:limit]
                if syms:
                    quotes = await fd.quote_with_valuation(syms)
                    records = [_fd_spot_record(from_fd_symbol(s), quotes[s]) for s in syms if s in quotes]
                    if records:
                        return json.dumps(
                            {"stocks": records, "count": len(records), "market": market,
                             "data_source": "financial_data"},
                            ensure_ascii=False, default=str)
            except Exception as e:
                logger.warning("get_stock_quote keyword fallback to legacy: %s", e)

        # 降级：东方财富 push2 全表过滤（可能不可用）
        func_map = {"A": ak.stock_zh_a_spot_em, "HK": ak.stock_hk_spot_em, "US": ak.stock_us_spot_em}
        cache_key = f"stock_spot_{market}"
        df = _finance_get_cached(cache_key, ttl=30)
        if df is None:
            df = await _ak_call(func_map[market], timeout=30)
            if df is not None:
                _finance_set_cache(cache_key, df)
        if df is None:
            return _err("UPSTREAM_UNAVAILABLE", "关键词搜索需要东方财富接口，当前不可用。请改用 symbols 参数直接查询代码")
        df = df[df["名称"].str.contains(keyword, na=False)].head(limit)
        records = _df_to_records(df, _SPOT_FIELDS, _SPOT_STR)
        return json.dumps(
            {"stocks": records, "count": len(records), "market": market, "data_source": "legacy"},
            ensure_ascii=False, default=str)
    except Exception as e:
        return _internal_error("get_stock_quote", e)


_KLINE_FIELDS_TX = {
    "date": "date", "open": "open", "close": "close",
    "high": "high", "low": "low", "volume": "amount",
}

_KLINE_FIELDS_CSINDEX = {
    "date": "日期", "open": "开盘", "close": "收盘",
    "high": "最高", "low": "最低", "volume": "成交量",
    "amount": "成交金额", "change_pct": "涨跌幅",
}


@mcp.tool(annotations={"readOnlyHint": True})
async def get_kline(
    symbol: str,
    market: str = "A",
    period: str = "daily",
    count: int = 30,
    adjust: str = "qfq",
) -> str:
    """查询历史 K 线数据（OHLCV）。

    主数据源：蚂蚁 financial-data（A/HK/US/指数/ETF 全覆盖）。
    降级：A股/ETF 腾讯，指数中证官网，港股/美股新浪。
    后复权（hfq）主源不支持，自动走降级路径；港股/美股主源仅不复权。
    响应含 data_source 字段：financial_data=主源 | legacy=降级链 | mixed=批量中部分标的降级。

    Args:
        symbol: 代码。A股 "600519"；港股 "00700"；美股 "AAPL"；指数 "000300"；ETF "510050"
        market: "A"（A股，默认）| "HK"（港股）| "US"（美股）| "index"（A股指数）| "etf"
        period: "daily"（日K，默认）| "weekly"（周K）| "monthly"（月K）
        count: 返回最近 N 条（默认 30，上限 250）
        adjust: "qfq"（前复权，默认）| "hfq"（后复权）| ""（不复权）。指数无效
    """
    import akshare as ak

    valid_markets = {"A", "HK", "US", "index", "etf"}
    if market not in valid_markets:
        return _err("INVALID_ARGUMENT", f"market 须为 {'/'.join(valid_markets)}，收到: {market}")

    count = max(1, min(count, 250))

    # 主路径：蚂蚁 kline-batch。以下组合跳过主源、优先 legacy：
    # - hfq 后复权（主源不支持，仅腾讯有）
    # - 港/美股 + qfq（主源仅不复权，新浪支持 qfq）；legacy 失败后回主源不复权兜底
    fd = _get_fd_client("kline")
    fd_period = {"daily": "P_Day1", "weekly": "P_Week1", "monthly": "P_Month1"}.get(period)
    fd_first = (
        fd is not None and fd_period is not None and adjust != "hfq"
        and not (market in ("HK", "US") and adjust == "qfq")
    )

    async def _fd_kline() -> tuple[list[dict], str | None] | None:
        """主源 K 线，返回 (records, note)；不可用返回 None（任何异常都降级，不外抛）"""
        if fd is None or fd_period is None:
            return None
        try:
            fd_sym = to_fd_symbol(symbol, market)
            if fd_sym is None and market == "US":
                fd_sym = await fd.resolve_us_symbol(symbol)
            if fd_sym is None:
                return None
            split = "S_Before" if (market in ("A", "etf") and adjust == "qfq") else "S_Unsplit"
            rows = await fd.kline(fd_sym, fd_period, split, count)
        except Exception as e:
            logger.warning("get_kline fallback to legacy: %s", e)
            return None
        if not rows:
            return None
        records = [{
            "date": str(r.get("date") or "")[:10],  # 归一化 YYYY-MM-DD（美股带 12:00:00）
            "open": _safe_val(r.get("open")),
            "close": _safe_val(r.get("close")),
            "high": _safe_val(r.get("high")),
            "low": _safe_val(r.get("low")),
            "volume": _safe_val(r.get("volume")),
            "amount": _safe_val(r.get("amount")),
        } for r in rows]
        note = None
        if market in ("HK", "US") and adjust in ("qfq", "hfq"):
            note = "主数据源港股/美股仅提供不复权数据，本结果为不复权口径"
        return records, note

    def _fd_payload(data: list[dict], note: str | None) -> str:
        # adjust 恒回显请求值（与 legacy 契约一致）；实际口径差异通过 note 传达
        payload = {
            "symbol": symbol, "market": market, "period": period,
            "adjust": "N/A" if market == "index" else adjust,
            "data": data, "count": len(data), "data_source": "financial_data",
        }
        if note:
            payload["note"] = note
        return json.dumps(payload, ensure_ascii=False, default=str)

    if fd_first:
        fd_result = await _fd_kline()
        if fd_result is not None:
            return _fd_payload(*fd_result)
    _period_multiplier = {"daily": 2, "weekly": 10, "monthly": 45}
    days_back = count * _period_multiplier.get(period, 2)
    start = (datetime.now() - timedelta(days=days_back)).strftime("%Y%m%d")
    end = datetime.now().strftime("%Y%m%d")

    try:
        df = None
        fields = _KLINE_FIELDS_CN

        if market == "A":
            # 腾讯数据源（不走 push2）
            tx_sym = f"sz{symbol}" if symbol.startswith("159") or symbol[0] not in "569" else f"sh{symbol}"
            tx_adjust = {"qfq": "qfq", "hfq": "hfq", "": ""}.get(adjust, "qfq")
            df = await _ak_call(
                ak.stock_zh_a_hist_tx, symbol=tx_sym, start_date=start, end_date=end,
                adjust=tx_adjust, timeout=20,
            )
            fields = _KLINE_FIELDS_TX
        elif market == "index":
            # 中证官网（不走 push2）
            df = await _ak_call(
                ak.stock_zh_index_hist_csindex, symbol=symbol,
                start_date=start, end_date=end, timeout=20,
            )
            if df is not None:
                fields = _KLINE_FIELDS_CSINDEX
            else:
                # fallback: 东方财富
                df = await _ak_call(ak.stock_zh_index_daily_em, symbol=symbol, start_date=start, timeout=20)
                fields = _KLINE_FIELDS_EN
        elif market == "HK":
            # 新浪港股日线（不走 push2）
            df = await _ak_call(ak.stock_hk_index_daily_sina, symbol=symbol, timeout=20)
            fields = _KLINE_FIELDS_EN
        elif market == "US":
            # 新浪美股日线（不走 push2）
            us_adjust = adjust if adjust in ("qfq", "hfq") else ""
            df = await _ak_call(ak.stock_us_daily, symbol=symbol, adjust=us_adjust or "qfq", timeout=20)
            fields = _KLINE_FIELDS_EN
        elif market == "etf":
            # 复用腾讯 A 股接口（ETF 和股票共用）
            tx_sym = f"sz{symbol}" if symbol.startswith("159") or symbol[0] not in "569" else f"sh{symbol}"
            tx_adjust = {"qfq": "qfq", "hfq": "hfq", "": ""}.get(adjust, "qfq")
            df = await _ak_call(
                ak.stock_zh_a_hist_tx, symbol=tx_sym, start_date=start, end_date=end,
                adjust=tx_adjust, timeout=20,
            )
            fields = _KLINE_FIELDS_TX

        if df is None:
            # legacy 也失败 → 主源不复权兜底（覆盖 hfq / 港美股 qfq 先走 legacy 的场景）
            if fd is not None and fd_period is not None and not fd_first:
                fd_result = await _fd_kline()
                if fd_result is not None:
                    data, note = fd_result
                    if adjust in ("qfq", "hfq"):
                        note = f"复权数据源不可用，本结果为主数据源不复权口径（请求 adjust={adjust}）"
                    return _fd_payload(data, note)
            return _err("NOT_FOUND", f"未找到 {symbol} ({market}) 的数据，请检查代码和市场类型")

        df = df.tail(count)
        data = _df_to_records(df, fields, str_fields={"date"})

        return json.dumps({
            "symbol": symbol, "market": market, "period": period,
            "adjust": adjust if market not in ("index",) else "N/A",
            "data": data, "count": len(data), "data_source": "legacy",
        }, ensure_ascii=False, default=str)
    except Exception as e:
        return _internal_error("get_kline", e)


@mcp.tool(annotations={"readOnlyHint": True})
async def get_macro_indicator(
    indicator: str,
    count: int = 12,
) -> str:
    """查询中国宏观经济指标最近数据。

    ppi/pmi/gdp/m2 主数据源为蚂蚁 financial-data（仅单一核心序列，见响应 series 字段；
    不含 legacy 口径下的分项/同比副字段），cpi/shibor 走 akshare（主源无同口径数据）。
    响应含 data_source 字段：financial_data=主源 | legacy=降级链 | mixed=批量中部分标的降级。

    Args:
        indicator: 指标名 — cpi | ppi | pmi | gdp | m2 | shibor
        count: 返回最近 N 条（默认 12，上限 120）
    """
    import akshare as ak

    key = indicator.lower().strip()
    if key not in _MACRO_MAP:
        available = ", ".join(_MACRO_MAP.keys())
        return _err("INVALID_ARGUMENT", f"未知指标 '{indicator}'，可选: {available}")

    func_name, params, date_field, value_field, label = _MACRO_MAP[key]
    count = max(1, min(count, 120))

    # 主路径：蚂蚁 macro_query（仅口径已验证的指标）
    fd = _get_fd_client("macro")
    if fd is not None and key in _MACRO_FD_SEED:
        code, days_per_point, series = _MACRO_FD_SEED[key]
        try:
            start = utcnow() - timedelta(days=count * days_per_point + 45)
            unit, rows = await fd.macro_query(code, start)
            if rows:
                data = [{
                    "date": str(r.get("end_date") or "")[:10],
                    "value": _safe_val(r.get("indicator_value")),
                    "disclosure_date": str(r.get("disclosure_date") or "")[:10] or None,
                } for r in rows[-count:]]
                result = {
                    "indicator": key, "label": label,
                    "series": series,  # 精确口径；主源仅单一核心序列，无 legacy 的分项副字段
                    "value_field": "value",
                    "data": data, "count": len(data),
                    "data_source": "financial_data",
                }
                if unit:
                    result["unit"] = unit
                return json.dumps(result, ensure_ascii=False, default=str)
        except Exception as e:
            logger.warning("get_macro_indicator fallback to legacy: %s", e)

    try:
        cache_key = f"macro_{key}"
        df = _finance_get_cached(cache_key, ttl=3600)
        if df is None:
            func = getattr(ak, func_name)
            df = await _ak_call(func, **params, timeout=20)
            if df is not None:
                _finance_set_cache(cache_key, df)

        if df is None:
            return _err("UPSTREAM_UNAVAILABLE", f"{label}: 接口暂不可用", retryable=True)

        # akshare 部分指标按时间倒序排列，统一取最近 count 条
        if len(df) > 1 and date_field in df.columns:
            first_date = str(df.iloc[0][date_field])
            last_date = str(df.iloc[-1][date_field])
            if first_date > last_date:
                # 倒序（新→旧），取 head 并反转为正序
                df = df.head(count).iloc[::-1].reset_index(drop=True)
            else:
                df = df.tail(count)
        else:
            df = df.tail(count)

        data = []
        for _, row in df.iterrows():
            date_val = _safe_val(row.get(date_field), as_str=True)
            value = _safe_val(row.get(value_field))
            if date_val:
                entry = {"date": date_val, "value": value}
                for col in df.columns:
                    if col != date_field and col not in entry:
                        v = _safe_val(row.get(col))
                        if v is not None:
                            entry[col] = v
                data.append(entry)

        return json.dumps({
            "indicator": key, "label": label,
            "value_field": value_field,
            "data": data, "count": len(data),
            "data_source": "legacy",
        }, ensure_ascii=False, default=str)
    except Exception as e:
        return _internal_error("get_macro_indicator", e)


if __name__ == "__main__":
    transport = os.environ.get("MCP_TRANSPORT", "stdio")
    if transport == "http":
        mcp.run(transport="streamable-http")
    else:
        mcp.run()
