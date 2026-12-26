"""Blob 存储与资源生命周期服务（DM §3, D4, D26, D34）

存储规则:
  - 采集原件 (captures) 不看阈值，一律以内容哈希存入 `data/blobs/<sha256>`，不可变、只增不改。
  - 资源 (assets) 落没落地是状态 (`referenced -> landed`)：
      * < 5MB (`settings.INLINE_ASSET_MAX_BYTES`) 存入 `assets.data` (Postgres bytea, STORAGE EXTERNAL)
      * >= 5MB 按内容哈希存入 `data/blobs/<sha256>`，`assets.path = sha256`
  - 删除与压缩时按引用计数（`assets.path` + `captures.sha256`）回收磁盘大文件；巡检时带宽限期保护在途写入。
"""

from __future__ import annotations

import hashlib
import json
import logging
import mimetypes
import os
import time
import uuid
from pathlib import Path
from typing import Any

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.time import utcnow
from app.models.content import Asset, Capture

logger = logging.getLogger(__name__)


def blobs_dir() -> Path:
    p = Path(settings.BLOBS_DIR)
    p.mkdir(parents=True, exist_ok=True)
    return p


def blob_file_path(sha256: str) -> Path:
    return blobs_dir() / sha256


def compute_sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def compute_file_sha256(path: Path | str) -> tuple[str, int]:
    h = hashlib.sha256()
    size = 0
    with open(path, "rb") as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
            size += len(chunk)
    return h.hexdigest(), size


def put_blob_bytes(data: bytes) -> tuple[str, int]:
    """将字节不可变写入 `data/blobs/<sha256>`（原子替换），返回 (sha256, size)"""
    sha = compute_sha256(data)
    target = blob_file_path(sha)
    if not target.is_file():
        tmp = blobs_dir() / f".tmp-{sha}-{uuid.uuid4().hex[:8]}"
        tmp.write_bytes(data)
        os.replace(tmp, target)
    return sha, len(data)


def put_blob_from_file(src_path: Path | str) -> tuple[str, int]:
    """将本地大文件流式哈希后移入/拷入 `data/blobs/<sha256>`"""
    src = Path(src_path)
    sha, size = compute_file_sha256(src)
    target = blob_file_path(sha)
    if not target.is_file():
        tmp = blobs_dir() / f".tmp-{sha}-{uuid.uuid4().hex[:8]}"
        with open(src, "rb") as fin, open(tmp, "wb") as fout:
            while True:
                chunk = fin.read(1024 * 1024)
                if not chunk:
                    break
                fout.write(chunk)
        os.replace(tmp, target)
    return sha, size


def get_blob_bytes(sha256: str) -> bytes | None:
    p = blob_file_path(sha256)
    if not p.is_file():
        return None
    return p.read_bytes()


# ============ 采集原件 (captures) ============

def record_capture(
    db: Session,
    source_id: str | None,
    payload: bytes | str | dict | list,
    *,
    mime: str = "application/json",
) -> tuple[Capture, bool]:
    """保存关于我的数据的原始载荷（D18、D19）。

    若该数据源最近一次原件哈希完全相同，直接返回上一条原件且 created=False（载荷不变不新建）。
    """
    if isinstance(payload, (dict, list)):
        raw_bytes = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
    elif isinstance(payload, str):
        raw_bytes = payload.encode("utf-8")
    else:
        raw_bytes = payload

    sha = compute_sha256(raw_bytes)
    if source_id:
        latest = (
            db.query(Capture)
            .filter(Capture.source_id == source_id)
            .order_by(Capture.captured_at.desc(), Capture.id.desc())
            .first()
        )
        if latest and latest.sha256 == sha and blob_file_path(sha).is_file():
            return latest, False

    put_blob_bytes(raw_bytes)
    cap = Capture(
        id=uuid.uuid4().hex,
        source_id=source_id,
        captured_at=utcnow(),
        sha256=sha,
        mime=mime,
        size=len(raw_bytes),
    )
    db.add(cap)
    db.flush()
    return cap, True


# ============ 资源 (assets) 登记、落地与压缩 ============

