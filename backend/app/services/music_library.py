"""音乐资料库服务（D43）—— 曲目 upsert / 缺席标记 / 序列化（路由、Fetcher、MCP 共用）

复用影视库模式（film_library.py）：
  - external_id 主匹配（songloft:<id>）+ raw_data.file_path 二次匹配（重扫描 id 变化时升级改写）
  - 无变化不写库（忽略 songloft.last_synced_at），避免自动同步霸占「最近更新」排序
  - 缺席置 in_library=false，不删除（资料库永不清理、不镜像源删除）
  - 标记走通用 set:favorite/rating/tags 投影，无专属标记表（D43：无手动状态词表）
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime

from sqlalchemy.orm import Session

from app.core.time import utcnow
from app.models.content import ContentItem, ItemState, PipelineItemStatus
from app.models.kinds import ContentKind

logger = logging.getLogger(__name__)


def _find_music(db: Session, external_id: str, file_path: str | None) -> ContentItem | None:
    item = (
        db.query(ContentItem)
        .filter(ContentItem.kind == ContentKind.MUSIC.value,
                ContentItem.external_id == external_id)
        .first()
    )
    if item is None and file_path:
        item = (
            db.query(ContentItem)
            .filter(ContentItem.kind == ContentKind.MUSIC.value,
                    ContentItem.raw_data["file_path"].astext == file_path)
            .first()
        )
        if item is not None:
            # 重扫描导致 songloft id 变化：按路径命中，升级改写身份键
            logger.info(f"[music] external_id 升级 {item.external_id} -> {external_id}（file_path 匹配）")
            item.external_id = external_id
    return item


def _comparable(raw: dict) -> dict:
    """变化检测口径：忽略 last_synced_at"""
    out = {k: v for k, v in (raw or {}).items() if k != "songloft"}
    sl = dict((raw or {}).get("songloft") or {})
    sl.pop("last_synced_at", None)
    out["songloft"] = sl
    return out


def upsert_music(db: Session, source, tracks: list[dict], *, capture_id: str | None = None) -> dict:
    """tracks: 归一化曲目 dict（见 SongloftFetcher._normalize）。无变化不写库。"""
    stats = {"new_tracks": 0, "updated_tracks": 0, "changed_tracks": 0, "content_ids": []}
    for t in tracks:
        external_id = t.get("external_id")
        if not external_id or not t.get("title"):
            continue
        item = _find_music(db, external_id, t.get("file_path"))
        is_new = item is None
        if is_new:
            item = ContentItem(
                id=uuid.uuid4().hex,
                kind=ContentKind.MUSIC.value,
                source_id=source.id,
                capture_id=capture_id,
                external_id=external_id,
                title=t["title"],
                pipeline_status=PipelineItemStatus.READY.value,
                raw_data={},
            )
            db.add(item)
            db.flush()
            db.add(ItemState(content_id=item.id))
            stats["new_tracks"] += 1
        else:
            stats["updated_tracks"] += 1

        year = t.get("year")
        published = datetime(int(year), 1, 1) if isinstance(year, int) and year > 0 else None
        new_raw = {
            "album": t.get("album"), "artist": t.get("artist"), "year": year,
            "genre": t.get("genre"), "duration": t.get("duration"),
            "track": t.get("track"), "disc": t.get("disc"), "format": t.get("format"),
            "file_path": t.get("file_path"), "isrc": t.get("isrc"),
            "cover_url": t.get("cover_url"),
            "songloft": t.get("songloft") or {},
            "source": "songloft",
        }
        changed = (
            is_new
            or item.title != t["title"]
            or item.author != (t.get("artist") or None)
            or item.published_at != published
            or _comparable(item.raw_data) != _comparable(new_raw)
        )
        if changed:
            item.title = t["title"]
            item.author = t.get("artist") or None
            item.published_at = published
            item.raw_data = new_raw
            if capture_id:
                item.capture_id = capture_id
            item.updated_at = utcnow()
            stats["changed_tracks"] += 1
        stats["content_ids"].append(item.id)
    db.commit()
    return stats


def mark_missing_music(db: Session, source, seen_external_ids: set[str]) -> int:
    """本次同步未出现但曾在库的曲目 → in_library=false（保留条目与事件，不删除）"""
    n = 0
    items = (
        db.query(ContentItem)
        .filter(ContentItem.kind == ContentKind.MUSIC.value,
                ContentItem.source_id == source.id)
        .all()
    )
    for item in items:
        sl = (item.raw_data or {}).get("songloft") or {}
        if sl.get("in_library") and item.external_id not in seen_external_ids:
            raw = dict(item.raw_data)
            sl = dict(sl)
            sl["in_library"] = False
            raw["songloft"] = sl
            item.raw_data = raw
            n += 1
    if n:
        db.commit()
        logger.info(f"[music] {n} 首曲目置 in_library=false（源中缺席，保留）")
    return n


def serialize_music(
    item: ContentItem,
    state: ItemState | None = None,
    *,
    songloft_base_url: str | None = None,
) -> dict:
    raw = item.raw_data if isinstance(item.raw_data, dict) else {}
    sl = raw.get("songloft") or {}
    source = raw.get("source") or "songloft"
    in_lib = sl.get("in_library", True)
    return {
        "content_id": item.id,
        "external_id": item.external_id,
        "songloft_id": sl.get("song_id"),
        "title": item.title,
        "artist": item.author,
        "album": raw.get("album"),
        "year": raw.get("year"),
        "genre": raw.get("genre"),
        "duration": raw.get("duration"),
        "track": raw.get("track"),
        "format": raw.get("format"),
        "file_path": raw.get("file_path"),
        "in_library": in_lib,
        "source": source,
        "songloft_url": f"{songloft_base_url}/library" if (songloft_base_url and in_lib and source != "manual") else None,
        "play_count": sum(c.get("play_count", 0) for c in sl.get("contexts") or []),
        "last_played_at": sl.get("last_played_at"),
        "contexts": sl.get("contexts") or [],
        "cover_src": None,  # 路由层补（内容寻址 /api/assets/blob/<sha>，同字节共享 URL 使浏览器缓存去重）
        "favorited_at": state.favorited_at.isoformat() if state and state.favorited_at else None,
        "rating": state.rating if state else None,
        "tags": list(state.tags) if state and state.tags else [],
        "note": state.note if state else None,
        "added_at": item.collected_at.isoformat() if item.collected_at else None,
    }
