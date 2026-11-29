"""共享同步写入逻辑（v2 模型）—— 统一写入 `captures`、`content_items`、`assets`、`item_events`、`item_states`

规则出处:
  - D18（关于我的数据存 captures 原件）
  - D22, D33（B 站三种同步均产出 post：动态不存原件；历史存原件+派生 played 与观测进度；收藏夹存原件+set:favorite 同步级不晋升）
  - D15, D26（电子书进度写观测字段，划线/想法写 highlight/note 事件；书签写 bookmark 条目）
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timezone

from sqlalchemy.orm import Session

from app.core.time import utcnow
from app.models.content import ContentItem, ItemEvent, PipelineItemStatus, SourceConfig
from app.models.kinds import ContentKind
from app.services.blob_store import register_referenced_asset
from app.services.item_events import (
    append_event,
    retract_event,
    set_attitude,
    update_observation,
)
from app.services.media_detection import detect_media_for_content

logger = logging.getLogger(__name__)


def _parse_iso(val: str | None) -> datetime | None:
    if not val:
        return None
    try:
        return datetime.fromisoformat(str(val).replace("Z", "+00:00")).replace(tzinfo=None)
    except ValueError:
        return None


def _parse_epoch_or_iso(val) -> datetime | None:
    if val is None or val == "" or val == 0:
        return None
    if isinstance(val, (int, float)):
        return datetime.fromtimestamp(float(val), tz=timezone.utc).replace(tzinfo=None)
    s = str(val).strip()
    if s.isdigit():
        return datetime.fromtimestamp(int(s), tz=timezone.utc).replace(tzinfo=None)
    return _parse_iso(s)


def upsert_videos(
    db: Session,
    source: SourceConfig,
    videos: list[dict],
    *,
    capture_id: str | None = None,
    sync_type: str | None = None,
) -> dict:
    """B 站或外部推送的视频同步 —— 统一产出 `post` 条目（D22, D33）"""
    platform_key = source.source_type.removeprefix("sync.")
    origin = f"sync:{platform_key}"
    new_videos = 0
    updated_videos = 0

    for video_data in videos:
        external_id = video_data.get("external_id") or video_data.get("bvid", "")
        if not external_id:
            continue

        content = (
            db.query(ContentItem)
            .filter(
                ContentItem.source_id == source.id,
                ContentItem.external_id == external_id,
            )
            .first()
        )
        content_url = video_data.get("url") or f"https://www.bilibili.com/video/{external_id}"
        extra = video_data.get("extra") if isinstance(video_data.get("extra"), dict) else {}
        is_history = sync_type == "history" or "view_at" in extra or video_data.get("view_at") is not None

        is_new = content is None
        if is_new:
            content = ContentItem(
                kind=ContentKind.POST.value,
                id=uuid.uuid4().hex,
                source_id=source.id,
                capture_id=capture_id,
                external_id=external_id,
                title=video_data.get("title", "") or external_id,
                author=video_data.get("author"),
                url=content_url,
                body=extra.get("desc") or video_data.get("description"),
                pipeline_status=PipelineItemStatus.READY.value,
            )
            db.add(content)
            new_videos += 1
        else:
            content.title = video_data.get("title") or content.title
            if video_data.get("author"):
                content.author = video_data["author"]
            if video_data.get("url"):
                content.url = video_data["url"]
            if capture_id:
                content.capture_id = capture_id
            content.updated_at = utcnow()
            updated_videos += 1

        content.raw_data = {**video_data, "source": platform_key}

        # D22: 修正现状把历史观看时间写进 published_at 的错误 —— 仅非历史模式或显式 pubtime 才写 published_at
        if not is_history and video_data.get("published_at"):
            pub_dt = _parse_iso(video_data.get("published_at"))
            if pub_dt:
                content.published_at = pub_dt

        db.flush()

        # 登记视频主媒体 enclosure 与封面 cover（referenced）
        meta = {}
        if video_data.get("duration") is not None:
            meta["duration"] = video_data["duration"]
        if video_data.get("cover_url"):
            meta["cover_url"] = video_data["cover_url"]
            register_referenced_asset(
                db,
                content.id,
                role="cover",
                source_url=video_data["cover_url"],
                mime="image/jpeg",
            )

        detected = detect_media_for_content(content_url, extra)
        if detected:
            for det in detected:
                register_referenced_asset(
                    db,
                    content.id,
                    role="enclosure",
                    source_url=det.original_url,
                    mime="video/mp4" if det.media_type == "video" else "audio/mpeg",
                    meta=meta or None,
                )
        else:
            register_referenced_asset(
                db,
                content.id,
                role="enclosure",
                source_url=content_url,
                mime="video/mp4",
                meta=meta or None,
            )

        # 历史模式: 派生 played 事件 + 观测播放进度（D22）
        view_ts = extra.get("view_at") or video_data.get("view_at")
        if is_history:
            played_at = _parse_epoch_or_iso(view_ts) or _parse_iso(video_data.get("published_at")) or utcnow()
            append_event(
                db,
                content.id,
                "played",
                origin=origin,
                at=played_at,
                precision="exact",
                external_id=f"history:{external_id}:{view_ts or played_at.isoformat()}",
                capture_id=capture_id,
                meta={"position": video_data.get("playback_position", 0)},
            )

        pos = video_data.get("playback_position")
        dur = video_data.get("duration")
        if pos is not None and pos > 0:
            prog = round(min(float(pos) / float(dur), 1.0), 4) if dur and float(dur) > 0 else None
            update_observation(
                db,
                content.id,
                progress=prog,
                position={"seconds": int(pos), "duration": dur},
            )

        # 收藏夹模式: 平台表态 set:favorite（origin=sync:*, 不触发晋升，D22）
        if video_data.get("is_favorited"):
            fav_dt = _parse_epoch_or_iso(extra.get("fav_time")) or utcnow()
            set_attitude(
                db,
                content,
                "favorite",
                True,
                origin=origin,
                capture_id=capture_id,
                at=fav_dt,
            )

    source.last_collected_at = utcnow()
    db.commit()
    return {"new_videos": new_videos, "updated_videos": updated_videos}


def upsert_ebooks(
    db: Session,
    source: SourceConfig,
    books: list[dict],
    *,
    capture_id: str | None = None,
) -> dict:
    """图书与标注同步 —— 写入 `book` 条目、观测进度与 `highlight` / `note` / `finished` 事件（D15, D26）"""
    platform_key = source.source_type.removeprefix("sync.")
    origin = f"sync:{platform_key}"
    new_books = updated_books = new_annotations = updated_annotations = deleted_annotations = 0

    for book_data in books:
        external_id = book_data.get("external_id") or book_data.get("asset_id", "")
        if not external_id:
            continue

        content = (
            db.query(ContentItem)
            .filter(
                ContentItem.source_id == source.id,
                ContentItem.external_id == external_id,
            )
            .first()
        )
        is_new_book = content is None
        if is_new_book:
            content = ContentItem(
                kind=ContentKind.BOOK.value,
                id=uuid.uuid4().hex,
                source_id=source.id,
                capture_id=capture_id,
                external_id=external_id,
                title=book_data.get("title", "") or external_id,
                author=book_data.get("author"),
                pipeline_status=PipelineItemStatus.READY.value,
                url=book_data.get("url") or f"{platform_key}://asset/{external_id}",
            )
            db.add(content)
            new_books += 1
        else:
            content.title = book_data.get("title") or content.title
            content.author = book_data.get("author") or content.author
            if capture_id:
                content.capture_id = capture_id
            content.updated_at = utcnow()
            updated_books += 1

        raw = {**book_data, "source": platform_key}
        raw.pop("annotations", None)
        content.raw_data = raw
        db.flush()

        cover_url = book_data.get("cover_url")
        if cover_url:
            register_referenced_asset(
                db,
                content.id,
                role="cover",
                source_url=cover_url,
                mime="image/jpeg",
            )

        reading_progress = float(book_data.get("reading_progress") or 0.0)
        update_observation(db, content.id, progress=reading_progress)

        if book_data.get("is_finished") or reading_progress >= 1.0:
            set_attitude(db, content, "status", "read", origin=origin, capture_id=capture_id)
            append_event(
                db,
                content.id,
                "finished",
                origin=origin,
                at=utcnow(),
                external_id=f"finished:{external_id}",
                capture_id=capture_id,
            )
        elif reading_progress > 0:
            set_attitude(db, content, "status", "reading", origin=origin, capture_id=capture_id)

        for ann_data in book_data.get("annotations", []):
            ann_id = str(ann_data.get("id") or "")
            if not ann_id:
                continue

            existing_ev = (
                db.query(ItemEvent)
                .filter(
                    ItemEvent.content_id == content.id,
                    ItemEvent.origin == origin,
                    ItemEvent.external_id == ann_id,
                )
                .first()
            )
            if ann_data.get("is_deleted"):
                if existing_ev:
                    retract_event(db, existing_ev.id, origin=origin, capture_id=capture_id)
                    deleted_annotations += 1
                continue

            ev_type = "note" if ann_data.get("type") == "note" or ann_data.get("note") else "highlight"
            ev_at = _parse_iso(ann_data.get("created_at"))
            ev_meta = {
                k: v
                for k, v in {
                    "color": ann_data.get("color", "yellow"),
                    "cfi_range": ann_data.get("cfi_range"),
                    "section_index": ann_data.get("section_index"),
                }.items()
                if v is not None
            }
            was_existing = existing_ev is not None
            append_event(
                db,
                content.id,
                ev_type,
                origin=origin,
                at=ev_at,
                text=ann_data.get("selected_text"),
                note=ann_data.get("note"),
                location=ann_data.get("location") or ann_data.get("chapter"),
                external_id=ann_id,
                capture_id=capture_id,
                meta=ev_meta,
                created_at=ev_at or utcnow(),
            )
            if was_existing:
                updated_annotations += 1
            else:
                new_annotations += 1

    source.last_collected_at = utcnow()
    db.commit()
    return {
        "new_books": new_books,
        "updated_books": updated_books,
        "new_annotations": new_annotations,
        "updated_annotations": updated_annotations,
        "deleted_annotations": deleted_annotations,
    }


def upsert_bookmarks(
    db: Session,
    source: SourceConfig,
    bookmarks: list[dict],
    *,
    capture_id: str | None = None,
) -> dict:
    new_bookmarks = 0
    updated_bookmarks = 0

    for bm in bookmarks:
        url = (bm.get("url") or "").strip()
        if not url:
            continue

        content = (
            db.query(ContentItem)
            .filter(ContentItem.source_id == source.id, ContentItem.url == url)
            .first()
        )
        if content is None:
            content = ContentItem(
                kind=ContentKind.BOOKMARK.value,
                id=uuid.uuid4().hex,
                source_id=source.id,
                capture_id=capture_id,
                external_id=uuid.uuid5(uuid.NAMESPACE_URL, url).hex,
                title=bm.get("title") or url,
                url=url,
                pipeline_status=PipelineItemStatus.READY.value,
            )
            db.add(content)
            new_bookmarks += 1
        else:
            if bm.get("title"):
                content.title = bm["title"]
            if capture_id:
                content.capture_id = capture_id
            content.updated_at = utcnow()
            updated_bookmarks += 1

        content.raw_data = {
            "url": url,
            "title": bm.get("title") or url,
            "folder": bm.get("folder"),
            "added_at": bm.get("added_at"),
        }
        added_dt = _parse_iso(bm.get("added_at"))
        if added_dt:
            content.published_at = added_dt

    source.last_collected_at = utcnow()
    db.commit()
    return {"new_bookmarks": new_bookmarks, "updated_bookmarks": updated_bookmarks}
