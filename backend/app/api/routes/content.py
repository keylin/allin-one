"""统一内容管理 API `/api/content`（v2 模型：覆盖全部 kind 的通用列表、分面、检索、事件流、表态标记与晋升）

设计依据:
  - docs/design_data_model.md §5, §6, §8.5, §8.6, §8.8
  - the-one `_spec/决策记录.md` D13–D17, D22, D25, D26, D27, D33, D34, D35
"""

from __future__ import annotations

import base64
import hashlib
import logging
import mimetypes
import re
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlparse

import httpx
import sqlalchemy as sa
from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile, status
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel
from sqlalchemy import and_, asc, case, desc, exists, func, or_
from sqlalchemy.orm import Session, aliased

from app.core.database import get_db
from app.core.time import utcnow
from app.core.timezone_utils import get_local_day_boundaries
from app.models.content import (
    FEED_SCOPE,
    Asset,
    ContentItem,
    ContentStatus,
    ItemEvent,
    ItemLink,
    ItemState,
    PipelineItemStatus,
    SourceCategory,
    SourceConfig,
    SourceType,
    get_source_category,
)
from app.models.kinds import (
    ATTITUDE_FIELDS,
    BOOK_READ_STATUSES,
    KINDS as KIND_SPECS,
    OCCURRENCE_EVENT_TYPES,
    ContentKind,
    get_kind_spec,
    in_feed_kinds,
    is_readable_kind,
    readable_kinds,
)
from app.schemas import (
    AssetSummary,
    ContentBatchDelete,
    ContentDetailResponse,
    ContentNoteUpdate,
    ContentResponse,
    ContentSubmit,
    ContentSubmitResponse,
    ItemStateSummary,
    error_response,
)
from app.services.blob_store import create_landed_asset, register_referenced_asset
from app.services.book_metadata import search_google_books, search_google_books_structured
from app.services.content_retention import delete_items_with_blobs
from app.services.dedup import hamming_distance, is_duplicate_clause, is_not_duplicate_clause
from app.services.film_library import (
    IS_FILM,
    KINDS as FILM_SUBKINDS,
    TMDB_IMAGE_BASE,
    WATCH_STATUSES,
    _find_film,
    apply_film_mark,
    douban_probe,
    douban_resolve,
    enrich_film,
    enrichment_state,
    find_unenriched,
    get_emby_connection,
    get_tmdb_api_key,
    parse_watch_event_fields,
    resolve_or_create_film,
    serialize_film,
    tmdb_details,
    tmdb_external_id,
    tmdb_search,
    upsert_films,
)
from app.services.item_events import (
    amend_event,
    append_event,
    resolve_effective_events,
    retract_event,
    set_attitude,
    update_observation,
)
from app.services.promotion import ensure_promotion_skeleton, find_promoted_doc
from app.services.search_service import apply_search_filter, escape_like, search_items

logger = logging.getLogger(__name__)
router = APIRouter()

_PIPELINE_STATUS_SET = {s.value for s in PipelineItemStatus}


# ─── 请求模型 ─────────────────────────────────────────────────────────────────

class MarkAllReadRequest(BaseModel):
    source_id: str | None = None
    pipeline_status: str | None = None
    status: str | None = None
    has_video: bool | None = None
    has_audio: bool | None = None
    has_image: bool | None = None
    q: str | None = None
    date_from: str | None = None
    date_to: str | None = None


class EventCreatePayload(BaseModel):
    type: str
    at: str | None = None
    precision: str | None = None
    text: str | None = None
    note: str | None = None
    location: str | None = None
    meta: dict[str, Any] | None = None


class UnifiedMarkRequest(BaseModel):
    """通用表态、观测与事件写入请求"""

    origin: str = "manual"
    # 表态字段
    status: str | None = None
    rating: int | None = None
    favorite: bool | None = None
    lead: bool | None = None
    note: str | None = None
    tags: list[str] | None = None
    # 观测字段
    progress: float | None = None
    position: Any = None
    extra: dict[str, Any] | None = None
    # 影视单次观看快捷字段（兼容前端影视抽屉）
    my_rating: int | None = None
    watched_at: str | None = None
    comment: str | None = None
    rewatch: bool = False
    # 通用发生类事件（highlight / note / played / opened / finished / judged / watched）
    event: EventCreatePayload | None = None


class EventAmendRequest(BaseModel):
    origin: str = "manual"
    at: str | None = None
    watched_at: str | None = None
    precision: str | None = None
    text: str | None = None
    selected_text: str | None = None
    note: str | None = None
    comment: str | None = None
    location: str | None = None
    color: str | None = None
    type: str | None = None
    my_rating: int | None = None
    rating: int | None = None
    meta: dict[str, Any] | None = None


class BatchMarkRequest(BaseModel):
    ids: list[str] | None = None
    items: list[dict[str, Any]] | None = None
    origin: str = "manual"
    status: str | None = None
    favorite: bool | None = None
    lead: bool | None = None
    tags: list[str] | None = None


class FilmCreateRequest(BaseModel):
    tmdb_id: str | None = None
    kind: str | None = "movie"
    title: str | None = None
    year: int | None = None
    status: str | None = None
    my_rating: int | None = None
    watched_at: str | None = None
    comment: str | None = None
    tags: list[str] | None = None


class FilmMetaUpdateRequest(BaseModel):
    title: str | None = None
    year: int | None = None
    kind: str | None = None


class FilmRelinkRequest(BaseModel):
    tmdb_id: str
    kind: str = "movie"


class DoubanLinkRequest(BaseModel):
    douban_id: str | None = None
    url: str | None = None


class BookMetaUpdateRequest(BaseModel):
    title: str | None = None
    author: str | None = None
    description: str | None = None
    isbn: str | None = None
    publisher: str | None = None
    language: str | None = None
    subjects: list[str] | None = None
    publish_date: str | None = None
    series: str | None = None
    page_count: int | None = None
    isbn_10: str | None = None
    isbn_13: str | None = None
    cover_url: str | None = None


class VideoDownloadCreateRequest(BaseModel):
    url: str
    title: str | None = None
    source_id: str | None = None


class ChatHistoryUpdate(BaseModel):
    messages: list[dict]


class ChatRequest(BaseModel):
    messages: list[dict]


class MemoCreateRequest(BaseModel):
    content: str
    title: str | None = None
    tags: list[str] | None = None
    url: str | None = None
    is_lead: bool = False


class BriefCreateRequest(BaseModel):
    title: str
    content: str
    subtype: str | None = None
    published_at: str | None = None
    url: str | None = None
    ref: str | None = None
    external_id: str | None = None


class ContentRecordUpdateRequest(BaseModel):
    title: str | None = None
    body: str | None = None
    url: str | None = None
    published_at: str | None = None
    tags: list[str] | None = None
    status: str | None = None


class JudgmentCreateRequest(BaseModel):
    text: str | None = None
    summary: str | None = None
    verdict: str | None = None
    tracking_line: str | None = None
    ref: str | None = None
    origin: str = "avatar:digest"
    mark_processed: bool | None = None


# ─── 序列化辅助 ───────────────────────────────────────────────────────────────

def _asset_url(a_id: str, state: str, source_url: str | None) -> str | None:
    return f"/api/assets/{a_id}" if state == "landed" else source_url


def _serialize_asset_row(a) -> dict:
    """将轻量查询出的 Asset 元组或 ORM 对象序列化为 AssetSummary dict"""
    url = _asset_url(a.id, a.state, a.source_url)
    return AssetSummary(
        id=a.id,
        role=a.role,
        source_url=a.source_url,
        filename=a.filename,
        mime=a.mime,
        size=a.size,
        state=a.state,
        sha256=a.sha256,
        meta=a.meta,
        url=url,
    ).model_dump()


def _serialize_state(st: ItemState | None) -> dict | None:
    if st is None:
        return None
    return ItemStateSummary(
        status=st.status,
        rating=st.rating,
        favorited_at=st.favorited_at,
        lead_at=st.lead_at,
        note=st.note,
        tags=list(st.tags or []),
        marked_at=st.marked_at,
        progress=st.progress,
        extra=st.extra,
    ).model_dump()


def _serialize_content_base(item: ContentItem, *, detail: bool = False) -> dict:
    """只读取 ContentItem 标量列构造基础响应字典，避免触发 assets(含 bytea) / state 关系懒加载"""
    scalars = {
        "id": item.id,
        "source_id": item.source_id,
        "capture_id": item.capture_id,
        "kind": item.kind,
        "title": item.title,
        "external_id": item.external_id,
        "url": item.url,
        "author": item.author,
        "pipeline_status": item.pipeline_status,
        "published_at": item.published_at,
        "collected_at": item.collected_at,
        "created_at": item.created_at,
        "updated_at": item.updated_at,
    }
    if detail:
        scalars.update(
            {
                "raw_data": item.raw_data,
                "body": item.body,
                "analysis_result": item.analysis_result,
                "title_hash": item.title_hash,
            }
        )
        return ContentDetailResponse(**scalars).model_dump(exclude={"assets", "state"})
    return ContentResponse(**scalars).model_dump(exclude={"assets", "state"})


def _batch_load_latest_judgments(db: Session, item_ids: list[str]) -> dict[str, dict]:
    """批量加载每个条目最新一条有效的 `judged` 事件（已合并 amend、剔除 retract）"""
    if not item_ids:
        return {}
    rows = (
        db.query(ItemEvent)
        .filter(
            ItemEvent.content_id.in_(item_ids),
            ItemEvent.type.in_(["judged", "amend", "retract"]),
        )
        .all()
    )
    if not rows:
        return {}
    by_content: dict[str, list[ItemEvent]] = {}
    for r in rows:
        by_content.setdefault(r.content_id, []).append(r)

    result: dict[str, dict] = {}
    for cid, evs in by_content.items():
        judged_evs = [e for e in resolve_effective_events(evs) if e.type == "judged"]
        if not judged_evs:
            continue
        latest = max(
            judged_evs,
            key=lambda e: (e.at or datetime.min, e.created_at or datetime.min),
        )
        meta = latest.meta if isinstance(latest.meta, dict) else {}
        result[cid] = {
            "id": latest.id,
            "text": latest.text,
            "verdict": meta.get("verdict"),
            "tracking_line": meta.get("tracking_line"),
            "ref": meta.get("ref"),
            "origin": latest.origin,
            "at": latest.at.isoformat() if latest.at else None,
        }
    return result


def _extract_summary_fields(item: ContentItem) -> dict:
    result = {"summary_text": None, "tags": None, "sentiment": None}
    if item.analysis_result:
        parsed = item.analysis_result if isinstance(item.analysis_result, dict) else None
        if parsed is not None:
            summary = parsed.get("summary") or parsed.get("content", "")
            result["summary_text"] = summary[:200] if summary else None
            result["tags"] = parsed.get("tags")
            result["sentiment"] = parsed.get("sentiment")
        else:
            result["summary_text"] = str(item.analysis_result)[:200]

    if not result["summary_text"] and item.body:
        plain_body = re.sub(r"<[^>]+>", "", item.body).strip()
        if plain_body:
            result["summary_text"] = plain_body[:200]

    if not result["summary_text"] and item.raw_data:
        raw = item.raw_data if isinstance(item.raw_data, dict) else None
        if isinstance(raw, dict):
            fallback = raw.get("summary") or raw.get("description") or raw.get("overview") or ""
            if not fallback:
                raw_content = raw.get("content")
                if isinstance(raw_content, list) and raw_content:
                    first = raw_content[0]
                    fallback = first.get("value", "") if isinstance(first, dict) else str(first)
            fallback = re.sub(r"<[^>]+>", "", str(fallback)).strip()
            result["summary_text"] = fallback[:200] if fallback else None
    return result


def _estimate_reading_time(item: ContentItem) -> int | None:
    text = item.body or ""
    if not text:
        return None
    plain = re.sub(r"<[^>]+>", "", text).strip()
    if not plain:
        return None
    chinese_chars = len(re.findall(r"[\u4e00-\u9fff]", plain))
    non_chinese = re.sub(r"[\u4e00-\u9fff]", " ", plain)
    english_words = len(non_chinese.split())
    minutes = chinese_chars / 300 + english_words / 200
    return max(1, round(minutes))


# ── 同源封面代理 ──────────────────────────────────────────────
# 收藏的视频封面多来自 i.ytimg.com（Google），国内浏览器/手机常直连失败，前端 onerror 隐藏后卡片空白。
# 后端容器可直连这些主机，故把远程封面经后端同源转发：浏览器只跟本站通信，与设备网络无关。
# 仅允许已知缩略图主机（防 SSRF），token 为 urlsafe_b64(源 URL)。
_THUMB_ALLOWED_HOSTS = ("ytimg.com", "youtube.com", "youtube-nocookie.com", "ggpht.com", "googleusercontent.com")
_THUMB_MAX_BYTES = 5 * 1024 * 1024
_THUMB_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]+$")


def _thumb_host_allowed(url: str) -> bool:
    try:
        parsed = urlparse(url)
    except Exception:
        return False
    host = (parsed.hostname or "").lower()
    return parsed.scheme == "https" and any(
        host == h or host.endswith("." + h) for h in _THUMB_ALLOWED_HOSTS
    )


def _thumb_proxy_url(remote: str) -> str:
    """把远程封面 URL 包装成同源代理路径 `/api/content/thumb/<token>`。"""
    token = base64.urlsafe_b64encode(remote.encode()).decode().rstrip("=")
    return f"/api/content/thumb/{token}"