def register_referenced_asset(
    db: Session,
    content_id: str,
    *,
    role: str,
    source_url: str,
    mime: str | None = None,
    filename: str | None = None,
    meta: dict[str, Any] | None = None,
) -> Asset:
    """登记一条尚未下载的资源（state=referenced）；若同 content_id+role+source_url 已存在则更新元数据并返回"""
    existing = (
        db.query(Asset)
        .filter(
            Asset.content_id == content_id,
            Asset.role == role,
            Asset.source_url == source_url,
        )
        .first()
    )
    guessed_mime = mime or (mimetypes.guess_type(filename or source_url)[0] or None)
    if existing:
        if guessed_mime and not existing.mime:
            existing.mime = guessed_mime
        if filename and not existing.filename:
            existing.filename = filename
        if meta:
            merged = dict(existing.meta or {})
            merged.update(meta)
            existing.meta = merged
        return existing

    asset = Asset(
        id=uuid.uuid4().hex,
        content_id=content_id,
        role=role,
        source_url=source_url,
        filename=filename,
        mime=guessed_mime,
        state="referenced",
        meta=meta,
    )
    db.add(asset)
    db.flush()
    return asset


def land_asset_bytes(
    db: Session,
    asset: Asset,
    raw_bytes: bytes,
    *,
    mime: str | None = None,
    filename: str | None = None,
    meta: dict[str, Any] | None = None,
    force_blob: bool = False,
) -> Asset:
    """把内存字节落地到已有 Asset（按 5MB 阈值分流 bytea vs data/blobs/）

    force_blob（D43）：小文件也走内容地址 blobs——高跨条目重复的资源（如音乐封面，
    2154 曲目共享 87 张图）用共享 blob 避免数百 MB 重复 bytea 进 PG；
    引用计数 GC 现成。先例：captures 不看阈值一律 blob。
    """
    sha = compute_sha256(raw_bytes)
    size = len(raw_bytes)
    old_blob = asset.path

    if filename:
        asset.filename = filename
    eff_mime = mime or asset.mime or (mimetypes.guess_type(asset.filename or asset.source_url or "")[0])
    asset.mime = eff_mime or "application/octet-stream"
    asset.sha256 = sha
    asset.size = size
    asset.state = "landed"

    if size < settings.INLINE_ASSET_MAX_BYTES and not force_blob:
        asset.data = raw_bytes
        asset.path = None
    else:
        put_blob_bytes(raw_bytes)
        asset.data = None
        asset.path = sha

    if meta:
        merged = dict(asset.meta or {})
        merged.update(meta)
        asset.meta = merged
    asset.updated_at = utcnow()
    db.flush()

    if old_blob and old_blob != asset.path:
        maybe_gc_blob(db, old_blob)
    return asset


def land_asset_from_file(
    db: Session,
    asset: Asset,
    file_path: Path | str,
    *,
    mime: str | None = None,
    filename: str | None = None,
    meta: dict[str, Any] | None = None,
) -> Asset:
    """把本地文件落地到 Asset（小文件读入 bytea，大文件流式拷入 blobs）"""
    p = Path(file_path)
    size = p.stat().st_size
    if size < settings.INLINE_ASSET_MAX_BYTES:
        return land_asset_bytes(
            db,
            asset,
            p.read_bytes(),
            mime=mime,
            filename=filename or p.name,
            meta=meta,
        )

    old_blob = asset.path
    sha, size = put_blob_from_file(p)
    asset.filename = filename or asset.filename or p.name
    eff_mime = mime or asset.mime or (mimetypes.guess_type(asset.filename)[0])
    asset.mime = eff_mime or "application/octet-stream"
    asset.sha256 = sha
    asset.size = size
    asset.data = None
    asset.path = sha
    asset.state = "landed"
    if meta:
        merged = dict(asset.meta or {})
        merged.update(meta)
        asset.meta = merged
    asset.updated_at = utcnow()
    db.flush()

    if old_blob and old_blob != sha:
        maybe_gc_blob(db, old_blob)
    return asset


def create_landed_asset(
    db: Session,
    content_id: str,
    *,
    role: str,
    raw_bytes: bytes,
    source_url: str | None = None,
    mime: str | None = None,
    filename: str | None = None,
    meta: dict[str, Any] | None = None,
) -> Asset:
    """一步创建或更新已落地的 Asset（用于上传、海报落地等）"""
    existing = None
    if role in ("poster", "cover") and not source_url:
        existing = (
            db.query(Asset)
            .filter(Asset.content_id == content_id, Asset.role == role)
            .first()
        )
    elif source_url:
        existing = (
            db.query(Asset)
            .filter(
                Asset.content_id == content_id,
                Asset.role == role,
                Asset.source_url == source_url,
            )
            .first()
        )
    if existing is None:
        existing = Asset(
            id=uuid.uuid4().hex,
            content_id=content_id,
            role=role,
            source_url=source_url,
            filename=filename,
            mime=mime,
            state="referenced",
            meta=meta,
        )
        db.add(existing)
        db.flush()
    return land_asset_bytes(
        db, existing, raw_bytes, mime=mime, filename=filename, meta=meta
    )


