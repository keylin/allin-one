"""音乐资料库路由（D43）—— /api/music

列表/分面/详情/统计/信号。标记走通用 /api/content/{id}/mark（set:favorite/rating/tags）。
封面走内容寻址 /api/assets/blob/<sha256>（鉴权豁免现成，列表返回 cover_src；同字节共享 URL，浏览器缓存去重）。
浏览零外部调用：全部读本地库与已落地资源。
"""

from __future__ import annotations

from collections import Counter

import sqlalchemy as sa
from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.models.content import Asset, ContentItem, ItemEvent, ItemState
from app.models.kinds import ContentKind
from app.schemas import error_response
from app.services.item_events import resolve_effective_events
from app.services.music_library import serialize_music
from app.services.music_signals import compute_music_signals
from app.services.search_service import apply_search_filter
from app.services import songloft_manage as manage
from pydantic import BaseModel

router = APIRouter()

_PLAY_COUNT_EXPR = sa.literal_column(
    "COALESCE(("
    "SELECT SUM((elem->>'play_count')::int) "
    "FROM jsonb_array_elements("
    "CASE WHEN jsonb_typeof(content_items.raw_data->'songloft'->'contexts') = 'array' "
    "THEN content_items.raw_data->'songloft'->'contexts' ELSE '[]'::jsonb END"
    ") AS elem"
    "), 0)"
)

# 每个排序都以唯一键 id 收尾：排序键有并列（同名曲目/同艺人/大量 null last_played）时，
# PG 对并列行的顺序跨 LIMIT/OFFSET 查询不保证稳定，翻页会重复/丢条（2026-12-20 实测复现）。
_SORTS = {
    "last_played": lambda q: q.order_by(
        ContentItem.raw_data["songloft"]["last_played_at"].astext.desc().nulls_last(),
        ContentItem.title.asc(), ContentItem.id.asc()),
    "play_count": lambda q: q.order_by(
        _PLAY_COUNT_EXPR.desc(),
        ContentItem.raw_data["songloft"]["last_played_at"].astext.desc().nulls_last(),
        ContentItem.id.asc()),
    "rating": lambda q: q.order_by(
        ItemState.rating.desc().nulls_last(),
        _PLAY_COUNT_EXPR.desc(),
        ContentItem.id.asc()),
    "added": lambda q: q.order_by(ContentItem.collected_at.desc(), ContentItem.id.desc()),
    "title": lambda q: q.order_by(ContentItem.title.asc(), ContentItem.id.asc()),
    "artist": lambda q: q.order_by(
        ContentItem.author.asc().nulls_last(), ContentItem.title.asc(), ContentItem.id.asc()),
}


def _cover_map(db: Session, cids: list[str]) -> dict[str, str]:
    """content_id → 封面可直读 URL。优先内容寻址 /api/assets/blob/<sha256>：
    同字节图片跨曲目共用一个 URL（曲库 1305 行仅 ~4 种字节），浏览器缓存天然去重。"""
    if not cids:
        return {}
    return {
        a.content_id: f"/api/assets/blob/{a.path}" if a.path else f"/api/assets/{a.id}"
        for a in db.query(Asset).filter(
            Asset.content_id.in_(cids), Asset.role == "cover", Asset.state == "landed"
        ).all()
    }