@router.get("/thumb/{token}")
async def get_thumb(token: str):
    """同源转发已允许主机的缩略图（GET，无状态，供 <img> 直接引用）。"""
    if not _THUMB_TOKEN_RE.match(token):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="bad token")
    try:
        url = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4)).decode("utf-8")
    except Exception:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="bad token")
    if not _thumb_host_allowed(url):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="host not allowed")
    try:
        async with httpx.AsyncClient(timeout=15, follow_redirects=True) as client:
            upstream = await client.get(url, headers={"User-Agent": "Mozilla/5.0"})
    except httpx.HTTPError as e:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=f"upstream error: {e}")
    if upstream.status_code != 200:
        raise HTTPException(status_code=upstream.status_code, detail="upstream not ok")
    ctype = (upstream.headers.get("content-type") or "").lower()
    if not ctype.startswith("image/"):
        ctype = "image/jpeg"
    body = upstream.content
    if len(body) > _THUMB_MAX_BYTES:
        raise HTTPException(status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, detail="image too large")
    return Response(
        content=body,
        media_type=ctype,
        headers={"Cache-Control": "public, max-age=604800", "Accept-Ranges": "none"},
    )


def _derive_card_media_info(assets_list: list[dict], item: ContentItem) -> tuple[str, bool, str | None]:
    """根据资源列表计算卡片展示用的 `(content_type, has_thumbnail, cover_url)`"""
    mimes = [(a.get("mime") or "").lower() for a in assets_list]
    has_video = any(m.startswith("video/") for m in mimes)
    has_audio = any(m.startswith("audio/") for m in mimes)
    has_image = any(m.startswith("image/") for m in mimes)

    if has_video:
        ctype = "video"
    elif has_audio:
        ctype = "audio"
    elif has_image:
        ctype = "image"
    else:
        ctype = "text"

    cover_url = None
    for preferred_role in ("cover", "poster", "inline", "file", "primary", "enclosure", "attachment"):
        hit = next(
            (
                a
                for a in assets_list
                if a.get("role") == preferred_role
                and ((a.get("mime") or "").startswith("image/") or preferred_role in ("cover", "poster"))
                and a.get("url")
            ),
            None,
        )
        if hit:
            cover_url = hit["url"]
            break
    if not cover_url:
        any_img = next(
            (a for a in assets_list if (a.get("mime") or "").startswith("image/") and a.get("url")),
            None,
        )
        if any_img:
            cover_url = any_img["url"]
    if not cover_url and isinstance(item.raw_data, dict):
        cover_url = item.raw_data.get("cover_url") or item.raw_data.get("pic")
    if not cover_url and isinstance(item.raw_data, dict):
        # RSS 采集的 image 型 enclosure（如 RSSHub YouTube 的 i.ytimg.com 封面）
        for enc in item.raw_data.get("enclosures") or []:
            if isinstance(enc, dict) and (enc.get("type") or "").lower().startswith("image/") and enc.get("href"):
                cover_url = enc["href"]
                break

    # YouTube：enclosure 给的 maxresdefault 仅部分视频生成、多数 404，
    # 改用从视频 ID 派生、对所有视频必定存在的 hqdefault；其它来源的封面保留不动。
    yt = re.search(r"(?:youtube\.com/watch\?v=|youtube\.com/shorts/|youtu\.be/)([A-Za-z0-9_-]{11})", item.url or "")
    if yt and (not cover_url or "maxresdefault" in cover_url):
        cover_url = _thumb_proxy_url(f"https://i.ytimg.com/vi/{yt.group(1)}/hqdefault.jpg")

    return ctype, bool(cover_url), cover_url


def _batch_load_lightweight_assets(db: Session, item_ids: list[str]) -> dict[str, list[dict]]:
    """批量查询 Asset 元数据（显式排除 `Asset.data` 大字节列！）"""
    out: dict[str, list[dict]] = {iid: [] for iid in item_ids}
    if not item_ids:
        return out
    rows = (
        db.query(
            Asset.id,
            Asset.content_id,
            Asset.role,
            Asset.source_url,
            Asset.filename,
            Asset.mime,
            Asset.size,
            Asset.state,
            Asset.sha256,
            Asset.meta,
        )
        .filter(Asset.content_id.in_(item_ids))
        .order_by(Asset.created_at.asc())
        .all()
    )
    for r in rows:
        out.setdefault(r.content_id, []).append(_serialize_asset_row(r))
    return out


async def _defer_promotion_if_needed(db: Session, item: ContentItem, origin: str) -> ContentItem | None:
    """手动收藏 `promote_to=doc` 的条目时，同事务建 `doc` 骨架并异步投递晋升落地任务（D16, D35）"""
    if origin != "manual":
        return None
    doc = ensure_promotion_skeleton(db, item)
    if doc is None:
        return None
    db.commit()
    if doc.pipeline_status != PipelineItemStatus.READY.value:
        try:
            from app.tasks.procrastinate_app import async_defer
            from app.tasks.promotion_tasks import run_post_promotion

            await async_defer(run_post_promotion, doc_id=doc.id)
        except Exception as e:
            logger.warning(f"[promotion] async_defer fallback to sync for doc={doc.id}: {e}")
            from app.services.promotion import execute_promotion
            execute_promotion(db, doc.id)
    return doc


def _parse_iso_naive(val: str | None) -> datetime | None:
    if not val:
        return None
    try:
        return datetime.fromisoformat(val.replace("Z", "+00:00")).replace(tzinfo=None)
    except ValueError:
        return None


def _get_or_create_user_source(db: Session, source_type: str, default_name: str) -> SourceConfig:
    src = db.query(SourceConfig).filter(SourceConfig.source_type == source_type).first()
    if src:
        return src
    src = SourceConfig(
        id=uuid.uuid4().hex,
        name=default_name,
        source_type=source_type,
        schedule_enabled=False,
        schedule_mode="manual",
        is_active=True,
    )
    db.add(src)
    db.flush()
    return src


# ─── 影视与图书列表专用组装（挂在统一 GET /api/content 下） ──────────────────

def _list_film_items(
    db: Session,
    *,
    page: int,
    page_size: int,
    q: str | None,
    status: str | None,
    film_kind: str | None,
    genre: str | None,
    tag: str | None,
    year_from: int | None,
    year_to: int | None,
    in_emby: bool | None,
    min_rating: int | None,
    sort: str,
    order: str,
) -> dict:
    query = (
        db.query(ContentItem, ItemState)
        .outerjoin(ItemState, ItemState.content_id == ContentItem.id)
        .filter(IS_FILM)
    )

    if q:
        query = apply_search_filter(query, q, kinds=[ContentKind.FILM.value], hide_promoted_post=False)
    if status:
        wanted = [s.strip() for s in status.split(",") if s.strip() in WATCH_STATUSES]
        if wanted:
            non_unmarked = [s for s in wanted if s != "unmarked"]
            conds = []
            if non_unmarked:
                conds.append(ItemState.status.in_(non_unmarked))
            if "unmarked" in wanted:
                conds.append(or_(ItemState.content_id.is_(None), ItemState.status.is_(None), ItemState.status == "unmarked"))
            if conds:
                query = query.filter(or_(*conds))
    if film_kind in FILM_SUBKINDS:
        query = query.filter(ContentItem.raw_data["kind"].astext == film_kind)
    if genre:
        query = query.filter(ContentItem.raw_data["genres"].contains([genre]))
    if tag:
        query = query.filter(ItemState.tags.any(tag))
    if year_from is not None:
        query = query.filter(ContentItem.raw_data["year"].astext.cast(sa.Integer) >= year_from)
    if year_to is not None:
        query = query.filter(ContentItem.raw_data["year"].astext.cast(sa.Integer) <= year_to)
    if in_emby is True:
        query = query.filter(ContentItem.raw_data["emby"]["in_library"].astext == "true")
    elif in_emby is False:
        query = query.filter(
            or_(
                ContentItem.raw_data["emby"]["in_library"].astext.is_(None),
                ContentItem.raw_data["emby"]["in_library"].astext != "true",
            )
        )
    if min_rating is not None:
        query = query.filter(ItemState.rating >= min_rating)

    total = query.count()

    sort_map = {
        "updated_at": func.coalesce(ItemState.marked_at, ContentItem.updated_at),
        "year": ContentItem.raw_data["year"].astext.cast(sa.Integer),
        "title": ContentItem.title,
        "my_rating": ItemState.rating,
        "last_played": ContentItem.raw_data["emby"]["last_played_at"].astext,
        "community_rating": ContentItem.raw_data["community_rating"].astext.cast(sa.Float),
        "created_at": ContentItem.created_at,
    }
    col = sort_map.get(sort, sort_map["updated_at"])
    expr = desc(col).nulls_last() if order != "asc" else asc(col).nulls_last()
    dropped_last = sa.case((ItemState.status == "dropped", 1), else_=0)
    rows = (
        query.order_by(dropped_last, expr, ContentItem.title.asc())
        .offset((page - 1) * page_size)
        .limit(page_size)
        .all()
    )

    cids = [c.id for c, _ in rows]
    events_map: dict[str, list[ItemEvent]] = {cid: [] for cid in cids}
    poster_map: dict[str, str] = {}
    if cids:
        for ev in (
            db.query(ItemEvent)
            .filter(
                ItemEvent.content_id.in_(cids),
                ItemEvent.type.in_(["watched", "amend", "retract"]),
            )
            .all()
        ):
            events_map.setdefault(ev.content_id, []).append(ev)
        for aid, cid in (
            db.query(Asset.id, Asset.content_id)
            .filter(Asset.content_id.in_(cids), Asset.role == "poster", Asset.state == "landed")
            .all()
        ):
            poster_map[cid] = aid

    emby_conn = get_emby_connection(db)
    data = [
        serialize_film(
            c,
            state=st,
            events=events_map.get(c.id, []),
            poster_asset_id=poster_map.get(c.id),
            brief=True,
            emby_conn=emby_conn,
        )
        for c, st in rows
    ]
    return {
        "code": 0,
        "data": data,
        "total": total,
        "page": page,
        "page_size": page_size,
        "message": "ok",
    }


def _list_book_items(
    db: Session,
    *,
    page: int,
    page_size: int,
    q: str | None,
    source: str | None,
    author: str | None,
    category: str | None,
    status: str | None,
    sort_by: str,
    sort_order: str,
) -> dict:
    retract_ev = aliased(ItemEvent)
    ann_count_sq = (
        db.query(
            ItemEvent.content_id.label("content_id"),
            func.count(ItemEvent.id).label("ann_count"),
        )
        .filter(
            ItemEvent.type.in_(["highlight", "note"]),
            ~exists().where(
                and_(
                    retract_ev.target_id == ItemEvent.id,
                    retract_ev.type == "retract",
                )
            ),
        )
        .group_by(ItemEvent.content_id)
        .subquery()
    )

    query = (
        db.query(ContentItem, ItemState, ann_count_sq.c.ann_count)
        .outerjoin(ItemState, ItemState.content_id == ContentItem.id)
        .outerjoin(ann_count_sq, ann_count_sq.c.content_id == ContentItem.id)
        .filter(ContentItem.kind == ContentKind.BOOK.value)
    )

    if q:
        query = apply_search_filter(query, q, kinds=[ContentKind.BOOK.value], hide_promoted_post=False)
    if source:
        query = query.filter(ContentItem.raw_data["source"].astext == source)
    if author:
        query = query.filter(ContentItem.author == author)
    if category:
        query = query.filter(ContentItem.raw_data["subjects"].contains([category]))
    if status:
        wanted = [s.strip() for s in status.split(",") if s.strip() in BOOK_READ_STATUSES]
        if wanted:
            query = query.filter(ItemState.status.in_(wanted))

    total = query.count()

    sort_map = {
        "title": ContentItem.title,
        "created_at": ContentItem.created_at,
        "annotation_count": ann_count_sq.c.ann_count,
    }
    if sort_by == "updated_at":
        sort_col = func.coalesce(ItemState.updated_at, ContentItem.updated_at, ContentItem.created_at)
    else:
        sort_col = sort_map.get(sort_by, ContentItem.created_at)
    order_expr = desc(sort_col).nulls_last() if sort_order != "asc" else asc(sort_col).nulls_last()

    rows = query.order_by(order_expr, ContentItem.id.desc()).offset((page - 1) * page_size).limit(page_size).all()
    cids = [c.id for c, _, _ in rows]
    assets_map = _batch_load_lightweight_assets(db, cids)

    data = []
    for content, st, ann_count in rows:
        raw = content.raw_data if isinstance(content.raw_data, dict) else {}
        item_assets = assets_map.get(content.id, [])
        _, _, cover_url = _derive_card_media_info(item_assets, content)
        pos_extra = (st.extra or {}).get("position") if (st and isinstance(st.extra, dict)) else {}
        section_title = pos_extra.get("section_title") if isinstance(pos_extra, dict) else None

        data.append(
            {
                "id": content.id,
                "content_id": content.id,
                "kind": content.kind,
                "title": content.title,
                "author": content.author,
                "format": raw.get("format", "epub"),
                "file_size": raw.get("file_size"),
                "cover_url": cover_url,
                "subjects": raw.get("subjects") or [],
                "progress": float(st.progress or 0) if st else float(raw.get("reading_progress") or 0),
                "status": st.status if st else None,
                "section_title": section_title,
                "last_read_at": st.updated_at.isoformat() if (st and st.updated_at) else None,
                "created_at": content.created_at.isoformat() if content.created_at else None,
                "source": raw.get("source"),
                "external_id": content.external_id,
                "annotation_count": int(ann_count or 0),
                "is_favorited": bool(st and st.favorited_at is not None),
                "state": _serialize_state(st),
                "assets": item_assets,
            }
        )

    return {
        "code": 0,
        "data": data,
        "total": total,
        "page": page,
        "page_size": page_size,
        "message": "ok",
    }


