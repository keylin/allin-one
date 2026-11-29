"""Dashboard API（v2 模型：基于 `item_states`、`item_events`、`item_links`、`assets` 与 `blobs`）"""

import asyncio
from datetime import datetime, timedelta

import sqlalchemy
from fastapi import APIRouter, Depends, Query
from sqlalchemy import String, and_, bindparam, case, exists, func
from sqlalchemy.orm import Session, aliased

from app.core.database import get_db
from app.core.time import utcnow
from app.core.timezone_utils import (
    get_container_timezone_name,
    get_local_date_offset,
    get_local_date_range,
    get_local_day_boundaries,
    get_local_today,
)
from app.models.content import (
    FEED_SCOPE,
    Asset,
    Capture,
    CollectionRecord,
    ContentItem,
    ItemEvent,
    ItemLink,
    ItemState,
    SourceConfig,
)
from app.models.pipeline import PipelineExecution, PipelineStatus
from app.services.blob_store import blobs_dir
from app.services.dedup import is_duplicate_clause, is_not_duplicate_clause
from app.services.system_health import source_health

router = APIRouter()

_NO_DUP = and_(is_not_duplicate_clause(), FEED_SCOPE)
_PIPELINE_FAILED_WINDOW_HOURS = 24


@router.get("/stats")
def get_dashboard_stats(db: Session = Depends(get_db)):
    sources_count = db.query(func.count(SourceConfig.id)).scalar() or 0

    today_start, today_end = get_local_day_boundaries()
    contents_today = (
        db.query(func.count(ContentItem.id))
        .filter(
            _NO_DUP,
            ContentItem.collected_at >= today_start,
            ContentItem.collected_at < today_end,
        )
        .scalar()
        or 0
    )

    yesterday_date = get_local_date_offset(-1)
    yesterday_start, yesterday_end = get_local_day_boundaries(yesterday_date)
    contents_yesterday = (
        db.query(func.count(ContentItem.id))
        .filter(
            _NO_DUP,
            ContentItem.collected_at >= yesterday_start,
            ContentItem.collected_at < yesterday_end,
        )
        .scalar()
        or 0
    )

    now = utcnow()
    failed_since = now - timedelta(hours=_PIPELINE_FAILED_WINDOW_HOURS)
    pipeline_row = db.query(
        func.count(case((PipelineExecution.status == PipelineStatus.RUNNING.value, 1))).label("running"),
        func.count(case((PipelineExecution.status == PipelineStatus.PENDING.value, 1))).label("pending"),
        func.count(
            case(
                (
                    (PipelineExecution.status == PipelineStatus.FAILED.value)
                    & (PipelineExecution.created_at >= failed_since),
                    1,
                )
            )
        ).label("failed_recent"),
    ).one()

    contents_total = db.query(func.count(ContentItem.id)).filter(_NO_DUP).scalar() or 0

    return {
        "code": 0,
        "data": {
            "sources_count": sources_count,
            "contents_today": contents_today,
            "contents_yesterday": contents_yesterday,
            "contents_total": contents_total,
            "pipelines_running": pipeline_row.running,
            "pipelines_failed": pipeline_row.failed_recent,
            "pipelines_failed_window_hours": _PIPELINE_FAILED_WINDOW_HOURS,
            "pipelines_pending": pipeline_row.pending,
            "as_of": datetime.now().strftime("%Y-%m-%d %H:%M"),
        },
        "message": "ok",
    }


@router.get("/collection-trend")
def get_collection_trend(
    days: int = Query(7, ge=1, le=30),
    db: Session = Depends(get_db),
):
    start_date = get_local_date_offset(-(days - 1))
    start_utc, _ = get_local_day_boundaries(start_date)
    tz_name = get_container_timezone_name()
    tz_param = bindparam("tz_name", value=tz_name, type_=String)

    content_rows = (
        db.query(
            func.date(func.timezone(tz_param, func.timezone("UTC", ContentItem.collected_at))).label("day"),
            func.count(ContentItem.id).label("count"),
        )
        .filter(_NO_DUP, ContentItem.collected_at >= start_utc)
        .group_by("day")
        .all()
    )
    content_map = {str(row.day): row.count for row in content_rows}

    collection_rows = (
        db.query(
            func.date(func.timezone(tz_param, func.timezone("UTC", CollectionRecord.started_at))).label("day"),
            func.count(CollectionRecord.id).label("total"),
            func.sum(func.cast(CollectionRecord.status == "completed", sqlalchemy.Integer)).label("success"),
        )
        .filter(CollectionRecord.started_at >= start_utc)
        .group_by("day")
        .all()
    )
    collection_map = {
        str(row.day): {"total": row.total, "success": row.success or 0}
        for row in collection_rows
    }

    trend = []
    for day in get_local_date_range(days):
        col_data = collection_map.get(day, {"total": 0, "success": 0})
        total = col_data["total"]
        success = col_data["success"]
        success_rate = round(success / total * 100, 1) if total > 0 else 0
        trend.append(
            {
                "date": day,
                "count": content_map.get(day, 0),
                "collection_total": total,
                "collection_success": success,
                "success_rate": success_rate,
            }
        )

    return {"code": 0, "data": trend, "message": "ok"}


