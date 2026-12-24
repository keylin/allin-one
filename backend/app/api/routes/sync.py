"""同步管理 API — 统一查询状态、初始化同步源、触发内置同步、SSE 进度、凭证绑定与外部推送落库（v2）"""

import asyncio
import json
import logging
import uuid
from collections import defaultdict
from typing import Any

from fastapi import APIRouter, Depends, Path, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from sqlalchemy import and_, exists, func
from sqlalchemy.orm import Session, aliased

from app.core.database import get_db
from app.models.content import ContentItem, ItemEvent, SourceConfig, SourceType
from app.models.credential import PlatformCredential
from app.models.source_types import (
    Runner,
    get_spec,
    push_types_for_domain,
    sync_panel_plugins,
)
from app.models.sync_progress import SyncTaskProgress
from app.schemas import error_response
from app.schemas.sync import (
    LinkCredentialRequest,
    SyncPluginStatus,
    SyncProgressEvent,
    SyncRunRequest,
    SyncRunResponse,
    SyncStatusResponse,
)
from app.services.film_library import IS_FILM, get_or_create_film_source
from app.services.sync import SYNC_FETCHERS
from app.services.sync.runner import SyncStartError, expire_stale_progress, run_push_sync, start_sync
from app.services.sync.upsert import upsert_bookmarks, upsert_ebooks, upsert_videos

logger = logging.getLogger(__name__)
router = APIRouter()

SYNC_PLUGINS = sync_panel_plugins()
_sync_locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)

_PLATFORM_NAMES = {
    SourceType.SYNC_EMBY.value: "Emby",
    SourceType.SYNC_SONGLOFT.value: "Songloft",
    SourceType.SYNC_BILIBILI.value: "Bilibili",
    SourceType.SYNC_WECHAT_READ.value: "微信读书",
    SourceType.SYNC_APPLE_BOOKS.value: "Apple Books",
    SourceType.SYNC_KINDLE.value: "Kindle",
    SourceType.SYNC_SAFARI_BOOKMARKS.value: "Safari 书签",
    SourceType.SYNC_CHROME_BOOKMARKS.value: "Chrome 书签",
}


def _platform_name(source_type: str) -> str:
    spec = get_spec(source_type)
    if spec and spec.panel and spec.panel.name:
        return spec.panel.name
    return _PLATFORM_NAMES.get(
        source_type, source_type.split(".")[-1].replace("_", " ").title()
    )