# ─── 通用列表 / 分面 / 统计 / 事件流 / 检索 ──────────────────────────────────

SORT_COLUMNS = {
    "collected_at": ContentItem.collected_at,
    "published_at": ContentItem.published_at,
    "updated_at": ContentItem.updated_at,
    "title": ContentItem.title,
    "favorited_at": ItemState.favorited_at,
    "marked_at": ItemState.marked_at,
}


@router.get("")
def list_content(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=500),
    kind: str | None = Query(None, description="领域过滤，逗号分隔；不传默认为通用信息流 FEED_SCOPE；all=全领域"),
    source_id: str | None = Query(None),
    pipeline_status: str | None = Query(None, description="流水线状态: pending/processing/ready/analyzed/failed"),
    status: str | None = Query(None, description="兼容过滤: 流水线状态或条目表态 status"),
    state_status: str | None = Query(None, description="按 item_states.status 过滤"),
    has_video: bool | None = Query(None),
    has_audio: bool | None = Query(None),
    has_image: bool | None = Query(None),
    promoted_or_doc: bool | None = Query(None, description="仅匹配 doc 条目或已晋升为 doc 的源条目"),
    q: str | None = Query(None, max_length=200),
    search: str | None = Query(None, max_length=200),
    is_favorited: bool | None = Query(None),
    is_lead: bool | None = Query(None),
    is_unread: bool | None = Query(None),
    date_from: str | None = Query(None),
    date_to: str | None = Query(None),
    date_field: str | None = Query(None),
    favorited_from: str | None = Query(None),
    favorited_to: str | None = Query(None),
    tag: str | None = Query(None),
    hide_duplicates: bool = Query(True),
    duplicates_only: bool = Query(False),
    # 影视与图书领域扩展筛选参数
    film_kind: str | None = Query(None, description="影视子类型: movie / series"),
    genre: str | None = Query(None),
    year_from: int | None = Query(None),
    year_to: int | None = Query(None),
    in_emby: bool | None = Query(None),
    min_rating: int | None = Query(None, ge=1, le=10),
    source: str | None = Query(None, description="图书平台标识"),
    author: str | None = Query(None),
    category: str | None = Query(None),
    sort: str | None = Query(None),
    order: str | None = Query(None),
    sort_by: str | None = Query(None),
    sort_order: str | None = Query(None),
    cursor_id: str | None = Query(None),
    db: Session = Depends(get_db),
):
    """统一分页查询条目列表（按 `kind` 分发视图适配器，底层共享一张表与检索规则）"""
    kw = (q if q is not None else search) or None

    if kind == ContentKind.FILM.value:
        return _list_film_items(
            db,
            page=page,
            page_size=page_size,
            q=kw,
            status=state_status or status,
            film_kind=film_kind,
            genre=genre,
            tag=tag,
            year_from=year_from,
            year_to=year_to,
            in_emby=in_emby,
            min_rating=min_rating,
            sort=sort or sort_by or "updated_at",
            order=order or sort_order or "desc",
        )

    if kind == ContentKind.BOOK.value:
        return _list_book_items(
            db,
            page=page,
            page_size=page_size,
            q=kw,
            source=source,
            author=author,
            category=category,
            status=state_status or status,
            sort_by=sort_by or sort or "updated_at",
            sort_order=sort_order or order or "desc",
        )

    query = db.query(ContentItem).outerjoin(ItemState, ItemState.content_id == ContentItem.id)

    selected_kinds: list[str] | None = None
    if kind and kind != "all":
        selected_kinds = [k.strip() for k in kind.split(",") if k.strip() in KIND_SPECS]
        if selected_kinds:
            query = query.filter(ContentItem.kind.in_(selected_kinds))
        else:
            query = query.filter(sa.false())
    elif kind is None:
        # 收藏筛选跨信息流与晋升后的 doc 时若未传 kind，保持 FEED_SCOPE；前端收藏页可传 kind=all 或 post,doc,note,brief
        query = query.filter(FEED_SCOPE)
        selected_kinds = list(in_feed_kinds())

    if source_id:
        ids = [s.strip() for s in source_id.split(",") if s.strip()]
        if len(ids) == 1:
            query = query.filter(ContentItem.source_id == ids[0])
        elif ids:
            query = query.filter(ContentItem.source_id.in_(ids))

    eff_pstatus = pipeline_status or (status if status in _PIPELINE_STATUS_SET else None)
    eff_sstatus = state_status or (status if status and status not in _PIPELINE_STATUS_SET else None)
    if eff_pstatus:
        query = query.filter(ContentItem.pipeline_status == eff_pstatus)
    if eff_sstatus:
        query = query.filter(ItemState.status == eff_sstatus)

    def _asset_mime_filter(prefix: str, flag: bool):
        cond = exists().where(
            and_(Asset.content_id == ContentItem.id, Asset.mime.ilike(f"{prefix}%"))
        )
        return cond if flag else ~cond

    if has_video is not None:
        query = query.filter(_asset_mime_filter("video/", has_video))
    if has_audio is not None:
        query = query.filter(_asset_mime_filter("audio/", has_audio))
    if has_image is not None:
        query = query.filter(_asset_mime_filter("image/", has_image))
    if promoted_or_doc:
        p_doc = aliased(ContentItem)
        has_promoted = exists().where(
            and_(
                ItemLink.to_id == ContentItem.id,
                ItemLink.rel == "derived_from",
                p_doc.id == ItemLink.from_id,
                p_doc.kind == ContentKind.DOC.value,
            )
        )
        query = query.filter(or_(ContentItem.kind == ContentKind.DOC.value, has_promoted))

    if kw:
        query = apply_search_filter(
            query,
            kw,
            kinds=selected_kinds,
            hide_promoted_post=(selected_kinds != [ContentKind.POST.value] and not is_favorited),
        )

    if is_favorited is not None:
        if is_favorited:
            query = query.filter(ItemState.favorited_at.isnot(None))
        else:
            query = query.filter(or_(ItemState.content_id.is_(None), ItemState.favorited_at.is_(None)))

    if is_lead is not None:
        if is_lead:
            query = query.filter(ItemState.lead_at.isnot(None))
        else:
            query = query.filter(or_(ItemState.content_id.is_(None), ItemState.lead_at.is_(None)))

    if is_unread is not None:
        r_kinds = readable_kinds()
        if is_unread:
            query = query.filter(
                ContentItem.kind.in_(r_kinds),
                or_(ItemState.content_id.is_(None), ItemState.status.is_(None), ItemState.status != "read"),
            )
        else:
            query = query.filter(or_(~ContentItem.kind.in_(r_kinds), ItemState.status == "read"))

    eff_sort_by = sort_by or sort
    eff_sort_order = sort_order or order
    _date_col_map = {"published_at": ContentItem.published_at, "collected_at": ContentItem.collected_at}
    _date_column = _date_col_map.get(date_field or eff_sort_by or "collected_at", ContentItem.collected_at)

    if date_from:
        dt = _parse_iso_naive(date_from)
        if dt:
            query = query.filter(_date_column >= dt)
    if date_to:
        dt = _parse_iso_naive(date_to)
        if dt:
            query = query.filter(_date_column <= dt.replace(hour=23, minute=59, second=59))

    if favorited_from:
        dt = _parse_iso_naive(favorited_from)
        if dt:
            query = query.filter(ItemState.favorited_at >= dt)
    if favorited_to:
        dt = _parse_iso_naive(favorited_to)
        if dt:
            query = query.filter(ItemState.favorited_at <= dt.replace(hour=23, minute=59, second=59))

    if tag:
        query = query.filter(
            or_(
                ContentItem.analysis_result["tags"].contains([tag]),
                ItemState.tags.any(tag),
            )
        )

    if duplicates_only:
        query = query.filter(is_duplicate_clause())
    elif hide_duplicates:
        query = query.filter(is_not_duplicate_clause())

    col = SORT_COLUMNS.get(eff_sort_by or "", ContentItem.collected_at)
    order_expr = col.asc().nulls_last() if eff_sort_order == "asc" else col.desc().nulls_last()

    total = query.count()

    if cursor_id:
        cursor_row = (
            db.query(col, ContentItem.id)
            .select_from(ContentItem)
            .outerjoin(ItemState, ItemState.content_id == ContentItem.id)
            .filter(ContentItem.id == cursor_id)
            .first()
        )
        if cursor_row:
            cursor_val, cid = cursor_row
            if cursor_val is not None:
                if eff_sort_order == "asc":
                    query = query.filter(or_(col > cursor_val, and_(col == cursor_val, ContentItem.id < cid)))
                else:
                    query = query.filter(or_(col < cursor_val, and_(col == cursor_val, ContentItem.id < cid)))
            else:
                query = query.filter(col.is_(None), ContentItem.id < cid)
        items = query.order_by(order_expr, ContentItem.id.desc()).limit(page_size).all()
    else:
        items = (
            query.order_by(order_expr, ContentItem.id.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
            .all()
        )

    item_ids = [it.id for it in items]
    source_ids = list({it.source_id for it in items if it.source_id})
    source_map = (
        dict(db.query(SourceConfig.id, SourceConfig.name).filter(SourceConfig.id.in_(source_ids)).all())
        if source_ids
        else {}
    )
    state_map = (
        {s.content_id: s for s in db.query(ItemState).filter(ItemState.content_id.in_(item_ids)).all()}
        if item_ids
        else {}
    )
    assets_map = _batch_load_lightweight_assets(db, item_ids)
    judgments_map = _batch_load_latest_judgments(db, item_ids)

    # 批量查 post -> doc 晋升映射
    promoted_map: dict[str, str] = {}
    if item_ids:
        doc_alias = aliased(ContentItem)
        for src_id, doc_id in (
            db.query(ItemLink.to_id, ItemLink.from_id)
            .join(doc_alias, doc_alias.id == ItemLink.from_id)
            .filter(
                ItemLink.to_id.in_(item_ids),
                ItemLink.rel == "derived_from",
                doc_alias.kind == ContentKind.DOC.value,
            )
            .all()
        ):
            promoted_map[src_id] = doc_id

    # 批量查重复项计数与来源
    dup_count_map: dict[str, int] = {}
    dup_sources_map: dict[str, list] = {}
    if item_ids:
        dup_rows = (
            db.query(ItemLink.to_id, func.count(ItemLink.from_id))
            .filter(ItemLink.to_id.in_(item_ids), ItemLink.rel == "duplicate_of")
            .group_by(ItemLink.to_id)
            .all()
        )
        dup_count_map = {r[0]: r[1] for r in dup_rows}
        if dup_count_map:
            dup_item = aliased(ContentItem)
            dup_source_rows = (
                db.query(ItemLink.to_id, SourceConfig.id, SourceConfig.name)
                .join(dup_item, dup_item.id == ItemLink.from_id)
                .join(SourceConfig, dup_item.source_id == SourceConfig.id)
                .filter(ItemLink.to_id.in_(list(dup_count_map.keys())), ItemLink.rel == "duplicate_of")
                .all()
            )
            for orig_id, sid, sname in dup_source_rows:
                lst = dup_sources_map.setdefault(orig_id, [])
                if not any(x["source_id"] == sid for x in lst):
                    lst.append({"source_id": sid, "source_name": sname})

    result_list = []
    for item in items:
        st = state_map.get(item.id)
        item_assets = assets_map.get(item.id, [])
        ctype, has_thumb, cover_url = _derive_card_media_info(item_assets, item)

        data = _serialize_content_base(item)
        data["source_name"] = source_map.get(item.source_id)
        data["state"] = _serialize_state(st)
        data["is_favorited"] = bool(st and st.favorited_at is not None)
        data["favorited_at"] = st.favorited_at.isoformat() if (st and st.favorited_at) else None
        data["is_lead"] = bool(st and st.lead_at is not None)
        data["lead_at"] = st.lead_at.isoformat() if (st and st.lead_at) else None
        data["is_unread"] = is_readable_kind(item.kind) and not bool(st and st.status == "read")
        data["user_note"] = st.note if st else None
        data["promoted_doc_id"] = promoted_map.get(item.id)
        data["latest_judgment"] = judgments_map.get(item.id)
        if item.kind in (ContentKind.NOTE.value, ContentKind.BRIEF.value):
            data["body"] = item.body  # 备忘与简报允许在列表/时间流直接渲染全文
        data.update(_extract_summary_fields(item))
        if st and st.tags:
            merged_tags = list(dict.fromkeys([*(data.get("tags") or []), *st.tags]))
            data["tags"] = merged_tags
        data["assets"] = item_assets
        data["content_type"] = ctype
        data["has_thumbnail"] = has_thumb
        data["cover_url"] = cover_url
        data["reading_time_min"] = _estimate_reading_time(item)
        if ctype == "audio" and isinstance(item.raw_data, dict):
            data["audio_duration"] = (item.raw_data.get("itunes") or {}).get("duration")
        data["duplicate_count"] = dup_count_map.get(item.id, 0)
        data["duplicate_sources"] = dup_sources_map.get(item.id, [])
        result_list.append(data)

    return {
        "code": 0,
        "data": result_list,
        "total": total,
        "page": page,
        "page_size": page_size,
        "message": "ok",
    }


@router.get("/facets")
def get_content_facets(
    kind: str | None = Query(None, description="按 kind 返回筛选维度与状态计数"),
    db: Session = Depends(get_db),
):
    """通用领域分面与统计接口（替代各领域私有的 `/stats` / `/filters`）"""
    if kind == ContentKind.FILM.value:
        rows = (
            db.query(ContentItem, ItemState)
            .outerjoin(ItemState, ItemState.content_id == ContentItem.id)
            .filter(IS_FILM)
            .all()
        )
        by_status = {s: 0 for s in WATCH_STATUSES}
        by_kind = {k: 0 for k in FILM_SUBKINDS}
        in_emby = unenriched = partial = enrich_failed = douban_missing = 0
        genres: dict[str, int] = {}
        tags: dict[str, int] = {}
        years: set[int] = set()
        tmdb_configured = bool(get_tmdb_api_key(db))

        for content, st in rows:
            st_status = (st.status if st and st.status else None) or "unmarked"
            by_status[st_status] = by_status.get(st_status, 0) + 1
            for t in (st.tags if st and st.tags else []):
                tags[t] = tags.get(t, 0) + 1
            raw = content.raw_data if isinstance(content.raw_data, dict) else {}
            sub_k = raw.get("kind") or "movie"
            by_kind[sub_k] = by_kind.get(sub_k, 0) + 1
            if (raw.get("emby") or {}).get("in_library"):
                in_emby += 1
            for g in raw.get("genres") or []:
                genres[g] = genres.get(g, 0) + 1
            if raw.get("year"):
                years.add(int(raw["year"]))
            if not (raw.get("provider_ids") or {}).get("douban"):
                douban_missing += 1
            es = enrichment_state(raw, tmdb_configured)
            if es == "failed":
                enrich_failed += 1
            elif es == "skeleton":
                unenriched += 1
            elif es == "partial":
                partial += 1
                if tmdb_configured:
                    unenriched += 1

        return {
            "code": 0,
            "data": {
                "total": len(rows),
                "by_status": by_status,
                "by_kind": by_kind,
                "in_emby": in_emby,
                "genres": [g for g, _ in sorted(genres.items(), key=lambda kv: (-kv[1], kv[0]))],
                "tags": [t for t, _ in sorted(tags.items(), key=lambda kv: (-kv[1], kv[0]))],
                "years": sorted(years, reverse=True),
                "unenriched": unenriched,
                "douban_missing": douban_missing,
                "partial": partial,
                "enrich_failed": enrich_failed,
                "tmdb_configured": tmdb_configured,
                "emby_configured": get_emby_connection(db) is not None,
            },
            "message": "ok",
        }

    if kind == ContentKind.BOOK.value:
        rows = (
            db.query(ContentItem.author, ContentItem.raw_data, ItemState.status)
            .outerjoin(ItemState, ItemState.content_id == ContentItem.id)
            .filter(ContentItem.kind == ContentKind.BOOK.value)
            .all()
        )
        authors: set[str] = set()
        categories: set[str] = set()
        sources: set[str] = set()
        by_status = {s: 0 for s in BOOK_READ_STATUSES}
        for author_val, raw_data, st_val in rows:
            if author_val:
                authors.add(author_val)
            if st_val in by_status:
                by_status[st_val] += 1
            raw = raw_data if isinstance(raw_data, dict) else {}
            for s in raw.get("subjects") or []:
                if s:
                    categories.add(s)
            if raw.get("source"):
                sources.add(raw["source"])

        retract_ev = aliased(ItemEvent)
        total_annotations = (
            db.query(func.count(ItemEvent.id))
            .join(ContentItem, ContentItem.id == ItemEvent.content_id)
            .filter(
                ContentItem.kind == ContentKind.BOOK.value,
                ItemEvent.type.in_(["highlight", "note"]),
                ~exists().where(
                    and_(retract_ev.target_id == ItemEvent.id, retract_ev.type == "retract")
                ),
            )
            .scalar()
            or 0
        )
        return {
            "code": 0,
            "data": {
                "total_books": len(rows),
                "by_status": by_status,
                "total_annotations": total_annotations,
                "authors": sorted(authors),
                "categories": sorted(categories),
                "sources": sorted(sources),
            },
            "message": "ok",
        }

    kind_counts = dict(
        db.query(ContentItem.kind, func.count(ContentItem.id))
        .filter(is_not_duplicate_clause())
        .group_by(ContentItem.kind)
        .all()
    )
    return {
        "code": 0,
        "data": {
            "by_kind": {k: kind_counts.get(k, 0) for k in KIND_SPECS},
            "kinds": [
                {"kind": k, "label": s.label, "in_feed": s.in_feed, "state_vocab": list(s.state_vocab)}
                for k, s in KIND_SPECS.items()
            ],
        },
        "message": "ok",
    }


@router.get("/stats")
def content_stats(db: Session = Depends(get_db)):
    """通用信息流统计（按 `pipeline_status` + `item_states` + `item_links`）"""
    today_start, today_end = get_local_day_boundaries()
    no_dup_feed = and_(is_not_duplicate_clause(), FEED_SCOPE)

    status_rows = (
        db.query(ContentItem.pipeline_status, func.count(ContentItem.id))
        .filter(no_dup_feed)
        .group_by(ContentItem.pipeline_status)
        .all()
    )
    status_counts = {r[0]: r[1] for r in status_rows}
    total_feed = sum(status_counts.values())

    today_count = (
        db.query(func.count(ContentItem.id))
        .filter(
            no_dup_feed,
            ContentItem.collected_at >= today_start,
            ContentItem.collected_at < today_end,
        )
        .scalar()
        or 0
    )

    r_kinds = readable_kinds()
    readable_feed_total = (
        db.query(func.count(ContentItem.id))
        .filter(no_dup_feed, ContentItem.kind.in_(r_kinds))
        .scalar()
        or 0
    )
    read_count = (
        db.query(func.count(ContentItem.id))
        .join(ItemState, ItemState.content_id == ContentItem.id)
        .filter(no_dup_feed, ContentItem.kind.in_(r_kinds), ItemState.status == "read")
        .scalar()
        or 0
    )
    unread_count = max(0, readable_feed_total - read_count)

    favorited_count = (
        db.query(func.count(ContentItem.id))
        .join(ItemState, ItemState.content_id == ContentItem.id)
        .filter(no_dup_feed, ItemState.favorited_at.isnot(None))
        .scalar()
        or 0
    )
    lead_count = (
        db.query(func.count(ContentItem.id))
        .join(ItemState, ItemState.content_id == ContentItem.id)
        .filter(no_dup_feed, ItemState.lead_at.isnot(None))
        .scalar()
        or 0
    )
    duplicate_count = (
        db.query(func.count(ItemLink.from_id))
        .filter(ItemLink.rel == "duplicate_of")
        .scalar()
        or 0
    )

    return {
        "code": 0,
        "data": {
            "total": total_feed,
            "today": today_count,
            "pending": status_counts.get("pending", 0),
            "processing": status_counts.get("processing", 0),
            "ready": status_counts.get("ready", 0),
            "analyzed": status_counts.get("analyzed", 0),
            "failed": status_counts.get("failed", 0),
            "unread": unread_count,
            "read": read_count,
            "favorited": favorited_count,
            "lead": lead_count,
            "duplicate": duplicate_count,
        },
        "message": "ok",
    }


@router.get("/events")
def list_events(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=200),
    content_id: str | None = Query(None),
    kind: str | None = Query(None),
    type: str | None = Query(None, description="事件类型，逗号分隔，如 highlight,note"),
    color: str | None = Query(None),
    q: str | None = Query(None),
    search: str | None = Query(None),
    group_by_location: bool = Query(False),
    sort_order: str = Query("desc"),
    db: Session = Depends(get_db),
):
    """通用事件流查询（折叠 `retract` 与 `amend`；支撑跨书标注流、单书标注列表与行为回看）"""
    retract_ev = aliased(ItemEvent)
    query = (
        db.query(ItemEvent, ContentItem)
        .join(ContentItem, ContentItem.id == ItemEvent.content_id)
        .filter(
            ~ItemEvent.type.in_(["amend", "retract"]),
            ~exists().where(
                and_(retract_ev.target_id == ItemEvent.id, retract_ev.type == "retract")
            ),
        )
    )

    if content_id:
        query = query.filter(ItemEvent.content_id == content_id)
    if kind:
        query = query.filter(ContentItem.kind == kind)
    if type:
        types = [t.strip() for t in type.split(",") if t.strip()]
        if types:
            query = query.filter(ItemEvent.type.in_(types))
    if color:
        query = query.filter(ItemEvent.meta["color"].astext == color)

    kw = (q if q is not None else search) or None
    if kw:
        like = f"%{escape_like(kw.strip())}%"
        query = query.filter(or_(ItemEvent.text.ilike(like), ItemEvent.note.ilike(like)))

    total = query.count()
    order_col = func.coalesce(ItemEvent.at, ItemEvent.created_at)
    order_expr = asc(order_col) if (sort_order == "asc" or group_by_location) else desc(order_col)

    if group_by_location:
        rows = query.order_by(order_expr, ItemEvent.id.asc()).all()
    else:
        rows = (
            query.order_by(order_expr, ItemEvent.id.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
            .all()
        )

    ev_ids = [ev.id for ev, _ in rows]
    cids = list({c.id for _, c in rows})
    assets_map = _batch_load_lightweight_assets(db, cids)

    # 批量加载针对这批事件的未撤销 amend
    amends_by_target: dict[str, list[ItemEvent]] = {}
    if ev_ids:
        amend_rows = (
            db.query(ItemEvent)
            .filter(
                ItemEvent.target_id.in_(ev_ids),
                ItemEvent.type == "amend",
                ~exists().where(
                    and_(retract_ev.target_id == ItemEvent.id, retract_ev.type == "retract")
                ),
            )
            .order_by(ItemEvent.created_at.asc(), ItemEvent.id.asc())
            .all()
        )
        for am in amend_rows:
            amends_by_target.setdefault(am.target_id, []).append(am)

    serialized = []
    for ev, content in rows:
        at_val = ev.at
        text_val = ev.text
        note_val = ev.note
        loc_val = ev.location
        meta = dict(ev.meta) if isinstance(ev.meta, dict) else {}
        updated_at = ev.created_at
        ev_type = ev.type

        for am in amends_by_target.get(ev.id, []):
            am_meta = am.meta if isinstance(am.meta, dict) else {}
            if am.at is not None or "at" in am_meta:
                at_val = am.at
            if am.text is not None or "text" in am_meta:
                text_val = am.text
            if am.note is not None or "note" in am_meta:
                note_val = am.note
            if am.location is not None or "location" in am_meta:
                loc_val = am.location
            if am_meta.get("type"):
                ev_type = str(am_meta["type"])
            for k, v in am_meta.items():
                if k not in ("at", "precision", "text", "note", "location", "type"):
                    meta[k] = v
            if am.created_at:
                updated_at = am.created_at

        _, _, cover_url = _derive_card_media_info(assets_map.get(content.id, []), content)
        serialized.append(
            {
                "id": ev.id,
                "content_id": content.id,
                "kind": content.kind,
                "item_title": content.title,
                "book_title": content.title,
                "book_author": content.author,
                "cover_url": cover_url,
                "type": ev_type,
                "origin": ev.origin,
                "at": at_val.isoformat() if at_val else None,
                "precision": ev.precision,
                "text": text_val,
                "selected_text": text_val,
                "note": note_val,
                "location": loc_val,
                "color": meta.get("color"),
                "cfi_range": meta.get("cfi_range"),
                "section_index": meta.get("section_index"),
                "meta": meta,
                "created_at": ev.created_at.isoformat() if ev.created_at else None,
                "updated_at": updated_at.isoformat() if updated_at else None,
            }
        )

    if group_by_location:
        groups: dict[Optional[str], list] = {}
        for item_d in serialized:
            groups.setdefault(item_d["location"], []).append(item_d)
        chapters = [
            {"chapter": chap, "count": len(anns), "annotations": anns}
            for chap, anns in groups.items()
            if chap is not None
        ]
        if None in groups:
            chapters.append({"chapter": None, "count": len(groups[None]), "annotations": groups[None]})
        return {"code": 0, "data": {"chapters": chapters, "total": len(serialized)}, "message": "ok"}

    return {
        "code": 0,
        "data": serialized,
        "total": total,
        "page": page,
        "page_size": page_size,
        "message": "ok",
    }


@router.get("/search")
def search_content_endpoint(
    q: str = Query(..., min_length=1, max_length=200),
    kind: str | None = Query(None, description="逗号分隔 kind"),
    source_id: str | None = Query(None),
    favorites_only: bool = Query(False),
    leads_only: bool = Query(False),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    db: Session = Depends(get_db),
):
    """统一全文检索接口（跨标题、正文、作者、原数据及事件文字）"""
    kinds = [k.strip() for k in kind.split(",") if k.strip()] if kind else None
    res = search_items(
        db,
        q,
        kinds=kinds,
        source_id=source_id,
        favorites_only=favorites_only,
        leads_only=leads_only,
        limit=page_size,
        offset=(page - 1) * page_size,
    )
    return {
        "code": 0,
        "data": res["items"],
        "total": res["total"],
        "page": page,
        "page_size": page_size,
        "message": "ok",
    }


# ─── 无通用对应的领域辅助端点（D27） ─────────────────────────────────────────

@router.get("/tmdb/search")
def search_tmdb_endpoint(
    q: str = Query(..., min_length=1),
    year: Optional[int] = Query(None),
    db: Session = Depends(get_db),
):
    api_key = get_tmdb_api_key(db)
    if not api_key:
        return error_response(400, "未配置 TMDb API Key，请在系统设置中填写")
    try:
        results = tmdb_search(api_key, q, year)
    except httpx.HTTPError as e:
        return error_response(502, f"TMDb 请求失败: {e}")
    for r in results:
        r["poster_url"] = f"{TMDB_IMAGE_BASE}/w185{r['poster_path']}" if r.get("poster_path") else None
    return {"code": 0, "data": results, "message": "ok"}


@router.post("/films")
def create_film_item(body: FilmCreateRequest, db: Session = Depends(get_db)):
    if not body.tmdb_id and not body.title:
        return error_response(400, "需要 tmdb_id 或 title")
    content, err = resolve_or_create_film(
        db, tmdb_id=body.tmdb_id, kind=body.kind, title=body.title, year=body.year
    )
    if err or not content:
        return error_response(400, err or "创建失败")

    mark_data = {
        k: v
        for k, v in body.model_dump().items()
        if k in ("status", "my_rating", "watched_at", "comment", "tags") and v is not None
    }
    if mark_data:
        errors = apply_film_mark(db, content, mark_data, origin="manual")
        if errors:
            db.rollback()
            return error_response(400, "; ".join(errors))
    db.commit()
    return {"code": 0, "data": _serialize_full_film(db, content), "message": "已添加"}


@router.post("/films/enrich-missing")
def enrich_missing_films(limit: int = Query(30, ge=1, le=200), db: Session = Depends(get_db)):
    if not get_tmdb_api_key(db):
        return error_response(400, "未配置 TMDb API Key，请在系统设置 · 影视资料库中填写")
    targets = find_unenriched(db, limit)
    results = []
    for content in targets:
        try:
            changed, reason = enrich_film(db, content)
        except Exception as e:  # noqa: BLE001
            db.rollback()
            changed, reason = False, str(e)
        if not changed:
            raw = dict(content.raw_data or {})
            raw["enrich_failed"] = reason
            content.raw_data = raw
            db.commit()
        results.append({"content_id": content.id, "title": content.title, "ok": changed, "reason": reason})
    remaining = len(find_unenriched(db, 1000))
    ok = sum(1 for r in results if r["ok"])
    return {
        "code": 0,
        "data": {"processed": len(results), "ok": ok, "remaining": remaining, "results": results},
        "message": f"补全 {ok}/{len(results)}，剩余 {remaining}",
    }


@router.post("/download-video")
async def download_video_as_file(body: VideoDownloadCreateRequest, db: Session = Depends(get_db)):
    """手动视频下载 —— 直接产出 `kind=file` 条目并经异步任务落地到 `assets`（DM §8.8, D22, D38）"""
    from app.services.promotion import execute_video_file_download
    from app.tasks.procrastinate_app import async_defer
    from app.tasks.promotion_tasks import run_video_file_download

    url = (body.url or "").strip()
    if not url:
        return error_response(400, "URL is required")

    source = (
        db.get(SourceConfig, body.source_id)
        if body.source_id
        else _get_or_create_user_source(db, SourceType.USER_FILE.value, "独立文件")
    )
    if not source:
        return error_response(404, "数据源不存在")

    ext_id = hashlib.md5(url.encode("utf-8")).hexdigest()
    content = (
        db.query(ContentItem)
        .filter(ContentItem.source_id == source.id, ContentItem.external_id == ext_id)
        .first()
    )
    if content is None:
        content = ContentItem(
            id=uuid.uuid4().hex,
            kind=ContentKind.FILE.value,
            source_id=source.id,
            title=body.title or f"视频文件: {url[:80]}",
            external_id=ext_id,
            url=url,
            pipeline_status=PipelineItemStatus.PROCESSING.value,
        )
        db.add(content)
        db.flush()

    register_referenced_asset(
        db,
        content.id,
        role="file",
        source_url=url,
        mime="video/mp4",
    )
    db.commit()

    try:
        await async_defer(run_video_file_download, content_id=content.id)
    except Exception as e:
        logger.warning(f"[video_download] async_defer fallback to sync for content={content.id}: {e}")
        execute_video_file_download(db, content.id)

    return {
        "code": 0,
        "data": {"content_id": content.id},
        "message": "视频下载任务已提交",
    }


# ─── 批量操作与提交 / 上传 ────────────────────────────────────────────────────

@router.post("/delete-all")
def delete_all_content(db: Session = Depends(get_db)):
    """删除全部信息流内容（仅限 FEED_SCOPE，级联清理并回收无引用 blob）"""
    feed_ids = [cid for (cid,) in db.query(ContentItem.id).filter(FEED_SCOPE).all()]
    if not feed_ids:
        return {"code": 0, "data": {"deleted": 0}, "message": "没有内容可删除"}
    deleted = delete_items_with_blobs(db, feed_ids)
    logger.info(f"Deleted all feed content: {deleted} items")
    return {"code": 0, "data": {"deleted": deleted}, "message": f"已删除全部 {deleted} 条内容"}


@router.post("/batch-delete")
def batch_delete(body: ContentBatchDelete, db: Session = Depends(get_db)):
    deleted = delete_items_with_blobs(db, body.ids)
    logger.info(f"Batch deleted {deleted} content items")
    return {"code": 0, "data": {"deleted": deleted}, "message": "ok"}


@router.post("/batch-mark")
async def batch_mark_items(body: BatchMarkRequest, db: Session = Depends(get_db)):
    """统一批量标记接口（既支持按 `ids` 批量设表态，也支持影视按 `items` 定位/创建并标记）"""
    if body.items is not None:
        results = []
        for entry in body.items:
            content, err = resolve_or_create_film(
                db,
                content_id=entry.get("content_id"),
                tmdb_id=str(entry["tmdb_id"]) if entry.get("tmdb_id") else None,
                kind=entry.get("kind"),
                title=entry.get("title"),
                year=int(entry["year"]) if entry.get("year") else None,
            )
            if err or not content:
                results.append({"ok": False, "error": err or "定位失败", "input": entry})
                continue
            errors = apply_film_mark(db, content, entry, origin=body.origin)
            if errors:
                db.rollback()
                results.append({"ok": False, "error": "; ".join(errors), "content_id": content.id})
                continue
            db.commit()
            st = db.get(ItemState, content.id)
            results.append(
                {
                    "ok": True,
                    "content_id": content.id,
                    "title": content.title,
                    "status": st.status if st else "unmarked",
                }
            )
        ok = sum(1 for r in results if r["ok"])
        return {"code": 0, "data": results, "message": f"已处理 {ok}/{len(results)}"}

    ids = body.ids or []
    items = db.query(ContentItem).filter(ContentItem.id.in_(ids)).all() if ids else []
    updated = 0
    promoted_docs: list[ContentItem] = []
    for item in items:
        changed = False
        if body.status is not None:
            if set_attitude(db, item, "status", body.status, origin=body.origin):
                changed = True
        if body.favorite is not None:
            if set_attitude(db, item, "favorite", body.favorite, origin=body.origin):
                changed = True
            if body.favorite and body.origin == "manual":
                doc = ensure_promotion_skeleton(db, item)
                if doc:
                    promoted_docs.append(doc)
        if body.lead is not None:
            if set_attitude(db, item, "lead", body.lead, origin=body.origin):
                changed = True
        if body.tags is not None:
            if set_attitude(db, item, "tags", body.tags, origin=body.origin):
                changed = True
        if changed:
            updated += 1
    db.commit()

    for doc in promoted_docs:
        if doc.pipeline_status != PipelineItemStatus.READY.value:
            try:
                from app.tasks.procrastinate_app import async_defer
                from app.tasks.promotion_tasks import run_post_promotion

                await async_defer(run_post_promotion, doc_id=doc.id)
            except Exception as e:
                logger.warning(f"[batch-mark] defer promotion failed for {doc.id}: {e}")

    return {"code": 0, "data": {"updated": updated}, "message": "ok"}


@router.post("/batch-read")
def batch_mark_read(body: ContentBatchDelete, db: Session = Depends(get_db)):
    items = db.query(ContentItem).filter(ContentItem.id.in_(body.ids)).all()
    updated = 0
    for item in items:
        kspec = get_kind_spec(item.kind)
        if kspec and "read" in kspec.state_vocab:
            if set_attitude(db, item, "status", "read", origin="manual") is not None:
                updated += 1
    db.commit()
    return {"code": 0, "data": {"updated": updated}, "message": "ok"}


@router.post("/batch-unfavorite")
def batch_unfavorite(body: ContentBatchDelete, db: Session = Depends(get_db)):
    items = db.query(ContentItem).filter(ContentItem.id.in_(body.ids)).all()
    updated = 0
    for item in items:
        if set_attitude(db, item, "favorite", False, origin="manual") is not None:
            updated += 1
    db.commit()
    return {"code": 0, "data": {"updated": updated}, "message": "ok"}


@router.post("/batch-favorite")
async def batch_toggle_favorite(body: ContentBatchDelete, db: Session = Depends(get_db)):
    items = db.query(ContentItem).filter(ContentItem.id.in_(body.ids)).all()
    updated = 0
    for item in items:
        if set_attitude(db, item, "favorite", True, origin="manual") is not None:
            updated += 1
        await _defer_promotion_if_needed(db, item, "manual")
    db.commit()
    return {"code": 0, "data": {"updated": updated}, "message": "ok"}


@router.post("/mark-all-read")
def mark_all_read(body: MarkAllReadRequest, db: Session = Depends(get_db)):
    query = (
        db.query(ContentItem)
        .outerjoin(ItemState, ItemState.content_id == ContentItem.id)
        .filter(
            FEED_SCOPE,
            ContentItem.kind.in_(readable_kinds()),
            is_not_duplicate_clause(),
            or_(ItemState.content_id.is_(None), ItemState.status.is_(None), ItemState.status != "read"),
        )
    )

    if body.source_id:
        ids = [s.strip() for s in body.source_id.split(",") if s.strip()]
        query = query.filter(ContentItem.source_id.in_(ids))
    p_st = body.pipeline_status or body.status
    if p_st:
        query = query.filter(ContentItem.pipeline_status == p_st)
    if body.has_video is not None:
        cond = exists().where(and_(Asset.content_id == ContentItem.id, Asset.mime.ilike("video/%")))
        query = query.filter(cond if body.has_video else ~cond)
    if body.has_audio is not None:
        cond = exists().where(and_(Asset.content_id == ContentItem.id, Asset.mime.ilike("audio/%")))
        query = query.filter(cond if body.has_audio else ~cond)
    if body.has_image is not None:
        cond = exists().where(and_(Asset.content_id == ContentItem.id, Asset.mime.ilike("image/%")))
        query = query.filter(cond if body.has_image else ~cond)
    if body.q:
        query = apply_search_filter(query, body.q, kinds=list(in_feed_kinds()), hide_promoted_post=False)
    if body.date_from:
        dt = _parse_iso_naive(body.date_from)
        if dt:
            query = query.filter(ContentItem.collected_at >= dt)
    if body.date_to:
        dt = _parse_iso_naive(body.date_to)
        if dt:
            query = query.filter(ContentItem.collected_at <= dt.replace(hour=23, minute=59, second=59))

    targets = query.all()
    updated = 0
    for item in targets:
        kspec = get_kind_spec(item.kind)
        if kspec and "read" in kspec.state_vocab:
            if set_attitude(db, item, "status", "read", origin="manual") is not None:
                updated += 1
    db.commit()
    return {"code": 0, "data": {"updated": updated}, "message": f"已标记 {updated} 条为已读"}


@router.post("/submit")
async def submit_content(body: ContentSubmit, db: Session = Depends(get_db)):
    """用户主动提交文本内容（默认产出 `note` 条目并初始化 `inbox` 状态）"""
    source = (
        db.get(SourceConfig, body.source_id)
        if body.source_id
        else _get_or_create_user_source(db, SourceType.USER_NOTE.value, "备忘")
    )
    if not source:
        return error_response(404, "数据源不存在")
    if get_source_category(source.source_type) != SourceCategory.USER:
        return error_response(400, "只能向用户数据类型的源提交内容")

    text_body = (body.content or "").strip()
    title = (body.title or "").strip()
    if not title:
        first_line = text_body.splitlines()[0].strip() if text_body else "无标题备忘"
        title = first_line[:80] or "无标题备忘"

    target_kind = body.kind if (body.kind and body.kind in KIND_SPECS) else ContentKind.NOTE.value
    hash_input = f"{title}:{text_body}:{utcnow().isoformat()}"
    external_id = hashlib.md5(hash_input.encode("utf-8")).hexdigest()

    content = ContentItem(
        id=uuid.uuid4().hex,
        kind=target_kind,
        source_id=source.id,
        title=title,
        external_id=external_id,
        url=body.url,
        raw_data={
            "title": title,
            "content": text_body,
            "url": body.url,
            "submitted_at": utcnow().isoformat(),
        },
        body=text_body or None,
        pipeline_status=PipelineItemStatus.READY.value,
    )
    db.add(content)
    db.flush()

    if target_kind == ContentKind.NOTE.value:
        set_attitude(db, content, "status", "inbox", origin="manual")

    db.commit()

    return {
        "code": 0,
        "data": ContentSubmitResponse(content_id=content.id).model_dump(),
        "message": "内容提交成功",
    }


@router.post("/upload")
async def upload_content(
    file: UploadFile = File(...),
    source_id: str = Form(None),
    title: str = Form(None),
    db: Session = Depends(get_db),
):
    """用户上传文件 —— 创建 `kind=file` 条目并经 `blob_store` 按 5MB 阈值分流落地到 `assets`"""
    if source_id:
        source = db.get(SourceConfig, source_id)
        if not source:
            return error_response(404, "数据源不存在")
    else:
        source = _get_or_create_user_source(db, SourceType.USER_FILE.value, "独立文件")

    filename = Path(file.filename or "unnamed").name
    file_bytes = await file.read()
    file_size = len(file_bytes)
    mime_type = mimetypes.guess_type(filename)[0] or file.content_type or "application/octet-stream"
    external_id = hashlib.md5(f"{filename}:{file_size}:{utcnow().isoformat()}".encode("utf-8")).hexdigest()

    content_id = uuid.uuid4().hex
    content = ContentItem(
        id=content_id,
        kind=ContentKind.FILE.value,
        source_id=source.id,
        title=title or filename,
        external_id=external_id,
        raw_data={
            "filename": filename,
            "file_size": file_size,
            "mime_type": mime_type,
        },
        pipeline_status=PipelineItemStatus.READY.value,
    )
    db.add(content)
    db.flush()

    asset = create_landed_asset(
        db,
        content_id,
        role="file",
        raw_bytes=file_bytes,
        mime=mime_type,
        filename=filename,
        meta={"file_size": file_size, "mime_type": mime_type},
    )
    db.commit()

    return {
        "code": 0,
        "data": {
            **ContentSubmitResponse(content_id=content_id).model_dump(),
            "asset_id": asset.id,
            "asset_url": f"/api/assets/{asset.id}",
        },
        "message": "文件上传成功",
    }


@router.post("/memo")
def create_memo(body: MemoCreateRequest, db: Session = Depends(get_db)):
    """站点备忘快速录入 —— 标题可空、正文必填、可带标签，落为 `kind=note` 且 `status=inbox`（goal/40-流程 §1.7）"""
    from app.services.library_export import export_library_item

    text_body = (body.content or "").strip()
    if not text_body:
        return error_response(400, "备忘正文不能为空")

    title = (body.title or "").strip()
    if not title:
        first_line = re.sub(r"^#+\s*", "", text_body.splitlines()[0].strip())
        title = first_line[:80] or "备忘"

    source = _get_or_create_user_source(db, SourceType.USER_NOTE.value, "备忘")
    now = utcnow()
    ext_id = f"memo:{hashlib.sha256(f'{title}:{text_body}:{now.isoformat()}'.encode('utf-8')).hexdigest()[:24]}"

    item = ContentItem(
        id=uuid.uuid4().hex,
        kind=ContentKind.NOTE.value,
        source_id=source.id,
        title=title,
        external_id=ext_id,
        url=(body.url or "").strip() or None,
        body=text_body,
        raw_data={"title": title, "content": text_body, "url": body.url, "submitted_at": now.isoformat()},
        published_at=now,
        collected_at=now,
        pipeline_status=PipelineItemStatus.READY.value,
    )
    db.add(item)
    db.flush()

    set_attitude(db, item, "status", "inbox", origin="manual")
    if body.tags:
        clean_tags = [t.strip() for t in body.tags if t and t.strip()]
        if clean_tags:
            set_attitude(db, item, "tags", clean_tags, origin="manual")
    if body.is_lead:
        set_attitude(db, item, "lead", True, origin="manual")

    db.commit()
    export_library_item(db, item)
    st = db.get(ItemState, item.id)
    return {
        "code": 0,
        "data": {
            "id": item.id,
            "content_id": item.id,
            "kind": item.kind,
            "title": item.title,
            "body": item.body,
            "status": st.status if st else "inbox",
            "tags": list(st.tags or []) if st else [],
            "is_lead": bool(st and st.lead_at is not None),
            "published_at": item.published_at.isoformat() if item.published_at else None,
        },
        "message": "备忘已记录",
    }


@router.post("/brief")
def deliver_brief(body: BriefCreateRequest, db: Session = Depends(get_db)):
    """the-one 认知产物（brief / 市场扫描）幂等投递接口 —— 落为 `kind=brief`（D17）"""
    title = (body.title or "").strip()
    text_body = (body.content or "").strip()
    if not title or not text_body:
        return error_response(400, "title 与 content 不能为空")

    source = _get_or_create_user_source(db, SourceType.SYSTEM_NOTIFICATION.value, "系统简报")
    now = utcnow()
    pub_dt = _parse_iso_naive(body.published_at) or now
    day_key = pub_dt.strftime("%Y-%m-%d")
    brief_hash = hashlib.sha256(f"{title}:{day_key}".encode("utf-8")).hexdigest()[:20]
    ext_id = (body.external_id or "").strip() or f"brief:{body.subtype or 'daily'}:{brief_hash}"

    existing = (
        db.query(ContentItem)
        .filter(ContentItem.source_id == source.id, ContentItem.external_id == ext_id)
        .first()
    )
    raw = {"subtype": body.subtype or "daily", "ref": body.ref, "delivered_at": now.isoformat()}
    if existing:
        existing.title = title
        existing.body = text_body
        existing.url = body.url
        existing.raw_data = raw
        existing.published_at = pub_dt
        existing.updated_at = now
        db.commit()
        return {"code": 0, "data": {"content_id": existing.id, "updated": True}, "message": "简报已更新"}

    item = ContentItem(
        id=uuid.uuid4().hex,
        kind=ContentKind.BRIEF.value,
        source_id=source.id,
        title=title,
        external_id=ext_id,
        url=body.url,
        body=text_body,
        raw_data=raw,
        published_at=pub_dt,
        collected_at=now,
        pipeline_status=PipelineItemStatus.READY.value,
    )
    db.add(item)
    db.commit()
    return {"code": 0, "data": {"content_id": item.id, "updated": False}, "message": "简报已投递"}


# ─── 单条内容详情、标记、事件更正与领域动作（参数路径在全部字面路径之后） ────

def _serialize_full_film(db: Session, content: ContentItem) -> dict:
    st = db.get(ItemState, content.id)
    events = db.query(ItemEvent).filter(ItemEvent.content_id == content.id).all()
    poster_row = (
        db.query(Asset.id)
        .filter(Asset.content_id == content.id, Asset.role == "poster", Asset.state == "landed")
        .first()
    )
    return serialize_film(
        content,
        state=st,
        events=events,
        poster_asset_id=poster_row[0] if poster_row else None,
        brief=False,
        emby_conn=get_emby_connection(db),
    )


@router.get("/{content_id}")
def get_content(content_id: str, db: Session = Depends(get_db)):
    """获取单条内容完整详情（通用响应 + 影视/图书专属展开）"""
    item = db.get(ContentItem, content_id)
    if not item:
        return error_response(404, "Content not found")

    if item.kind == ContentKind.FILM.value:
        film_data = _serialize_full_film(db, item)
        film_data["assets"] = _batch_load_lightweight_assets(db, [content_id]).get(content_id, [])
        film_data["state"] = _serialize_state(db.get(ItemState, content_id))
        return {"code": 0, "data": film_data, "message": "ok"}

    st = db.get(ItemState, content_id)
    item_assets = _batch_load_lightweight_assets(db, [content_id]).get(content_id, [])
    ctype, has_thumb, cover_url = _derive_card_media_info(item_assets, item)

    data = _serialize_content_base(item, detail=True)
    source = db.get(SourceConfig, item.source_id) if item.source_id else None
    data["source_name"] = source.name if source else None
    data["state"] = _serialize_state(st)
    data["is_favorited"] = bool(st and st.favorited_at is not None)
    data["favorited_at"] = st.favorited_at.isoformat() if (st and st.favorited_at) else None
    data["is_lead"] = bool(st and st.lead_at is not None)
    data["lead_at"] = st.lead_at.isoformat() if (st and st.lead_at) else None
    data["is_unread"] = is_readable_kind(item.kind) and not bool(st and st.status == "read")
    data["user_note"] = st.note if st else None
    data["assets"] = item_assets
    data["content_type"] = ctype
    data["has_thumbnail"] = has_thumb
    data["cover_url"] = cover_url
    data["reading_time_min"] = _estimate_reading_time(item)
    data.update(_extract_summary_fields(item))
    if st and st.tags:
        data["tags"] = list(dict.fromkeys([*(data.get("tags") or []), *st.tags]))

    promoted_doc = find_promoted_doc(db, content_id)
    data["promoted_doc_id"] = promoted_doc.id if promoted_doc else None
    data["latest_judgment"] = _batch_load_latest_judgments(db, [content_id]).get(content_id)

    derived_link = (
        db.query(ItemLink)
        .filter(ItemLink.from_id == content_id, ItemLink.rel == "derived_from")
        .first()
    )
    data["derived_from_id"] = derived_link.to_id if derived_link else None
    # 晋升 doc 的原始来源名（前端详情头用它替代恒为"文档库"的冗余源徽章）
    derived_source_name = None
    if derived_link:
        orig_item = db.get(ContentItem, derived_link.to_id)
        if orig_item and orig_item.source_id:
            orig_src = db.get(SourceConfig, orig_item.source_id)
            derived_source_name = orig_src.name if orig_src else None
    data["derived_from_source_name"] = derived_source_name

    # 图书详情扩展块（兼容书架详情视图）
    if item.kind == ContentKind.BOOK.value:
        raw = item.raw_data if isinstance(item.raw_data, dict) else {}
        pos_extra = (st.extra or {}).get("position") if (st and isinstance(st.extra, dict)) else {}
        if not isinstance(pos_extra, dict):
            pos_extra = {}
        data.update(
            {
                "content_id": item.id,
                "format": raw.get("format", "epub"),
                "file_size": raw.get("file_size"),
                "language": raw.get("language"),
                "publisher": raw.get("publisher"),
                "description": raw.get("description") or item.body,
                "isbn": raw.get("isbn"),
                "subjects": raw.get("subjects") or [],
                "publish_date": raw.get("publish_date"),
                "series": raw.get("series"),
                "page_count": raw.get("page_count"),
                "metadata_source": raw.get("metadata_source"),
                "toc": raw.get("toc") or [],
                "source": raw.get("source"),
                "progress": {
                    "cfi": pos_extra.get("cfi"),
                    "progress": float(st.progress or 0) if st else float(raw.get("reading_progress") or 0),
                    "section_index": pos_extra.get("section_index", 0),
                    "section_title": pos_extra.get("section_title"),
                    "updated_at": st.updated_at.isoformat() if (st and st.updated_at) else None,
                },
            }
        )

    # 重复来源双向展开
    related_items = []
    my_dup_link = (
        db.query(ItemLink)
        .filter(ItemLink.from_id == content_id, ItemLink.rel == "duplicate_of")
        .first()
    )
    if my_dup_link:
        original = db.get(ContentItem, my_dup_link.to_id)
        if original:
            orig_src = db.get(SourceConfig, original.source_id) if original.source_id else None
            dist = (
                hamming_distance(item.title_hash, original.title_hash)
                if item.title_hash is not None and original.title_hash is not None
                else None
            )
            related_items.append(
                {
                    "id": original.id,
                    "title": original.title,
                    "url": original.url,
                    "source_name": orig_src.name if orig_src else None,
                    "collected_at": original.collected_at.isoformat() if original.collected_at else None,
                    "is_original": True,
                    "title_hash": original.title_hash,
                    "hamming_distance": dist,
                }
            )
        sib_ids = [
            fid
            for (fid,) in db.query(ItemLink.from_id)
            .filter(
                ItemLink.to_id == my_dup_link.to_id,
                ItemLink.rel == "duplicate_of",
                ItemLink.from_id != content_id,
            )
            .all()
        ]
        for sib in (db.query(ContentItem).filter(ContentItem.id.in_(sib_ids)).all() if sib_ids else []):
            s = db.get(SourceConfig, sib.source_id) if sib.source_id else None
            dist = (
                hamming_distance(item.title_hash, sib.title_hash)
                if item.title_hash is not None and sib.title_hash is not None
                else None
            )
            related_items.append(
                {
                    "id": sib.id,
                    "title": sib.title,
                    "url": sib.url,
                    "source_name": s.name if s else None,
                    "collected_at": sib.collected_at.isoformat() if sib.collected_at else None,
                    "is_original": False,
                    "title_hash": sib.title_hash,
                    "hamming_distance": dist,
                }
            )
    else:
        dup_ids = [
            fid
            for (fid,) in db.query(ItemLink.from_id)
            .filter(ItemLink.to_id == content_id, ItemLink.rel == "duplicate_of")
            .all()
        ]
        for dup in (db.query(ContentItem).filter(ContentItem.id.in_(dup_ids)).all() if dup_ids else []):
            dup_src = db.get(SourceConfig, dup.source_id) if dup.source_id else None
            dist = (
                hamming_distance(item.title_hash, dup.title_hash)
                if item.title_hash is not None and dup.title_hash is not None
                else None
            )
            related_items.append(
                {
                    "id": dup.id,
                    "title": dup.title,
                    "url": dup.url,
                    "source_name": dup_src.name if dup_src else None,
                    "collected_at": dup.collected_at.isoformat() if dup.collected_at else None,
                    "is_original": False,
                    "title_hash": dup.title_hash,
                    "hamming_distance": dist,
                }
            )
    data["duplicates"] = related_items

    return {"code": 0, "data": data, "message": "ok"}


@router.delete("/{content_id}")
def delete_single_content(content_id: str, db: Session = Depends(get_db)):
    item = db.get(ContentItem, content_id)
    if not item:
        return error_response(404, "Content not found")
    deleted = delete_items_with_blobs(db, [content_id])
    return {"code": 0, "data": {"deleted": deleted}, "message": "已删除"}


@router.post("/{content_id}/mark")
async def mark_content_item(
    content_id: str,
    body: UnifiedMarkRequest,
    db: Session = Depends(get_db),
):
    """统一表态、观测与发生类事件写入接口（DM §4.1, D13–D17, D27）"""
    item = db.get(ContentItem, content_id)
    if not item:
        return error_response(404, "Content not found")

    raw_payload = body.model_dump(exclude_unset=True)
    origin = body.origin or "manual"

    try:
        # 1. 影视专属复合标记（status / my_rating / watched_at / comment / rewatch / tags）
        film_keys = {"my_rating", "watched_at", "comment", "rewatch"}
        if item.kind == ContentKind.FILM.value and (
            film_keys & set(raw_payload) or "status" in raw_payload or "tags" in raw_payload
        ):
            errors = apply_film_mark(db, item, raw_payload, origin=origin)
            if errors:
                db.rollback()
                return error_response(400, "; ".join(errors))
            for k in ("status", "tags"):
                raw_payload.pop(k, None)

        # 1b. 音乐收藏双向写穿 Songloft「收藏」歌单（在库同步条目，D48 数据双向对齐）
        if (
            item.kind == ContentKind.MUSIC.value
            and "favorite" in raw_payload
            and raw_payload["favorite"] is not None
            and not origin.startswith("sync:")
        ):
            from app.services import songloft_manage
            try:
                await songloft_manage.sync_favorite_to_songloft(db, item, bool(raw_payload["favorite"]))
            except songloft_manage.ManagementError as me:
                db.rollback()
                return error_response(me.code, str(me))

        # 2. 通用表态字段写入（全部走 set_attitude 事件 -> 投影）
        for field in ATTITUDE_FIELDS:
            if field in raw_payload:
                set_attitude(db, item, field, raw_payload[field], origin=origin)

        # 3. 通用观测值更新（播放/阅读进度，不写事件）
        if any(k in raw_payload for k in ("progress", "position", "extra")):
            update_observation(
                db,
                content_id,
                progress=body.progress,
                position=body.position,
                extra_patch=body.extra,
            )
            # 播放进度保存若为首次播放，可伴随记录轻量观测时间
            if body.position is not None and isinstance(body.position, (int, float)) and body.position > 0:
                update_observation(
                    db,
                    content_id,
                    extra_patch={"last_played_at": utcnow().isoformat()},
                )

        # 4. 发生类事件追加（highlight / note / played / opened / finished / judged / watched）
        created_event = None
        if body.event is not None:
            ev_p = body.event
            if ev_p.type not in OCCURRENCE_EVENT_TYPES:
                return error_response(400, f"未知发生类事件类型: {ev_p.type}")
            kspec = get_kind_spec(item.kind)
            if kspec and kspec.record_types and ev_p.type not in kspec.record_types:
                return error_response(400, f"kind={item.kind} 不支持事件类型 {ev_p.type}")
            created_event = append_event(
                db,
                content_id,
                ev_p.type,
                origin=origin,
                at=_parse_iso_naive(ev_p.at) or utcnow(),
                precision=ev_p.precision,
                text=ev_p.text,
                note=ev_p.note,
                location=ev_p.location,
                meta=ev_p.meta,
            )

        db.commit()
    except ValueError as e:
        db.rollback()
        return error_response(400, str(e))

    # 5. 手动收藏 post -> doc 晋升
    promoted_doc = None
    if raw_payload.get("favorite") is True:
        promoted_doc = await _defer_promotion_if_needed(db, item, origin)

    if item.kind == ContentKind.FILM.value:
        return {"code": 0, "data": _serialize_full_film(db, item), "message": "已保存"}

    st = db.get(ItemState, content_id)
    resp_data: dict[str, Any] = {
        "content_id": content_id,
        "state": _serialize_state(st),
        "is_favorited": bool(st and st.favorited_at is not None),
        "promoted_doc_id": promoted_doc.id if promoted_doc else (
            d.id if (d := find_promoted_doc(db, content_id)) else None
        ),
    }
    if created_event is not None:
        resp_data["event"] = {
            "id": created_event.id,
            "type": created_event.type,
            "text": created_event.text,
            "selected_text": created_event.text,
            "note": created_event.note,
            "location": created_event.location,
            "color": (created_event.meta or {}).get("color"),
            "cfi_range": (created_event.meta or {}).get("cfi_range"),
            "section_index": (created_event.meta or {}).get("section_index"),
            "created_at": created_event.created_at.isoformat() if created_event.created_at else None,
        }
    return {"code": 0, "data": resp_data, "message": "已保存"}


@router.patch("/{content_id}/events/{event_id}")
def amend_content_event(
    content_id: str,
    event_id: str,
    body: EventAmendRequest,
    db: Session = Depends(get_db),
):
    """通过追加 `amend` 事件更正已有事件（观看记录编辑、书摘想法/颜色修改等，绝不原地 UPDATE）"""
    item = db.get(ContentItem, content_id)
    if not item:
        return error_response(404, "Content not found")
    target = db.get(ItemEvent, event_id)
    if not target or target.content_id != content_id:
        return error_response(404, "目标事件不存在")

    raw_body = body.model_dump(exclude_unset=True)
    origin = body.origin or "manual"

    if target.type == "watched":
        all_evs = db.query(ItemEvent).filter(ItemEvent.content_id == content_id).all()
        cur_eff = next((e for e in resolve_effective_events(all_evs) if e.id == event_id), None)
        if not cur_eff:
            return error_response(404, "该观看记录已被撤销")
        parsed, errors = parse_watch_event_fields(raw_body, item, existing=cur_eff)
        if errors:
            return error_response(400, "; ".join(errors))
        amend_event(
            db,
            event_id,
            origin=origin,
            at=parsed["at"],
            precision=parsed["precision"],
            note=parsed["note"],
            meta={
                **parsed["meta"],
                "at": parsed["at"].isoformat() if parsed["at"] else None,
                "precision": parsed["precision"],
                "note": parsed["note"],
            },
        )
        db.commit()
        return {"code": 0, "data": _serialize_full_film(db, item), "message": "已保存"}

    all_evs = db.query(ItemEvent).filter(ItemEvent.content_id == content_id).all()
    cur_eff = next((e for e in resolve_effective_events(all_evs) if e.id == event_id), None)
    if not cur_eff:
        return error_response(404, "该事件已被撤销")

    new_meta = dict(cur_eff.meta)
    if body.meta:
        new_meta.update(body.meta)
    if "color" in raw_body:
        new_meta["color"] = body.color
    if "type" in raw_body and body.type:
        new_meta["type"] = body.type

    new_text = body.text if "text" in raw_body else (body.selected_text if "selected_text" in raw_body else cur_eff.text)
    new_note = body.note if "note" in raw_body else (body.comment if "comment" in raw_body else cur_eff.note)
    new_loc = body.location if "location" in raw_body else cur_eff.location
    new_at = _parse_iso_naive(body.at) if "at" in raw_body else cur_eff.at

    if "text" in raw_body or "selected_text" in raw_body:
        new_meta["text"] = new_text
    if "note" in raw_body or "comment" in raw_body:
        new_meta["note"] = new_note
    if "location" in raw_body:
        new_meta["location"] = new_loc

    amend_event(
        db,
        event_id,
        origin=origin,
        at=new_at,
        precision=body.precision if "precision" in raw_body else cur_eff.precision,
        text=new_text,
        note=new_note,
        location=new_loc,
        meta=new_meta,
    )
    db.commit()
    return {
        "code": 0,
        "data": {
            "id": event_id,
            "type": new_meta.get("type", target.type),
            "text": new_text,
            "selected_text": new_text,
            "note": new_note,
            "location": new_loc,
            "color": new_meta.get("color"),
            "meta": new_meta,
        },
        "message": "已保存",
    }


@router.delete("/{content_id}/events/{event_id}")
def retract_content_event(
    content_id: str,
    event_id: str,
    db: Session = Depends(get_db),
):
    """通过追加 `retract` 事件撤销已有事件（绝不物理删除 `item_events` 行）"""
    item = db.get(ContentItem, content_id)
    if not item:
        return error_response(404, "Content not found")
    target = db.get(ItemEvent, event_id)
    if not target or target.content_id != content_id:
        return error_response(404, "目标事件不存在")

    retract_event(db, event_id, origin="manual")
    db.commit()

    if item.kind == ContentKind.FILM.value:
        return {"code": 0, "data": _serialize_full_film(db, item), "message": "已撤销该次观看"}
    return {"code": 0, "data": {"retracted": event_id}, "message": "已撤销"}


# ─── 信息流快捷动作（基于同一套事件/投影引擎） ───────────────────────────────

@router.post("/{content_id}/favorite")
async def toggle_favorite(content_id: str, db: Session = Depends(get_db)):
    item = db.get(ContentItem, content_id)
    if not item:
        return error_response(404, "Content not found")

    st = db.get(ItemState, content_id)
    now_favorited = not bool(st and st.favorited_at is not None)
    set_attitude(db, item, "favorite", now_favorited, origin="manual")
    db.commit()

    promoted_doc = None
    if now_favorited:
        promoted_doc = await _defer_promotion_if_needed(db, item, "manual")

    return {
        "code": 0,
        "data": {
            "is_favorited": now_favorited,
            "promoted_doc_id": promoted_doc.id if promoted_doc else (
                d.id if (d := find_promoted_doc(db, content_id)) else None
            ),
        },
        "message": "ok",
    }


@router.post("/{content_id}/view")
def record_view(content_id: str, db: Session = Depends(get_db)):
    """记录用户真正打开详情页：追加 `opened` 事件 + 对支持 `read` 的领域投影已读"""
    item = db.get(ContentItem, content_id)
    if not item:
        return error_response(404, "Content not found")

    kspec = get_kind_spec(item.kind)
    if kspec and "opened" in kspec.record_types:
        append_event(db, content_id, "opened", origin="manual", at=utcnow())
    if kspec and "read" in kspec.state_vocab:
        set_attitude(db, item, "status", "read", origin="manual")
    db.commit()
    return {"code": 0, "data": {"is_unread": False}, "message": "ok"}


@router.patch("/{content_id}/note")
def update_note(content_id: str, body: ContentNoteUpdate, db: Session = Depends(get_db)):
    item = db.get(ContentItem, content_id)
    if not item:
        return error_response(404, "Content not found")
    set_attitude(db, item, "note", body.user_note, origin="manual")
    db.commit()
    return {"code": 0, "data": None, "message": "ok"}


@router.put("/{content_id}")
def update_content_record(
    content_id: str,
    body: ContentRecordUpdateRequest,
    db: Session = Depends(get_db),
):
    """编辑记录类条目（备忘 `note`、文档库 `doc`、书签 `bookmark`，D28/D39）"""
    from app.services.library_export import export_library_item

    item = db.get(ContentItem, content_id)
    if not item:
        return error_response(404, "Content not found")

    editable_kinds = {
        ContentKind.NOTE.value,
        ContentKind.DOC.value,
        ContentKind.BOOKMARK.value,
    }
    if item.kind not in editable_kinds:
        return error_response(400, f"kind={item.kind} 不支持直接编辑正文，请使用标记接口")

    raw_patch = body.model_dump(exclude_unset=True)
    if "title" in raw_patch and body.title is not None and body.title.strip():
        item.title = body.title.strip()
    if "body" in raw_patch:
        item.body = body.body
    if "url" in raw_patch:
        item.url = (body.url or "").strip() or None
    if "published_at" in raw_patch and body.published_at:
        dt = _parse_iso_naive(body.published_at)
        if dt is None:
            try:
                dt = datetime.strptime(body.published_at.strip()[:10], "%Y-%m-%d")
            except ValueError:
                dt = None
        if dt:
            item.published_at = dt
    if "tags" in raw_patch:
        clean_tags = [t.strip() for t in (body.tags or []) if t and t.strip()]
        set_attitude(db, item, "tags", clean_tags, origin="manual")
    if "status" in raw_patch:
        try:
            set_attitude(db, item, "status", body.status, origin="manual")
        except ValueError as e:
            db.rollback()
            return error_response(400, str(e))

    item.updated_at = utcnow()
    db.commit()
    export_library_item(db, item)
    st = db.get(ItemState, content_id)
    return {
        "code": 0,
        "data": {
            "id": item.id,
            "kind": item.kind,
            "title": item.title,
            "body": item.body,
            "url": item.url,
            "published_at": item.published_at.isoformat() if item.published_at else None,
            "state": _serialize_state(st),
        },
        "message": "已更新",
    }


@router.post("/{content_id}/lead")
def mark_lead(
    content_id: str,
    toggle: bool = Query(False, description="若为 true 则翻转当前线索状态"),
    db: Session = Depends(get_db),
):
    """打线索 —— 追加 `set:lead=true` 事件（`toggle=true` 时支持一键翻转，goal/40-流程 §1.7）"""
    item = db.get(ContentItem, content_id)
    if not item:
        return error_response(404, "Content not found")

    st = db.get(ItemState, content_id)
    cur_lead = bool(st and st.lead_at is not None)
    next_val: bool | None = (None if cur_lead else True) if toggle else True
    set_attitude(db, item, "lead", next_val, origin="manual")
    db.commit()
    st_after = db.get(ItemState, content_id)
    return {
        "code": 0,
        "data": {
            "content_id": content_id,
            "is_lead": bool(st_after and st_after.lead_at is not None),
            "lead_at": st_after.lead_at.isoformat() if (st_after and st_after.lead_at) else None,
        },
        "message": "已标记为线索" if next_val else "已取消线索",
    }


@router.delete("/{content_id}/lead")
def unmark_lead(content_id: str, db: Session = Depends(get_db)):
    """取消线索 —— 追加 `set:lead=null` 事件（goal/40-流程 §1.7）"""
    item = db.get(ContentItem, content_id)
    if not item:
        return error_response(404, "Content not found")
    set_attitude(db, item, "lead", None, origin="manual")
    db.commit()
    return {
        "code": 0,
        "data": {"content_id": content_id, "is_lead": False, "lead_at": None},
        "message": "已取消线索",
    }


@router.post("/{content_id}/judgment")
def submit_judgment(
    content_id: str,
    body: JudgmentCreateRequest,
    db: Session = Depends(get_db),
):
    """the-one 投递研判结论 —— 追加 `judged` 事件；备忘默认同步置 `status=processed`（D13, D17）"""
    from app.services.library_export import export_library_item

    item = db.get(ContentItem, content_id)
    if not item:
        return error_response(404, "Content not found")

    conclusion = (body.text or body.summary or "").strip()
    if not conclusion:
        return error_response(400, "研判结论 text 不能为空")

    origin = (body.origin or "avatar:digest").strip()
    if not (origin == "manual" or origin.startswith("avatar:")):
        return error_response(400, "研判事件 origin 必须为 avatar:<skill> 或 manual")

    meta = {
        k: v
        for k, v in {
            "verdict": body.verdict,
            "tracking_line": body.tracking_line,
            "ref": body.ref,
        }.items()
        if v is not None and v != ""
    }

    ev = append_event(
        db,
        content_id,
        "judged",
        origin=origin,
        at=utcnow(),
        text=conclusion,
        meta=meta or None,
    )

    should_mark_processed = (
        body.mark_processed
        if body.mark_processed is not None
        else (item.kind == ContentKind.NOTE.value)
    )
    if should_mark_processed and item.kind == ContentKind.NOTE.value:
        set_attitude(db, item, "status", "processed", origin=origin)

    db.commit()
    export_library_item(db, item)
    st = db.get(ItemState, content_id)
    return {
        "code": 0,
        "data": {
            "content_id": content_id,
            "event_id": ev.id,
            "judgment": {
                "id": ev.id,
                "text": ev.text,
                "verdict": meta.get("verdict"),
                "tracking_line": meta.get("tracking_line"),
                "ref": meta.get("ref"),
                "origin": ev.origin,
                "at": ev.at.isoformat() if ev.at else None,
            },
            "status": st.status if st else None,
        },
        "message": "研判结论已回流",
    }


# ─── 单条领域非通用动作（影视元数据/重新识别/豆瓣、图书元数据、分析与对话） ──

@router.post("/{content_id}/enrich-film")
def enrich_single_film(content_id: str, db: Session = Depends(get_db)):
    content = db.get(ContentItem, content_id)
    if not content or content.kind != ContentKind.FILM.value:
        return error_response(404, "影片不存在")
    raw = dict(content.raw_data or {})
    raw.pop("enrich_failed", None)
    content.raw_data = raw
    try:
        changed, reason = enrich_film(db, content)
    except Exception as e:  # noqa: BLE001
        db.rollback()
        return error_response(502, f"补全失败: {e}")
    if not changed:
        db.commit()
        return error_response(400 if reason.startswith("未配置") else 404, f"补全失败: {reason}")
    db.refresh(content)
    return {"code": 0, "data": _serialize_full_film(db, content), "message": f"已补全（{reason}）"}


@router.put("/{content_id}/film-meta")
def update_film_meta(content_id: str, body: FilmMetaUpdateRequest, db: Session = Depends(get_db)):
    content = db.get(ContentItem, content_id)
    if not content or content.kind != ContentKind.FILM.value:
        return error_response(404, "影片不存在")
    raw = dict(content.raw_data or {})
    if body.title and body.title.strip():
        content.title = body.title.strip()
    if body.year is not None:
        raw["year"] = int(body.year)
        if str(raw.get("release_date", ""))[:4] != str(body.year):
            raw.pop("release_date", None)
    if body.kind in FILM_SUBKINDS:
        raw["kind"] = body.kind
    raw.pop("enrich_failed", None)
    content.raw_data = raw
    content.updated_at = utcnow()
    db.commit()

    note = "已保存"
    if not (raw.get("provider_ids") or {}).get("tmdb") and get_tmdb_api_key(db):
        try:
            changed, reason = enrich_film(db, content)
            note = "已保存并识别" if changed else f"已保存（TMDb 仍未匹配：{reason}）"
        except Exception as e:  # noqa: BLE001
            db.rollback()
            note = f"已保存（识别失败：{e}）"
    db.refresh(content)
    return {"code": 0, "data": _serialize_full_film(db, content), "message": note}


@router.post("/{content_id}/relink-tmdb")
def relink_film_tmdb(content_id: str, body: FilmRelinkRequest, db: Session = Depends(get_db)):
    content = db.get(ContentItem, content_id)
    if not content or content.kind != ContentKind.FILM.value:
        return error_response(404, "影片不存在")
    api_key = get_tmdb_api_key(db)
    if not api_key:
        return error_response(400, "未配置 TMDb API Key")
    sub_kind = body.kind if body.kind in FILM_SUBKINDS else "movie"
    new_ext = tmdb_external_id(sub_kind, body.tmdb_id)
    other = _find_film(db, new_ext)
    if other and other.id != content.id:
        return error_response(409, f"该 TMDb 条目已对应库里的「{other.title}」，请改在那条上标记")
    try:
        film = tmdb_details(api_key, sub_kind, body.tmdb_id)
    except httpx.HTTPError as e:
        return error_response(502, f"TMDb 请求失败: {e}")

    raw = dict(content.raw_data or {})
    emby_block = raw.get("emby")
    content.raw_data = {k: v for k, v in raw.items() if k in ("emby", "sources")}
    content.external_id = new_ext
    db.flush()
    source = db.get(SourceConfig, content.source_id) if content.source_id else None
    if emby_block is not None:
        film["emby"] = emby_block
    upsert_films(db, source, [film])
    db.refresh(content)
    return {"code": 0, "data": _serialize_full_film(db, content), "message": f"已重新识别为「{content.title}」"}


@router.post("/{content_id}/douban")
def set_film_douban(content_id: str, body: DoubanLinkRequest = DoubanLinkRequest(), db: Session = Depends(get_db)):
    content = db.get(ContentItem, content_id)
    if not content or content.kind != ContentKind.FILM.value:
        return error_response(404, "影片不存在")
    raw = dict(content.raw_data or {})
    pids = dict(raw.get("provider_ids") or {})

    douban_id = None
    if body.douban_id:
        douban_id = body.douban_id.strip()
    elif body.url:
        m = re.search(r"subject/(\d+)", body.url)
        if not m:
            return error_response(400, "豆瓣链接格式不对，应包含 /subject/<数字>/")
        douban_id = m.group(1)
    if douban_id and not douban_id.isdigit():
        return error_response(400, "豆瓣 id 应为数字")

    if not douban_id:
        if not douban_probe():
            return error_response(503, "豆瓣接口当前限流，稍后再试；也可以把豆瓣条目链接粘进来")
        douban_id = douban_resolve(content.title, raw.get("original_title"), raw.get("year"))
        if not douban_id:
            return error_response(404, "豆瓣没有匹配到条目，可以把豆瓣条目链接粘进来")

    pids["douban"] = douban_id
    raw["provider_ids"] = pids
    raw.pop("douban_failed", None)
    content.raw_data = raw
    content.updated_at = utcnow()
    db.commit()
    return {"code": 0, "data": _serialize_full_film(db, content), "message": "豆瓣直达已保存"}


@router.delete("/{content_id}/douban")
def clear_film_douban(content_id: str, db: Session = Depends(get_db)):
    content = db.get(ContentItem, content_id)
    if not content or content.kind != ContentKind.FILM.value:
        return error_response(404, "影片不存在")
    raw = dict(content.raw_data or {})
    pids = dict(raw.get("provider_ids") or {})
    pids.pop("douban", None)
    raw["provider_ids"] = pids
    content.raw_data = raw
    db.commit()
    return {"code": 0, "data": _serialize_full_film(db, content), "message": "已清除豆瓣直达"}


@router.put("/{content_id}/book-meta")
def update_book_metadata(content_id: str, body: BookMetaUpdateRequest, db: Session = Depends(get_db)):
    content = db.get(ContentItem, content_id)
    if not content or content.kind != ContentKind.BOOK.value:
        return error_response(404, "图书不存在")
    if body.title is not None:
        content.title = body.title
    if body.author is not None:
        content.author = body.author
    raw = dict(content.raw_data or {})
    for key in ("description", "isbn", "publisher", "language", "subjects", "publish_date", "series", "page_count"):
        val = getattr(body, key)
        if val is not None:
            raw[key] = val
    raw["metadata_source"] = "manual"
    content.raw_data = raw
    content.updated_at = utcnow()
    db.commit()
    return {"code": 0, "data": {"content_id": content_id}, "message": "ok"}


@router.get("/{content_id}/book-meta/search")
async def search_book_metadata_endpoint(
    content_id: str,
    query: Optional[str] = Query(None),
    title: Optional[str] = Query(None),
    author: Optional[str] = Query(None),
    isbn: Optional[str] = Query(None),
    db: Session = Depends(get_db),
):
    content = db.get(ContentItem, content_id)
    if not content or content.kind != ContentKind.BOOK.value:
        return error_response(404, "图书不存在")

    if query:
        results = await search_google_books(query, max_results=5)
    elif title or author or isbn:
        results = await search_google_books_structured(
            title=title or "", author=author or "", isbn=isbn or ""
        )
    else:
        raw = content.raw_data if isinstance(content.raw_data, dict) else {}
        db_isbn = raw.get("isbn", "")
        db_title = content.title or ""
        db_author = content.author or ""
        if not db_title and not db_author and not db_isbn:
            return {"code": 0, "data": [], "message": "ok"}
        results = await search_google_books_structured(
            title=db_title, author=db_author, isbn=db_isbn
        )

    current_isbn = (content.raw_data or {}).get("isbn") if isinstance(content.raw_data, dict) else None
    data = []
    for r in results:
        data.append(
            {
                "title": r.title,
                "author": r.author,
                "isbn_10": r.isbn_10,
                "isbn_13": r.isbn_13,
                "publisher": r.publisher,
                "publish_date": r.publish_date,
                "language": r.language,
                "page_count": r.page_count,
                "subjects": r.subjects,
                "description": r.description,
                "cover_url": r.cover_url,
                "is_current": bool(current_isbn and (r.isbn_13 == current_isbn or r.isbn_10 == current_isbn)),
            }
        )
    return {"code": 0, "data": data, "message": "ok"}


@router.post("/{content_id}/book-meta/apply")
def apply_book_metadata_endpoint(content_id: str, body: BookMetaUpdateRequest, db: Session = Depends(get_db)):
    content = db.get(ContentItem, content_id)
    if not content or content.kind != ContentKind.BOOK.value:
        return error_response(404, "图书不存在")
    if body.title:
        content.title = body.title
    if body.author:
        content.author = body.author
    raw = dict(content.raw_data or {})
    for key in ("description", "publisher", "language", "publish_date", "page_count"):
        val = getattr(body, key)
        if val:
            raw[key] = val
    if body.subjects:
        raw["subjects"] = sorted(set(raw.get("subjects") or []) | set(body.subjects))
    isbn = body.isbn or body.isbn_13 or body.isbn_10
    if isbn:
        raw["isbn"] = isbn
    if body.cover_url:
        raw["cover_url"] = body.cover_url
        register_referenced_asset(db, content_id, role="cover", source_url=body.cover_url, mime="image/jpeg")
    raw["metadata_source"] = "google_books"
    content.raw_data = raw
    content.updated_at = utcnow()
    db.commit()
    return {"code": 0, "data": {"content_id": content_id}, "message": "ok"}


@router.get("/{content_id}/chat/history")
def get_chat_history(content_id: str, db: Session = Depends(get_db)):
    item = db.get(ContentItem, content_id)
    if not item:
        return error_response(404, "Content not found")
    st = db.get(ItemState, content_id)
    extra = st.extra if (st and isinstance(st.extra, dict)) else {}
    messages = extra.get("chat_history") if isinstance(extra.get("chat_history"), list) else []
    return {"code": 0, "data": {"messages": messages}, "message": "ok"}


@router.put("/{content_id}/chat/history")
def save_chat_history(content_id: str, body: ChatHistoryUpdate, db: Session = Depends(get_db)):
    item = db.get(ContentItem, content_id)
    if not item:
        return error_response(404, "Content not found")
    update_observation(db, content_id, extra_patch={"chat_history": body.messages})
    db.commit()
    return {"code": 0, "data": None, "message": "ok"}


@router.delete("/{content_id}/chat/history")
def delete_chat_history(content_id: str, db: Session = Depends(get_db)):
    item = db.get(ContentItem, content_id)
    if not item:
        return error_response(404, "Content not found")
    st = db.get(ItemState, content_id)
    if st and isinstance(st.extra, dict) and "chat_history" in st.extra:
        extra = dict(st.extra)
        extra.pop("chat_history", None)
        st.extra = extra or None
        st.updated_at = utcnow()
        db.commit()
    return {"code": 0, "data": None, "message": "ok"}


@router.post("/{content_id}/chat")
def chat_with_content(content_id: str, body: ChatRequest, db: Session = Depends(get_db)):
    from app.services.chat_service import build_chat_context, stream_chat_response

    item = db.get(ContentItem, content_id)
    if not item:
        async def error_stream():
            yield "data: [ERROR] 内容不存在\n\n"
            yield "data: [DONE]\n\n"
        return StreamingResponse(error_stream(), media_type="text/event-stream")

    source = db.get(SourceConfig, item.source_id) if item.source_id else None
    system_message = build_chat_context(item, source)

    try:
        return StreamingResponse(
            stream_chat_response(system_message, body.messages, db=db),
            media_type="text/event-stream",
        )
    except ValueError as e:
        async def config_error():
            yield f"data: [ERROR] {str(e)}\n\n"
            yield "data: [DONE]\n\n"
        return StreamingResponse(config_error(), media_type="text/event-stream")
    except Exception as e:
        logger.exception("Chat init error")
        async def init_error():
            yield f"data: [ERROR] 初始化失败: {str(e)}\n\n"
            yield "data: [DONE]\n\n"
        return StreamingResponse(init_error(), media_type="text/event-stream")