@router.get("/")
def list_music(
    q: str = "",
    artist: str = "",
    album: str = "",
    genre: str = "",
    decade: int = Query(0, ge=0),
    tag: str = "",
    min_rating: int = Query(0, ge=0, le=10),
    scope: str = "",
    in_library: str = "",
    favorited: bool = False,
    sort: str = "last_played",
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=500),
    db: Session = Depends(get_db),
):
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
    if decade:
        query = query.filter(
            ContentItem.raw_data["year"].astext.cast(sa.Integer) >= decade,
            ContentItem.raw_data["year"].astext.cast(sa.Integer) < decade + 10,
        )
    if tag:
        query = query.filter(ItemState.tags.any(tag))
    if min_rating > 0:
        query = query.filter(ItemState.rating >= min_rating)
    if scope == "in_library":
        query = query.filter(ContentItem.raw_data["songloft"]["in_library"].astext == "true")
    elif scope == "removed":
        query = query.filter(
            sa.or_(ContentItem.raw_data["source"].astext.is_(None), ContentItem.raw_data["source"].astext != "manual"),
            sa.or_(
                ContentItem.raw_data["songloft"]["in_library"].astext.is_(None),
                ContentItem.raw_data["songloft"]["in_library"].astext != "true",
            ),
        )
    elif scope == "manual":
        query = query.filter(ContentItem.raw_data["source"].astext == "manual")
    elif in_library.lower() == "true":
        query = query.filter(ContentItem.raw_data["songloft"]["in_library"].astext == "true")
    elif in_library.lower() == "false":
        query = query.filter(
            sa.or_(
                ContentItem.raw_data["songloft"]["in_library"].astext.is_(None),
                ContentItem.raw_data["songloft"]["in_library"].astext != "true",
            )
        )
    if favorited:
        query = query.filter(ItemState.favorited_at.isnot(None))
    if q:
        query = apply_search_filter(query, q, kinds=[ContentKind.MUSIC.value], hide_promoted_post=False)

    total = query.count()
    order = _SORTS.get(sort, _SORTS["last_played"])
    rows = order(query).offset((page - 1) * page_size).limit(page_size).all()
    covers = _cover_map(db, [c.id for c, _ in rows])
    base_url = manage.get_songloft_base_url(db)
    data = []
    for c, st in rows:
        d = serialize_music(c, state=st, songloft_base_url=base_url)
        d["cover_src"] = covers.get(c.id)
        data.append(d)
    return {"code": 0, "data": data, "total": total, "page": page, "page_size": page_size, "message": "ok"}