def compress_asset(db: Session, asset: Asset) -> str | None:
    """压缩单条资源：释放本体（bytea 或 blob 引用），退回 referenced（若无 source_url 则删除行）"""
    blob_sha = asset.path
    if asset.source_url:
        asset.state = "referenced"
        asset.data = None
        asset.path = None
        asset.sha256 = None
        asset.size = None
        asset.updated_at = utcnow()
    else:
        db.delete(asset)
    return blob_sha


# ============ 引用计数回收与巡检 ============

def is_blob_referenced(db: Session, sha256: str) -> bool:
    in_assets = (
        db.query(func.count(Asset.id)).filter(Asset.path == sha256).scalar() or 0
    ) > 0
    if in_assets:
        return True
    in_captures = (
        db.query(func.count(Capture.id)).filter(Capture.sha256 == sha256).scalar() or 0
    ) > 0
    return in_captures


def maybe_gc_blob(db: Session, sha256: str | None) -> bool:
    """当某 sha256 在库内无任何 Asset / Capture 引用时立即回收文件"""
    if not sha256:
        return False
    db.flush()
    if is_blob_referenced(db, sha256):
        return False
    p = blob_file_path(sha256)
    if p.is_file():
        try:
            p.unlink()
            return True
        except OSError as e:
            logger.warning(f"[blob_store] Failed to unlink unreferenced blob {sha256}: {e}")
    return False


def gc_unreferenced_blobs(db: Session, grace_seconds: int = 86400) -> dict[str, int]:
    """扫描 `data/blobs/` 清理无引用且超过宽限期（默认 24h）的文件"""
    bdir = blobs_dir()
    now_ts = time.time()
    asset_shas = {
        sha for (sha,) in db.query(Asset.path).filter(Asset.path.isnot(None)).distinct().all()
    }
    capture_shas = {
        sha for (sha,) in db.query(Capture.sha256).distinct().all()
    }
    referenced = asset_shas | capture_shas

    scanned = deleted = bytes_freed = skipped_grace = 0
    for entry in bdir.iterdir():
        if not entry.is_file():
            continue
        name = entry.name
        if name.startswith(".tmp-"):
            try:
                if now_ts - entry.stat().st_mtime > 3600:
                    entry.unlink()
            except OSError:
                pass
            continue

        scanned += 1
        if name in referenced:
            continue
        try:
            st = entry.stat()
            if now_ts - st.st_mtime < grace_seconds:
                skipped_grace += 1
                continue
            entry.unlink()
            deleted += 1
            bytes_freed += st.st_size
        except OSError as e:
            logger.warning(f"[blob_gc] unlink failed for {name}: {e}")

    return {
        "scanned": scanned,
        "deleted": deleted,
        "bytes_freed": bytes_freed,
        "skipped_grace": skipped_grace,
    }


def verify_blobs(db: Session, check_hash: bool = False) -> dict[str, Any]:
    """校验库内已落地的 blob 引用与磁盘文件是否一致（DM §3.4）"""
    missing_assets: list[str] = []
    corrupted_assets: list[str] = []
    missing_captures: list[str] = []

    blob_assets = (
        db.query(Asset.id, Asset.path, Asset.sha256)
        .filter(Asset.state == "landed", Asset.path.isnot(None))
        .all()
    )
    for aid, path_key, sha in blob_assets:
        fp = blob_file_path(path_key)
        if not fp.is_file():
            missing_assets.append(aid)
        elif check_hash and sha:
            actual, _ = compute_file_sha256(fp)
            if actual != sha:
                corrupted_assets.append(aid)

    for cid, sha in db.query(Capture.id, Capture.sha256).all():
        if not blob_file_path(sha).is_file():
            missing_captures.append(cid)

    return {
        "ok": not (missing_assets or corrupted_assets or missing_captures),
        "checked_assets": len(blob_assets),
        "missing_assets": missing_assets,
        "corrupted_assets": corrupted_assets,
        "missing_captures": missing_captures,
    }
