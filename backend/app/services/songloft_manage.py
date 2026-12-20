"""Songloft 基本曲库管理（D48）—— 写穿源层 + 记录层，数据双向对齐。

红线：永不 delete_files=True、永不调 POST /songs/organize——物理文件操作留在
宿主机 / Songloft 自身 UI（Emby 删文件事故教训，the-one 08-注意事项 §6）。

对齐语义：Songloft 是播放事实源。allin-one 写穿后即时更新本地（不等 30 分钟回灌）；
Songloft UI 侧改动经同步回灌收敛。手工记录（user.music / manual:*）独立命名空间，
不与同步冲突；移除只置 in_library=false，收听历史事件保留。
"""

from __future__ import annotations

import hashlib
import json
import logging
import uuid
from datetime import datetime

import httpx
from sqlalchemy.orm import Session

from app.core.crypto import decrypt_credential
from app.core.time import utcnow
from app.models.content import ContentItem, ItemState, PipelineItemStatus, SourceConfig
from app.models.kinds import ContentKind
from app.services.content_retention import delete_items_with_blobs
from app.services.sync.songloft import SongloftClient

logger = logging.getLogger(__name__)

EDITABLE_FIELDS = ("title", "artist", "album", "year", "genre", "track")


class ManagementError(Exception):
    def __init__(self, message: str, code: int = 400):
        super().__init__(message)
        self.code = code


def _get_client(db: Session) -> SongloftClient:
    source = db.query(SourceConfig).filter(SourceConfig.source_type == "sync.songloft").first()
    if not source:
        raise ManagementError("sync.songloft 源未初始化", 400)
    cred = source.credential
    if not cred:
        raise ManagementError("sync.songloft 未绑定凭证", 400)
    extra = cred.extra_info if isinstance(cred.extra_info, dict) else {}
    base_url = (extra.get("base_url") or "").rstrip("/")
    if not base_url:
        raise ManagementError("凭证缺少 base_url", 400)
    try:
        data = json.loads(decrypt_credential(cred.credential_data))
    except (json.JSONDecodeError, TypeError) as e:
        raise ManagementError("凭证格式错误", 400) from e
    return SongloftClient(base_url, data["username"], data["password"])


def _songloft_id(item: ContentItem) -> int:
    sl = (item.raw_data or {}).get("songloft") or {}
    sid = sl.get("song_id")
    if sid is None and item.external_id.startswith("songloft:"):
        sid = int(item.external_id.split(":", 1)[1])
    if sid is None:
        raise ManagementError("手工记录无 Songloft 身份，不能写穿源层（请用删除手工记录）", 400)
    return int(sid)


async def edit_meta(db: Session, item: ContentItem, fields: dict) -> dict:
    """元数据编辑：写穿 Songloft PUT /songs/{id} + 本地即时更新。"""
    if item.kind != ContentKind.MUSIC.value:
        raise ManagementError("不是音乐条目", 400)
    payload = {k: v for k, v in fields.items() if k in EDITABLE_FIELDS and v is not None}
    if not payload:
        raise ManagementError("无可编辑字段", 400)
    sid = _songloft_id(item)
    client = _get_client(db)
    try:
        await client.login()
        current = await client.get(f"/songs/{sid}")
        body = {**{k: current.get(k) for k in EDITABLE_FIELDS}, **payload}
        r = await client._client.put(f"{client.base}/songs/{sid}", json=body,
                                     headers={"Authorization": f"Bearer {client.token}"})
        r.raise_for_status()
    except httpx.HTTPError as e:
        raise ManagementError(f"Songloft 写入失败: {e}", 502) from e
    finally:
        await client.close()

    # 本地即时更新（同步回灌前的对齐窗口）
    raw = dict(item.raw_data or {})
    if "title" in payload:
        item.title = payload["title"]
    if "artist" in payload:
        item.author = payload["artist"] or None
        raw["artist"] = payload["artist"]
    if "album" in payload:
        raw["album"] = payload["album"]
    if "year" in payload:
        y = payload["year"]
        raw["year"] = y
        item.published_at = datetime(int(y), 1, 1) if isinstance(y, int) and y > 0 else None
    if "genre" in payload:
        raw["genre"] = payload["genre"]
    if "track" in payload:
        raw["track"] = payload["track"]
    item.raw_data = raw
    item.updated_at = utcnow()
    db.commit()
    logger.info(f"[music_manage] 元数据写穿 songloft:{sid} fields={list(payload)}")
    return {"content_id": item.id, "updated": list(payload)}