@router.get("/daily-stats")
def get_daily_stats(
    date: str = Query(None, description="日期 YYYY-MM-DD，默认今天（容器时区）"),
    db: Session = Depends(get_db),
):
    if not date:
        date = get_local_today()
    try:
        day_start, day_end = get_local_day_boundaries(date)
    except ValueError:
        return {"code": -1, "data": None, "message": "日期格式错误，需要 YYYY-MM-DD"}

    day_filter = [
        CollectionRecord.started_at >= day_start,
        CollectionRecord.started_at < day_end,
    ]
    agg = (
        db.query(
            func.count(CollectionRecord.id).label("total"),
            func.sum(case((CollectionRecord.status == "completed", 1), else_=0)).label("success"),
            func.sum(case((CollectionRecord.status == "failed", 1), else_=0)).label("failed"),
            func.coalesce(func.sum(CollectionRecord.items_found), 0).label("items_found"),
            func.coalesce(func.sum(CollectionRecord.items_new), 0).label("items_new"),
        )
        .filter(*day_filter)
        .one()
    )

    collection_total = agg.total or 0
    collection_success = agg.success or 0
    collection_failed = agg.failed or 0
    items_found = agg.items_found or 0
    items_new = agg.items_new or 0
    success_rate = round(collection_success / collection_total * 100, 1) if collection_total > 0 else 0

    top_source_rows = (
        db.query(
            CollectionRecord.source_id,
            func.coalesce(func.sum(CollectionRecord.items_new), 0).label("items_new"),
            func.count(CollectionRecord.id).label("collection_count"),
        )
        .filter(*day_filter)
        .group_by(CollectionRecord.source_id)
        .order_by(func.coalesce(func.sum(CollectionRecord.items_new), 0).desc())
        .limit(10)
        .all()
    )

    source_ids = [r.source_id for r in top_source_rows]
    sources = (
        db.query(SourceConfig.id, SourceConfig.name).filter(SourceConfig.id.in_(source_ids)).all()
        if source_ids
        else []
    )
    source_name_map = {s.id: s.name for s in sources}

    top_sources = [
        {
            "source_id": r.source_id,
            "source_name": source_name_map.get(r.source_id, "未知数据源"),
            "items_new": r.items_new,
            "collection_count": r.collection_count,
        }
        for r in top_source_rows
    ]

    return {
        "code": 0,
        "data": {
            "date": date,
            "collection_total": collection_total,
            "collection_success": collection_success,
            "collection_failed": collection_failed,
            "success_rate": success_rate,
            "items_found": items_found,
            "items_new": items_new,
            "top_sources": top_sources,
        },
        "message": "ok",
    }


@router.get("/source-health")
def get_source_health(db: Session = Depends(get_db)):
    return {"code": 0, "data": source_health(db), "message": "ok"}


@router.get("/content-status-distribution")
def get_content_status_distribution(db: Session = Depends(get_db)):
    status_counts = dict(
        db.query(ContentItem.pipeline_status, func.count(ContentItem.id))
        .filter(FEED_SCOPE)
        .group_by(ContentItem.pipeline_status)
        .all()
    )
    total = sum(status_counts.values())
    return {
        "code": 0,
        "data": {
            "pending": status_counts.get("pending", 0),
            "processing": status_counts.get("processing", 0),
            "ready": status_counts.get("ready", 0),
            "analyzed": status_counts.get("analyzed", 0),
            "failed": status_counts.get("failed", 0),
            "total": total,
        },
        "message": "ok",
    }


def _scan_blobs_dir() -> int:
    total = 0
    bdir = blobs_dir()
    if bdir.is_dir():
        for entry in bdir.iterdir():
            if entry.is_file() and not entry.name.startswith(".tmp-"):
                try:
                    total += entry.stat().st_size
                except OSError:
                    pass
    return total