@router.get("/facets")
def music_facets(db: Session = Depends(get_db)):
    items = (
        db.query(ContentItem.raw_data, ItemState.tags, ItemState.rating)
        .outerjoin(ItemState, ItemState.content_id == ContentItem.id)
        .filter(ContentItem.kind == ContentKind.MUSIC.value)
        .all()
    )
    artists, albums, genres, decades, tags = Counter(), Counter(), Counter(), Counter(), Counter()
    n_in_lib = n_removed = n_manual = n_rated = 0
    for raw, st_tags, st_rating in items:
        raw = raw if isinstance(raw, dict) else {}
        if raw.get("artist"):
            artists[raw["artist"]] += 1
        if raw.get("album"):
            albums[raw["album"]] += 1
        if raw.get("genre"):
            genres[raw["genre"]] += 1
        y = raw.get("year")
        if isinstance(y, int) and y > 0:
            decades[(y // 10) * 10] += 1
        for t in st_tags or []:
            if t:
                tags[t] += 1
        if st_rating:
            n_rated += 1
        if raw.get("source") == "manual":
            n_manual += 1
        elif (raw.get("songloft") or {}).get("in_library", True):
            n_in_lib += 1
        else:
            n_removed += 1
    fmt = lambda c: [{"value": v, "count": n} for v, n in c.most_common()]  # noqa: E731
    return {"code": 0, "data": {
        "artists": fmt(artists), "albums": fmt(albums),
        "genres": fmt(genres), "decades": sorted(fmt(decades), key=lambda x: x["value"]),
        "tags": fmt(tags),
        "counts": {"in_library": n_in_lib, "removed": n_removed, "manual": n_manual, "rated": n_rated},
    }, "message": "ok"}


@router.get("/stats")
def music_stats(db: Session = Depends(get_db)):
    base = db.query(ContentItem).filter(ContentItem.kind == ContentKind.MUSIC.value)
    total = base.count()
    in_lib = base.filter(ContentItem.raw_data["songloft"]["in_library"].astext == "true").count()
    manual_cnt = base.filter(ContentItem.raw_data["source"].astext == "manual").count()
    played = (
        db.query(ItemEvent)
        .filter(ItemEvent.type == "played", ItemEvent.origin == "sync:songloft")
        .count()
    )
    favs = (
        db.query(ItemState)
        .join(ContentItem, ContentItem.id == ItemState.content_id)
        .filter(ContentItem.kind == ContentKind.MUSIC.value, ItemState.favorited_at.isnot(None))
        .count()
    )
    return {"code": 0, "data": {
        "tracks_total": total, "in_library": in_lib,
        "manual": manual_cnt, "removed": max(0, total - in_lib - manual_cnt),
        "played_events": played, "favorited": favs,
        "songloft_base_url": manage.get_songloft_base_url(db),
    }, "message": "ok"}


@router.get("/signals")
def music_signals(
    window_days: int = Query(30, ge=1, le=365),
    content_id: str = "",
    db: Session = Depends(get_db),
):
    return {"code": 0, "data": compute_music_signals(db, window_days, content_id or None), "message": "ok"}


# ---- 基本曲库管理（D48：写穿源层 + 记录层；红线见 songloft_manage）----

class MetaEditRequest(BaseModel):
    # 同步曲目可写范围 = Songloft PUT 实际持久化的三字段（D48a）；手工记录额外支持 year/genre 本地编辑
    title: str | None = None
    artist: str | None = None
    album: str | None = None
    year: int | None = None
    genre: str | None = None


class ManualCreateRequest(BaseModel):
    title: str
    artist: str | None = None
    album: str | None = None
    year: int | None = None
    genre: str | None = None


class BatchRemoveRequest(BaseModel):
    content_ids: list[str]


def _manage_err(e: manage.ManagementError):
    return error_response(e.code, str(e))


@router.put("/{content_id}/meta")
async def edit_music_meta(content_id: str, body: MetaEditRequest, db: Session = Depends(get_db)):
    item = db.get(ContentItem, content_id)
    if not item or item.kind != ContentKind.MUSIC.value:
        return error_response(404, "曲目不存在")
    try:
        data = await manage.edit_meta(db, item, body.model_dump(exclude_unset=True))
    except manage.ManagementError as e:
        return _manage_err(e)
    return {"code": 0, "data": data, "message": "ok"}


@router.post("/{content_id}/remove")
async def remove_music(content_id: str, db: Session = Depends(get_db)):
    item = db.get(ContentItem, content_id)
    if not item or item.kind != ContentKind.MUSIC.value:
        return error_response(404, "曲目不存在")
    try:
        data = await manage.remove_items(db, [item])
    except manage.ManagementError as e:
        return _manage_err(e)
    return {"code": 0, "data": data, "message": "ok"}


@router.post("/batch-remove")
async def batch_remove_music(body: BatchRemoveRequest, db: Session = Depends(get_db)):
    items = db.query(ContentItem).filter(ContentItem.id.in_(body.content_ids)).all()
    try:
        data = await manage.remove_items(db, items)
    except manage.ManagementError as e:
        return _manage_err(e)
    return {"code": 0, "data": data, "message": "ok"}


@router.post("/manual")
def create_manual_music(body: ManualCreateRequest, db: Session = Depends(get_db)):
    try:
        item = manage.create_manual(db, body.model_dump(exclude_none=True))
    except manage.ManagementError as e:
        return _manage_err(e)
    return {"code": 0, "data": serialize_music(item), "message": "ok"}


@router.delete("/manual/{content_id}")
def delete_manual_music(content_id: str, db: Session = Depends(get_db)):
    item = db.get(ContentItem, content_id)
    if not item or item.kind != ContentKind.MUSIC.value:
        return error_response(404, "曲目不存在")
    try:
        n = manage.delete_manual(db, item)
    except manage.ManagementError as e:
        return _manage_err(e)
    return {"code": 0, "data": {"deleted": n}, "message": "ok"}


@router.get("/playlists")
async def music_playlists(db: Session = Depends(get_db)):
    try:
        data = await manage.list_playlists(db)
    except manage.ManagementError as e:
        return _manage_err(e)
    return {"code": 0, "data": data, "message": "ok"}


@router.get("/playlists/{pid}/songs")
async def music_playlist_songs(pid: int, db: Session = Depends(get_db)):
    try:
        data = await manage.playlist_songs(db, pid)
    except manage.ManagementError as e:
        return _manage_err(e)
    return {"code": 0, "data": data, "message": "ok"}


@router.get("/{content_id}")
def music_detail(content_id: str, db: Session = Depends(get_db)):
    item = db.get(ContentItem, content_id)
    if not item or item.kind != ContentKind.MUSIC.value:
        return error_response(404, "曲目不存在")
    st = db.get(ItemState, content_id)
    d = serialize_music(item, state=st, songloft_base_url=manage.get_songloft_base_url(db))
    covers = _cover_map(db, [content_id])
    d["cover_src"] = covers.get(content_id)
    evs = (
        db.query(ItemEvent)
        .filter(ItemEvent.content_id == content_id, ItemEvent.type == "played")
        .order_by(ItemEvent.at.desc().nulls_last())
        .limit(100)
        .all()
    )
    eff = [e for e in resolve_effective_events(evs) if e.type == "played"][:20]
    d["recent_plays"] = [{
        "at": e.at.isoformat() if e.at else None,
        "outcome": (e.meta or {}).get("outcome"),
        "listened_s": (e.meta or {}).get("duration"),
        "device": (e.meta or {}).get("device"),
        "context": (e.meta or {}).get("context"),
    } for e in eff]
    return {"code": 0, "data": d, "message": "ok"}