async def remove_items(db: Session, items: list[ContentItem]) -> dict:
    """从曲库移除：batch-delete delete_files=False（物理文件保留）+ 本地 in_library=false。
    收听历史事件保留（资料库永不丢历史）。手工记录拒绝（走 delete_manual）。"""
    sids, targets = [], []
    for it in items:
        if it.kind != ContentKind.MUSIC.value:
            continue
        if (it.raw_data or {}).get("source") == "manual":
            raise ManagementError(f"「{it.title}」是手工记录，请用删除手工记录", 400)
        sids.append(_songloft_id(it))
        targets.append(it)
    if not sids:
        raise ManagementError("无可移除条目", 400)
    client = _get_client(db)
    try:
        await client.login()
        r = await client._client.post(f"{client.base}/songs/batch-delete",
                                      json={"ids": sids, "delete_files": False},
                                      headers={"Authorization": f"Bearer {client.token}"})
        r.raise_for_status()
    except httpx.HTTPError as e:
        raise ManagementError(f"Songloft 移除失败: {e}", 502) from e
    finally:
        await client.close()
    for it in targets:
        raw = dict(it.raw_data or {})
        sl = dict(raw.get("songloft") or {})
        sl["in_library"] = False
        raw["songloft"] = sl
        it.raw_data = raw
        it.updated_at = utcnow()
    db.commit()
    logger.info(f"[music_manage] 移除 {len(sids)} 首（物理文件保留）")
    return {"removed": len(sids), "files_kept": True}


async def list_playlists(db: Session) -> list[dict]:
    client = _get_client(db)
    try:
        await client.login()
        d = await client.get("/playlists", {"limit": 500, "offset": 0})
        return d.get("playlists") or []
    except httpx.HTTPError as e:
        raise ManagementError(f"Songloft 歌单拉取失败: {e}", 502) from e
    finally:
        await client.close()


async def playlist_songs(db: Session, pid: int) -> list[dict]:
    client = _get_client(db)
    try:
        await client.login()
        d = await client.get(f"/playlists/{pid}/songs", {"limit": 1000, "offset": 0})
        return d.get("songs") or d.get("items") or []
    except httpx.HTTPError as e:
        raise ManagementError(f"Songloft 歌单成员拉取失败: {e}", 502) from e
    finally:
        await client.close()


def create_manual(db: Session, fields: dict) -> ContentItem:
    """手工添加骨架记录（user.music 容器，影视手工添加先例）。"""
    title = (fields.get("title") or "").strip()
    if not title:
        raise ManagementError("标题必填", 400)
    artist = (fields.get("artist") or "").strip()
    album = (fields.get("album") or "").strip()
    source = db.query(SourceConfig).filter(SourceConfig.source_type == "user.music").first()
    if not source:
        source = SourceConfig(
            id=uuid.uuid4().hex, name="手工音乐", source_type="user.music",
            schedule_enabled=False, schedule_mode="manual", is_active=True,
        )
        db.add(source)
        db.flush()
    key = hashlib.sha256(f"{title}|{artist}|{album}".encode()).hexdigest()[:32]
    external_id = f"manual:{key}"
    existing = db.query(ContentItem).filter(
        ContentItem.kind == ContentKind.MUSIC.value, ContentItem.external_id == external_id
    ).first()
    if existing:
        raise ManagementError("同名同艺人同专辑的手工记录已存在", 409)
    year = fields.get("year")
    item = ContentItem(
        id=uuid.uuid4().hex,
        kind=ContentKind.MUSIC.value,
        source_id=source.id,
        external_id=external_id,
        title=title,
        author=artist or None,
        published_at=datetime(int(year), 1, 1) if isinstance(year, int) and year > 0 else None,
        pipeline_status=PipelineItemStatus.READY.value,
        raw_data={
            "album": album or None, "artist": artist or None, "year": year,
            "genre": fields.get("genre"), "duration": None, "track": None,
            "format": None, "file_path": None,
            "songloft": {"in_library": False},
            "source": "manual",
        },
    )
    db.add(item)
    db.flush()
    db.add(ItemState(content_id=item.id))
    db.commit()
    return item


def delete_manual(db: Session, item: ContentItem) -> int:
    """删除手工记录（级联事件/资源）。同步记录拒绝——移除走 remove_items。"""
    if (item.raw_data or {}).get("source") != "manual":
        raise ManagementError("同步曲目不能整条删除（历史要保留），请用「从曲库移除」", 400)
    n = delete_items_with_blobs(db, [item.id])
    db.commit()
    return n