def _count_book_annotations(db: Session, source_ids: list[str]) -> int:
    if not source_ids:
        return 0
    retract_ev = aliased(ItemEvent)
    return (
        db.query(func.count(ItemEvent.id))
        .join(ContentItem, ContentItem.id == ItemEvent.content_id)
        .filter(
            ContentItem.source_id.in_(source_ids),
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


class SyncSetupRequest(BaseModel):
    source_type: str


class PushSyncRequest(BaseModel):
    source_id: str
    items: list[dict[str, Any]] | None = None
    books: list[dict[str, Any]] | None = None
    videos: list[dict[str, Any]] | None = None
    bookmarks: list[dict[str, Any]] | None = None


@router.get("/status")
def get_sync_status(db: Session = Depends(get_db)):
    """返回所有 sync 插件的配置状态与统计"""
    expire_stale_progress(db)

    sync_sources = (
        db.query(SourceConfig).filter(SourceConfig.source_type.like("sync.%")).all()
    )
    source_map = {s.source_type: s for s in sync_sources}

    last_sync_map = dict(
        db.query(
            SyncTaskProgress.source_id,
            func.max(func.coalesce(SyncTaskProgress.completed_at, SyncTaskProgress.created_at)),
        )
        .filter(SyncTaskProgress.status == "completed")
        .group_by(SyncTaskProgress.source_id)
        .all()
    )

    plugins = []
    for plugin in SYNC_PLUGINS:
        source = source_map.get(plugin["source_type"])
        if not source:
            fetcher_cls = SYNC_FETCHERS.get(plugin["source_type"])
            sync_options = fetcher_cls.get_sync_options() if fetcher_cls else []
            plugins.append(SyncPluginStatus(**plugin, sync_options=sync_options))
            continue

        total_items = (
            db.query(func.count(ContentItem.id))
            .filter(ContentItem.source_id == source.id)
            .scalar()
            or 0
        )
        stats: dict[str, Any] = {"total_items": total_items}

        if plugin["category"] == "ebook":
            stats["total_annotations"] = _count_book_annotations(db, [source.id])
        elif plugin["category"] == "film":
            in_emby = (
                db.query(func.count(ContentItem.id))
                .filter(
                    IS_FILM,
                    ContentItem.raw_data["emby"]["in_library"].astext == "true",
                )
                .scalar()
                or 0
            )
            stats["in_emby"] = in_emby
        elif plugin["category"] == "music":
            in_songloft = (
                db.query(func.count(ContentItem.id))
                .filter(
                    ContentItem.kind == "music",
                    ContentItem.raw_data["songloft"]["in_library"].astext == "true",
                )
                .scalar()
                or 0
            )
            stats["in_songloft"] = in_songloft

        last_sync = last_sync_map.get(source.id)
        if last_sync is None and plugin["sync_mode"] == "script":
            last_sync = source.last_collected_at

        credential_id = credential_name = credential_status = None
        if source.credential_id:
            cred = db.get(PlatformCredential, source.credential_id)
            if cred:
                credential_id = cred.id
                credential_name = cred.display_name
                credential_status = cred.status

        is_syncing = (
            db.query(SyncTaskProgress)
            .filter(
                SyncTaskProgress.source_id == source.id,
                SyncTaskProgress.status.in_(["pending", "running"]),
            )
            .first()
            is not None
        )

        fetcher_cls = SYNC_FETCHERS.get(plugin["source_type"])
        sync_options = fetcher_cls.get_sync_options() if fetcher_cls else []

        plugins.append(
            SyncPluginStatus(
                **plugin,
                configured=True,
                source_id=source.id,
                last_sync_at=last_sync.isoformat() if last_sync else None,
                stats=stats,
                credential_id=credential_id,
                credential_name=credential_name,
                credential_status=credential_status,
                is_syncing=is_syncing,
                sync_options=sync_options,
            )
        )

    return {
        "code": 0,
        "data": SyncStatusResponse(plugins=plugins).model_dump(),
        "message": "ok",
    }


@router.post("/setup")
def setup_sync_source(
    source_type: str | None = Query(None),
    body: SyncSetupRequest | None = None,
    db: Session = Depends(get_db),
):
    """统一初始化同步源（幂等创建 `sync.*` 类型的 SourceConfig）"""
    st = (body.source_type if body and body.source_type else source_type or "").strip()
    if not st:
        return error_response(400, "需要提供 source_type")

    spec = get_spec(st)
    if not spec or not spec.implemented or spec.runner not in (Runner.SYNCER, Runner.PUSH):
        return error_response(400, f"不支持或尚未实现的同步源类型: {st}")

    if st == SourceType.SYNC_EMBY.value:
        src = get_or_create_film_source(db, st)
        return {"code": 0, "data": {"source_id": src.id}, "message": "Emby 同步源已就绪"}

    existing = db.query(SourceConfig).filter(SourceConfig.source_type == st).first()
    if existing:
        return {
            "code": 0,
            "data": {"source_id": existing.id},
            "message": f"已存在 {_platform_name(st)} 同步源",
        }

    name = _platform_name(st)
    source = SourceConfig(
        id=uuid.uuid4().hex,
        name=name,
        source_type=st,
        schedule_enabled=False,
        schedule_mode="manual",
        is_active=True,
    )
    db.add(source)
    db.commit()
    logger.info(f"Created sync source: {source.id} ({st})")
    return {"code": 0, "data": {"source_id": source.id}, "message": f"{name} 同步源创建成功"}


@router.get("/push-status")
def get_push_sync_status(
    source_id: str | None = Query(None),
    domain: str | None = Query(None, description="ebook / video / bookmark"),
    db: Session = Depends(get_db),
):
    """查询外部推送同步源（Fountain / Apple Books 脚本等）状态"""
    if source_id:
        src = db.get(SourceConfig, source_id)
        sources = [src] if src and src.source_type.startswith("sync.") else []
    elif domain:
        allowed = push_types_for_domain(domain)
        sources = (
            db.query(SourceConfig).filter(SourceConfig.source_type.in_(allowed)).all()
            if allowed
            else []
        )
    else:
        sources = db.query(SourceConfig).filter(SourceConfig.source_type.like("sync.%")).all()

    if not sources:
        return {
            "code": 0,
            "data": {
                "source_id": None,
                "last_sync_at": None,
                "total_items": 0,
                "total_books": 0,
                "total_annotations": 0,
            },
            "message": "ok",
        }

    sids = [s.id for s in sources]
    total_items = (
        db.query(func.count(ContentItem.id)).filter(ContentItem.source_id.in_(sids)).scalar() or 0
    )
    total_annotations = _count_book_annotations(db, sids)
    last_sync = max((s.last_collected_at for s in sources if s.last_collected_at), default=None)
    last_sync_iso = (
        f"{last_sync.isoformat()}Z"
        if last_sync and not last_sync.isoformat().endswith(("Z", "+00:00"))
        else (last_sync.isoformat() if last_sync else None)
    )
    return {
        "code": 0,
        "data": {
            "source_id": sources[0].id,
            "last_sync_at": last_sync_iso,
            "total_items": total_items,
            "total_books": total_items,
            "total_annotations": total_annotations,
        },
        "message": "ok",
    }


@router.post("/push")
async def push_sync(body: PushSyncRequest, db: Session = Depends(get_db)):
    """统一外部推送落库端点（自动存 `captures` 原件后按源类型分发 upsert）"""
    source = db.get(SourceConfig, body.source_id)
    if not source:
        return error_response(404, "同步源不存在")

    spec = get_spec(source.source_type)
    if not spec or not spec.implemented or not spec.accepts_push:
        return error_response(400, f"数据源 {source.source_type} 不接受外部推送")

    lock = _sync_locks[body.source_id]
    if lock.locked():
        return error_response(409, "该数据源正在同步中，请稍后重试")

    raw_payload = body.model_dump(exclude_none=True)
    async with lock:
        if spec.domain == "ebook":
            payload_items = body.books if body.books is not None else (body.items or [])
            stats = run_push_sync(db, source, upsert_ebooks, payload_items, raw_payload=raw_payload)
        elif spec.domain == "video":
            payload_items = body.videos if body.videos is not None else (body.items or [])
            stats = run_push_sync(db, source, upsert_videos, payload_items, raw_payload=raw_payload)
        elif spec.domain == "bookmark":
            payload_items = body.bookmarks if body.bookmarks is not None else (body.items or [])
            stats = run_push_sync(db, source, upsert_bookmarks, payload_items, raw_payload=raw_payload)
        else:
            return error_response(400, f"未知推送领域: {spec.domain}")

    return {"code": 0, "data": stats, "message": "同步完成"}


@router.post("/run/{source_type:path}")
async def trigger_sync(
    source_type: str = Path(...),
    body: SyncRunRequest = SyncRunRequest(),
    db: Session = Depends(get_db),
):
    """触发内置同步任务"""
    source = db.query(SourceConfig).filter(SourceConfig.source_type == source_type).first()
    if not source:
        return error_response(404, f"同步源 {source_type} 未初始化，请先初始化")

    try:
        progress = await start_sync(db, source, body.options or None, trigger="manual")
    except SyncStartError as e:
        return error_response(e.code, e.message)

    return {
        "code": 0,
        "data": SyncRunResponse(progress_id=progress.id, source_id=source.id).model_dump(),
        "message": "同步任务已创建",
    }


@router.get("/progress/{progress_id}")
async def stream_progress(
    progress_id: str = Path(...),
    db: Session = Depends(get_db),
):
    """SSE 进度流 — 轮询 SyncTaskProgress 表"""
    progress = db.get(SyncTaskProgress, progress_id)
    if not progress:
        return error_response(404, "进度记录不存在")

    async def event_generator():
        last_updated = None
        terminal_sent = False

        while not terminal_sent:
            db.expire_all()
            p = db.get(SyncTaskProgress, progress_id)
            if not p:
                yield f"data: {json.dumps({'error': 'not_found'})}\n\n"
                break

            current_updated = p.updated_at
            if current_updated != last_updated:
                last_updated = current_updated
                result_data = p.result_data if isinstance(p.result_data, (dict, list)) else None
                event = SyncProgressEvent(
                    status=p.status,
                    phase=p.phase,
                    message=p.message,
                    current=p.current or 0,
                    total=p.total or 0,
                    result_data=result_data,
                    error_message=p.error_message,
                )
                yield f"data: {json.dumps(event.model_dump(), ensure_ascii=False)}\n\n"
                if p.status in ("completed", "failed"):
                    terminal_sent = True
                    yield "data: [DONE]\n\n"
                    break

            await asyncio.sleep(1)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.post("/link-credential")
def link_credential(
    body: LinkCredentialRequest,
    db: Session = Depends(get_db),
):
    """绑定凭证到同步源"""
    source = db.query(SourceConfig).filter(SourceConfig.source_type == body.source_type).first()
    if not source:
        return error_response(404, f"同步源 {body.source_type} 未初始化")

    credential = db.get(PlatformCredential, body.credential_id)
    if not credential:
        return error_response(404, "凭证不存在")

    source.credential_id = credential.id
    db.commit()
    logger.info(f"Linked credential {credential.display_name} to source {source.source_type}")
    return {
        "code": 0,
        "data": {"source_id": source.id, "credential_id": credential.id},
        "message": f"已绑定凭证: {credential.display_name}",
    }