@router.get("/storage-stats")
async def get_storage_stats(db: Session = Depends(get_db)):
    """获取存储空间统计（PG 库大小 + `data/blobs/` 不可变大文件 + 按 MIME 分布）"""
    blobs_bytes = await asyncio.to_thread(_scan_blobs_dir)

    # 按已落地 Asset 的 mime 统计分类体积（含内联与外部 blob）
    asset_rows = (
        db.query(Asset.mime, func.coalesce(func.sum(Asset.size), 0))
        .filter(Asset.state == "landed")
        .group_by(Asset.mime)
        .all()
    )
    video_bytes = image_bytes = audio_bytes = other_bytes = 0
    for mime, sz in asset_rows:
        sz_int = int(sz or 0)
        m = (mime or "").lower()
        if m.startswith("video/"):
            video_bytes += sz_int
        elif m.startswith("image/"):
            image_bytes += sz_int
        elif m.startswith("audio/"):
            audio_bytes += sz_int
        else:
            other_bytes += sz_int

    captures_count = db.query(func.count(Capture.id)).scalar() or 0
    captures_bytes = int(db.query(func.coalesce(func.sum(Capture.size), 0)).scalar() or 0)

    db_size = 0
    try:
        db_size = int(
            db.execute(sqlalchemy.text("SELECT pg_database_size(current_database())")).scalar() or 0
        )
    except Exception:
        pass

    media_stats = {
        "video_bytes": video_bytes,
        "image_bytes": image_bytes,
        "audio_bytes": audio_bytes,
        "other_bytes": other_bytes + captures_bytes,
    }
    return {
        "code": 0,
        "data": {
            "media": media_stats,
            "blobs_bytes": blobs_bytes,
            "captures_count": captures_count,
            "captures_bytes": captures_bytes,
            "database_bytes": db_size,
            "total_bytes": blobs_bytes + db_size,
        },
        "message": "ok",
    }


@router.get("/dedup-stats")
def get_dedup_stats(db: Session = Depends(get_db)):
    total_items = db.query(func.count(ContentItem.id)).filter(FEED_SCOPE).scalar() or 0
    duplicate_count = (
        db.query(func.count(ItemLink.from_id))
        .filter(ItemLink.rel == "duplicate_of")
        .scalar()
        or 0
    )
    originals_with_dups = (
        db.query(func.count(func.distinct(ItemLink.to_id)))
        .filter(ItemLink.rel == "duplicate_of")
        .scalar()
        or 0
    )
    dedup_rate = round(duplicate_count / total_items * 100, 1) if total_items > 0 else 0

    today_start, today_end = get_local_day_boundaries()
    today_duplicates = (
        db.query(func.count(ContentItem.id))
        .filter(
            is_duplicate_clause(),
            ContentItem.collected_at >= today_start,
            ContentItem.collected_at < today_end,
        )
        .scalar()
        or 0
    )

    by_source_rows = (
        db.query(
            ContentItem.source_id,
            func.count(ContentItem.id).label("total_count"),
            func.sum(case((is_duplicate_clause(), 1), else_=0)).label("dup_count"),
        )
        .filter(ContentItem.source_id.isnot(None))
        .group_by(ContentItem.source_id)
        .having(func.sum(case((is_duplicate_clause(), 1), else_=0)) > 0)
        .order_by(func.sum(case((is_duplicate_clause(), 1), else_=0)).desc())
        .limit(10)
        .all()
    )

    source_ids = [r.source_id for r in by_source_rows]
    sources = (
        db.query(SourceConfig.id, SourceConfig.name).filter(SourceConfig.id.in_(source_ids)).all()
        if source_ids
        else []
    )
    source_name_map = {s.id: s.name for s in sources}

    by_source = [
        {
            "source_id": r.source_id,
            "source_name": source_name_map.get(r.source_id, "未知数据源"),
            "duplicate_count": int(r.dup_count or 0),
            "total_count": r.total_count,
            "dedup_rate": round((r.dup_count or 0) / r.total_count * 100, 1) if r.total_count > 0 else 0,
        }
        for r in by_source_rows
    ]

    return {
        "code": 0,
        "data": {
            "total_items": total_items,
            "duplicate_count": duplicate_count,
            "originals_with_dups": originals_with_dups,
            "dedup_rate": dedup_rate,
            "today_duplicates": today_duplicates,
            "by_source": by_source,
        },
        "message": "ok",
    }


