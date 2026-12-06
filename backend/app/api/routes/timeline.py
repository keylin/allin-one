"""穿越（按日回看）API `/api/timeline`（goal/50-用例 §1.1, D29; DM §9）

上半区: 当天本地日内的有效事件（已折叠 amend / retract）+ 当天产出/入藏的个人条目，按 `kinds.timeline` 渲染。
下半区: 当天 `data_points` 按 `series_registry` 的聚合方式日聚合。

时间口径:
  - `content_items.published_at/collected_at`、`item_events.at`、`data_points.ts` 均为 UTC naive。
  - 精度为 year / month / release 的事件（如只记到年份的观影）不归入任何具体日期。
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from fastapi import APIRouter, Depends, Query
from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.timezone_utils import get_container_timezone_name, get_local_day_boundaries, get_local_today
from app.models.content import Asset, ContentItem, DataPoint, ItemEvent, SourceConfig
from app.models.kinds import KINDS, ContentKind, get_kind_spec
from app.models.series_registry import get_series_spec
from app.schemas import error_response
from app.services.item_events import resolve_effective_events

router = APIRouter()

_COARSE_PRECISIONS = ("year", "month", "release")
_CONTROL_TYPES = ("amend", "retract")
# 信息流采集条目单独计数（可展开），不混入「个人痕迹」
_STREAM_KINDS = (ContentKind.POST.value,)


def _personal_kinds() -> list[str]:
    return [k for k in KINDS if k not in _STREAM_KINDS]


def _local_date_expr(col):
    """UTC naive 列 → 容器时区本地日期（PostgreSQL）"""
    tz = get_container_timezone_name()
    return func.date(func.timezone(tz, func.timezone("UTC", col)))


def _validate_date(date: str | None) -> str | None:
    if not date:
        return get_local_today()
    try:
        datetime.strptime(date, "%Y-%m-%d")
    except ValueError:
        return None
    return date


def _cover_map(db: Session, item_ids: list[str]) -> dict[str, str]:
    if not item_ids:
        return {}
    rows = (
        db.query(Asset.content_id, Asset.id, Asset.role, Asset.state, Asset.source_url, Asset.mime)
        .filter(Asset.content_id.in_(item_ids), Asset.role.in_(("cover", "poster", "inline")))
        .all()
    )
    rank = {"poster": 0, "cover": 1, "inline": 2}
    best: dict[str, tuple[int, str]] = {}
    for r in rows:
        if r.role == "inline" and not (r.mime or "").startswith("image/"):
            continue
        url = f"/api/assets/{r.id}" if r.state == "landed" else r.source_url
        if not url:
            continue
        cur = best.get(r.content_id)
        if cur is None or rank[r.role] < cur[0]:
            best[r.content_id] = (rank[r.role], url)
    return {cid: v[1] for cid, v in best.items()}


def _item_brief(item: ContentItem, source_names: dict[str, str], covers: dict[str, str]) -> dict[str, Any]:
    spec = get_kind_spec(item.kind)
    raw = item.raw_data if isinstance(item.raw_data, dict) else {}
    cover = covers.get(item.id) or raw.get("cover_url") or raw.get("pic")
    if not cover and item.kind == ContentKind.FILM.value and raw.get("poster_path"):
        cover = f"https://image.tmdb.org/t/p/w185{raw['poster_path']}"
    body = (item.body or "").strip()
    return {
        "id": item.id,
        "kind": item.kind,
        "kind_label": spec.label if spec else item.kind,
        "timeline_mode": spec.timeline if spec else "card",
        "title": item.title,
        "author": item.author,
        "url": item.url,
        "source_name": source_names.get(item.source_id or ""),
        "cover_url": cover,
        "excerpt": body[:240] if body else None,
        "body": body if item.kind in (ContentKind.BRIEF.value, ContentKind.NOTE.value) else None,
        "subtype": raw.get("subtype") if item.kind == ContentKind.BRIEF.value else None,
        "published_at": item.published_at.isoformat() if item.published_at else None,
        "collected_at": item.collected_at.isoformat() if item.collected_at else None,
    }


def _source_names(db: Session, items: list[ContentItem]) -> dict[str, str]:
    sids = {i.source_id for i in items if i.source_id}
    if not sids:
        return {}
    return {sid: name for sid, name in db.query(SourceConfig.id, SourceConfig.name).filter(SourceConfig.id.in_(sids)).all()}


def _aggregate(values: list[float], how: str) -> Any:
    if not values:
        return None
    if how == "avg":
        return round(sum(values) / len(values), 4)
    if how == "sum":
        return round(sum(values), 4)
    if how == "min":
        return min(values)
    if how == "max":
        return max(values)
    if how == "ohlc":
        return {"open": values[0], "high": max(values), "low": min(values), "close": values[-1]}
    return values[-1]  # last


def _day_events(db: Session, day_start: datetime, day_end: datetime) -> list:
    """当天有效事件：先按 at 粗筛候选内容，再取这些内容的全部事件折叠 amend/retract 后二次过滤"""
    candidate_cids = [
        cid
        for (cid,) in db.query(ItemEvent.content_id)
        .filter(ItemEvent.at >= day_start, ItemEvent.at < day_end, ~ItemEvent.type.in_(_CONTROL_TYPES))
        .distinct()
        .all()
    ]
    # amend 可能把别的日子的事件改到今天：也纳入 amend 本身落在今天的目标内容
    amended_cids = [
        cid
        for (cid,) in db.query(ItemEvent.content_id)
        .filter(ItemEvent.type == "amend", ItemEvent.at >= day_start, ItemEvent.at < day_end)
        .distinct()
        .all()
    ]
    cids = list({*candidate_cids, *amended_cids})
    if not cids:
        return []
    raw = db.query(ItemEvent).filter(ItemEvent.content_id.in_(cids)).all()
    by_cid: dict[str, list[ItemEvent]] = {}
    for ev in raw:
        by_cid.setdefault(ev.content_id, []).append(ev)
    out = []
    for evs in by_cid.values():
        for e in resolve_effective_events(evs):
            if e.at is None or not (day_start <= e.at < day_end):
                continue
            if e.precision in _COARSE_PRECISIONS:
                continue
            out.append(e)
    out.sort(key=lambda e: (e.at, e.created_at))
    return out


@router.get("")
def get_timeline(
    date: str | None = Query(None, description="YYYY-MM-DD（容器本地日期），默认今天"),
    include_feed_posts: bool = Query(False, description="是否展开当天信息流采集条目"),
    feed_limit: int = Query(200, ge=1, le=1000),
    db: Session = Depends(get_db),
):
    day = _validate_date(date)
    if day is None:
        return error_response(400, f"日期格式错误: {date}，应为 YYYY-MM-DD")
    day_start, day_end = get_local_day_boundaries(day)

    # ── 上半区 1: 有效事件 ──
    events = _day_events(db, day_start, day_end)

    # ── 上半区 2: 当天产出 / 入藏的个人条目 ──
    anchor = func.coalesce(ContentItem.published_at, ContentItem.collected_at)
    personal_items = (
        db.query(ContentItem)
        .filter(ContentItem.kind.in_(_personal_kinds()), anchor >= day_start, anchor < day_end)
        .order_by(anchor.asc())
        .limit(500)
        .all()
    )

    feed_q = db.query(ContentItem).filter(
        ContentItem.kind.in_(_STREAM_KINDS),
        ContentItem.collected_at >= day_start,
        ContentItem.collected_at < day_end,
    )
    feed_count = feed_q.count()
    feed_items = (
        feed_q.order_by(ContentItem.collected_at.desc()).limit(feed_limit).all() if include_feed_posts else []
    )

    event_cids = {e.content_id for e in events}
    known = {i.id: i for i in [*personal_items, *feed_items]}
    missing = [cid for cid in event_cids if cid not in known]
    if missing:
        for it in db.query(ContentItem).filter(ContentItem.id.in_(missing)).all():
            known[it.id] = it

    all_items = list(known.values())
    names = _source_names(db, all_items)
    covers = _cover_map(db, [i.id for i in all_items])
    briefs = {i.id: _item_brief(i, names, covers) for i in all_items}

    serialized_events = []
    for e in events:
        meta = e.meta or {}
        serialized_events.append(
            {
                "id": e.id,
                "type": e.type,
                "at": e.at.isoformat() if e.at else None,
                "precision": e.precision,
                "text": e.text,
                "note": e.note,
                "location": e.location,
                "origin": e.origin,
                "meta": meta,
                "item": briefs.get(e.content_id),
            }
        )

    # ── 下半区: data_points 日聚合 ──
    points = (
        db.query(DataPoint.series, DataPoint.ts, DataPoint.value)
        .filter(DataPoint.ts >= day_start, DataPoint.ts < day_end)
        .order_by(DataPoint.series.asc(), DataPoint.ts.asc())
        .all()
    )
    by_series: dict[str, list[tuple[datetime, float | None]]] = {}
    for s, ts, v in points:
        by_series.setdefault(s, []).append((ts, v))
    series_out = []
    for s, pts in by_series.items():
        spec = get_series_spec(s)
        how = spec.aggregation if spec else "last"
        vals = [v for _, v in pts if v is not None]
        series_out.append(
            {
                "series": s,
                "label": spec.label if spec else s,
                "unit": spec.unit if spec else "",
                "domain": spec.domain if spec else s.split(".", 1)[0],
                "aggregation": how,
                "value": _aggregate(vals, how),
                "count": len(pts),
                "points": [{"ts": ts.isoformat(), "value": v} for ts, v in pts],
            }
        )
    series_out.sort(key=lambda x: (x["domain"], x["series"]))

    prev_day, next_day = _neighbor_active_dates(db, day)

    return {
        "code": 0,
        "data": {
            "date": day,
            "timezone": get_container_timezone_name(),
            "summary": {
                "events": len(serialized_events),
                "items": len(personal_items),
                "feed_posts": feed_count,
                "series": len(series_out),
                "points": len(points),
            },
            "events": serialized_events,
            "items": [briefs[i.id] for i in personal_items],
            "feed_posts": [briefs[i.id] for i in feed_items],
            "feed_posts_count": feed_count,
            "data_points": series_out,
            "prev_active_date": prev_day,
            "next_active_date": next_day,
        },
        "message": "ok",
    }


def _activity_date_queries(db: Session):
    """三类「有痕迹」口径：有效粒度事件、个人条目、时序点（信息流采集不算个人痕迹）"""
    ev_d = _local_date_expr(ItemEvent.at)
    ev_q = db.query(ev_d.label("d")).filter(
        ItemEvent.at.isnot(None),
        ~ItemEvent.type.in_(_CONTROL_TYPES),
        or_(ItemEvent.precision.is_(None), ~ItemEvent.precision.in_(_COARSE_PRECISIONS)),
    )
    anchor = func.coalesce(ContentItem.published_at, ContentItem.collected_at)
    it_d = _local_date_expr(anchor)
    it_q = db.query(it_d.label("d")).filter(ContentItem.kind.in_(_personal_kinds()), anchor.isnot(None))
    dp_d = _local_date_expr(DataPoint.ts)
    dp_q = db.query(dp_d.label("d"))
    return (ev_d, ev_q), (it_d, it_q), (dp_d, dp_q)


def _neighbor_active_dates(db: Session, day: str) -> tuple[str | None, str | None]:
    target = datetime.strptime(day, "%Y-%m-%d").date()
    prevs, nexts = [], []
    for expr, q in _activity_date_queries(db):
        p = q.filter(expr < target).with_entities(func.max(expr)).scalar()
        n = q.filter(expr > target).with_entities(func.min(expr)).scalar()
        if p:
            prevs.append(p)
        if n:
            nexts.append(n)
    return (
        max(prevs).isoformat() if prevs else None,
        min(nexts).isoformat() if nexts else None,
    )


@router.get("/active-dates")
def get_active_dates(
    month: str | None = Query(None, description="YYYY-MM，默认本月"),
    db: Session = Depends(get_db),
):
    """某月每天的痕迹计数（日历打点用）"""
    m = month or get_local_today()[:7]
    try:
        first = datetime.strptime(m, "%Y-%m").date()
    except ValueError:
        return error_response(400, f"月份格式错误: {month}，应为 YYYY-MM")
    nxt = (first.replace(day=28) + timedelta(days=4)).replace(day=1)

    out: dict[str, dict[str, int]] = {}
    labels = ("events", "items", "points")
    for label, (expr, q) in zip(labels, _activity_date_queries(db)):
        rows = (
            q.filter(expr >= first, expr < nxt)
            .with_entities(expr.label("d"), func.count().label("n"))
            .group_by(expr)
            .all()
        )
        for d, n in rows:
            slot = out.setdefault(d.isoformat(), {k: 0 for k in labels})
            slot[label] = int(n)
    return {"code": 0, "data": {"month": m, "dates": dict(sorted(out.items()))}, "message": "ok"}