def _first_opened_subquery(db: Session):
    """每条内容首次打开（`opened` 事件）的时间子查询"""
    return (
        db.query(
            ItemEvent.content_id.label("content_id"),
            func.min(func.coalesce(ItemEvent.at, ItemEvent.created_at)).label("opened_at"),
        )
        .filter(ItemEvent.type == "opened")
        .group_by(ItemEvent.content_id)
        .subquery()
    )


def _query_behavior_overview(db: Session) -> dict:
    today_start, today_end = get_local_day_boundaries()
    yesterday_date = get_local_date_offset(-1)
    yesterday_start, yesterday_end = get_local_day_boundaries(yesterday_date)

    def _in(col, start, end):
        return (col >= start) & (col < end)

    opened_sq = _first_opened_subquery(db)
    row = (
        db.query(
            func.count(case((ItemState.status == "read", ContentItem.id))).label("read_total"),
            func.count(
                case(
                    (
                        (ItemState.status == "read") & _in(ItemState.marked_at, today_start, today_end),
                        ContentItem.id,
                    )
                )
            ).label("read_today"),
            func.count(
                case(
                    (
                        (ItemState.status == "read") & _in(ItemState.marked_at, yesterday_start, yesterday_end),
                        ContentItem.id,
                    )
                )
            ).label("read_yesterday"),
            func.count(case((opened_sq.c.opened_at.isnot(None), ContentItem.id))).label("opened_total"),
            func.count(
                case((_in(opened_sq.c.opened_at, today_start, today_end), ContentItem.id))
            ).label("opened_today"),
            func.count(
                case((_in(opened_sq.c.opened_at, yesterday_start, yesterday_end), ContentItem.id))
            ).label("opened_yesterday"),
            func.count(case((ItemState.favorited_at.isnot(None), ContentItem.id))).label("favorited_total"),
            func.count(
                case((_in(ItemState.favorited_at, today_start, today_end), ContentItem.id))
            ).label("favorited_today"),
            func.count(
                case((_in(ItemState.favorited_at, yesterday_start, yesterday_end), ContentItem.id))
            ).label("favorited_yesterday"),
            func.count(
                case((ItemState.extra["chat_history"].isnot(None), ContentItem.id))
            ).label("chat_count"),
            func.count(
                case(((ItemState.note.isnot(None)) & (ItemState.note != ""), ContentItem.id))
            ).label("note_count"),
        )
        .select_from(ContentItem)
        .outerjoin(ItemState, ItemState.content_id == ContentItem.id)
        .outerjoin(opened_sq, opened_sq.c.content_id == ContentItem.id)
        .filter(_NO_DUP)
        .one()
    )

    retract_ev = aliased(ItemEvent)
    annotation_count = (
        db.query(func.count(ItemEvent.id))
        .filter(
            ItemEvent.type.in_(["highlight", "note"]),
            ~exists().where(
                and_(
                    retract_ev.target_id == ItemEvent.id,
                    retract_ev.type == "retract",
                )
            ),
        )
        .scalar()
        or 0
    )

    return {
        "read_total": row.read_total or 0,
        "read_today": row.read_today or 0,
        "read_yesterday": row.read_yesterday or 0,
        "opened_total": row.opened_total or 0,
        "opened_today": row.opened_today or 0,
        "opened_yesterday": row.opened_yesterday or 0,
        "favorited_total": row.favorited_total or 0,
        "favorited_today": row.favorited_today or 0,
        "favorited_yesterday": row.favorited_yesterday or 0,
        "chat_count": row.chat_count or 0,
        "note_count": row.note_count or 0,
        "annotation_count": annotation_count,
    }


def _daily_opened_counts(db: Session, tz_param, days: int) -> dict[str, int]:
    start_date = get_local_date_offset(-(days - 1))
    start_utc, _ = get_local_day_boundaries(start_date)
    opened_sq = _first_opened_subquery(db)
    rows = (
        db.query(
            func.date(func.timezone(tz_param, func.timezone("UTC", opened_sq.c.opened_at))).label("day"),
            func.count(ContentItem.id).label("n"),
        )
        .select_from(ContentItem)
        .join(opened_sq, opened_sq.c.content_id == ContentItem.id)
        .filter(_NO_DUP, opened_sq.c.opened_at >= start_utc)
        .group_by("day")
        .all()
    )
    return {str(r.day): r.n for r in rows}


def _daily_fav_counts(db: Session, tz_param, days: int) -> dict[str, int]:
    start_date = get_local_date_offset(-(days - 1))
    start_utc, _ = get_local_day_boundaries(start_date)
    rows = (
        db.query(
            func.date(func.timezone(tz_param, func.timezone("UTC", ItemState.favorited_at))).label("day"),
            func.count(ContentItem.id).label("n"),
        )
        .select_from(ContentItem)
        .join(ItemState, ItemState.content_id == ContentItem.id)
        .filter(_NO_DUP, ItemState.favorited_at.isnot(None), ItemState.favorited_at >= start_utc)
        .group_by("day")
        .all()
    )
    return {str(r.day): r.n for r in rows}


@router.get("/user-behavior-stats")
def get_user_behavior_stats(
    heatmap_days: int = Query(84, ge=1, le=365),
    trend_days: int = Query(7, ge=1, le=90),
    top_n: int = Query(5, ge=1, le=20),
    db: Session = Depends(get_db),
):
    tz_name = get_container_timezone_name()
    tz_param = bindparam("tz_name", value=tz_name, type_=String)

    overview = _query_behavior_overview(db)
    opened_heatmap_map = _daily_opened_counts(db, tz_param, heatmap_days)
    heatmap = [
        {"date": day, "opened_count": opened_heatmap_map.get(day, 0)}
        for day in get_local_date_range(heatmap_days)
    ]

    opened_trend_map = _daily_opened_counts(db, tz_param, trend_days)
    fav_trend_map = _daily_fav_counts(db, tz_param, trend_days)
    trend = [
        {
            "date": day,
            "opened_count": opened_trend_map.get(day, 0),
            "favorite_count": fav_trend_map.get(day, 0),
        }
        for day in get_local_date_range(trend_days)
    ]

    opened_sq = _first_opened_subquery(db)
    pref_rows = (
        db.query(
            ContentItem.source_id,
            func.count(ContentItem.id).label("opened_count"),
            func.sum(case((ItemState.favorited_at.isnot(None), 1), else_=0)).label("favorite_count"),
        )
        .select_from(ContentItem)
        .join(opened_sq, opened_sq.c.content_id == ContentItem.id)
        .outerjoin(ItemState, ItemState.content_id == ContentItem.id)
        .filter(_NO_DUP, ContentItem.source_id.isnot(None))
        .group_by(ContentItem.source_id)
        .order_by(func.count(ContentItem.id).desc())
        .limit(top_n)
        .all()
    )
    source_ids = [r.source_id for r in pref_rows]
    sources = (
        db.query(SourceConfig.id, SourceConfig.name).filter(SourceConfig.id.in_(source_ids)).all()
        if source_ids
        else []
    )
    name_map = {s.id: s.name for s in sources}
    source_preference = [
        {
            "source_id": r.source_id,
            "source_name": name_map.get(r.source_id, "未知数据源"),
            "opened_count": r.opened_count,
            "favorite_count": int(r.favorite_count or 0),
        }
        for r in pref_rows
    ]

    return {
        "code": 0,
        "data": {
            **overview,
            "heatmap": heatmap,
            "trend": trend,
            "source_preference": source_preference,
            "today": get_local_today(),
        },
        "message": "ok",
    }


@router.get("/recent-activity")
def get_recent_activity(
    limit: int = Query(10, ge=1, le=50),
    db: Session = Depends(get_db),
):
    executions = (
        db.query(PipelineExecution)
        .order_by(PipelineExecution.created_at.desc())
        .limit(limit)
        .all()
    )
    content_ids = {ex.content_id for ex in executions if ex.content_id}
    contents = (
        db.query(ContentItem.id, ContentItem.title).filter(ContentItem.id.in_(content_ids)).all()
        if content_ids
        else []
    )
    content_map = {c.id: c.title for c in contents}

    data = [
        {
            "id": ex.id,
            "content_id": ex.content_id,
            "content_title": content_map.get(ex.content_id),
            "template_name": ex.template_name,
            "status": ex.status,
            "trigger_source": ex.trigger_source,
            "current_step": ex.current_step,
            "total_steps": ex.total_steps,
            "started_at": ex.started_at.isoformat() if ex.started_at else None,
            "completed_at": ex.completed_at.isoformat() if ex.completed_at else None,
            "created_at": ex.created_at.isoformat() if ex.created_at else None,
        }
        for ex in executions
    ]
    return {"code": 0, "data": data, "message": "ok"}
