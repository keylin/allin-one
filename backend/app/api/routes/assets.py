"""统一资源读取接口 `/api/assets/{asset_id}`（DM §3.2, D4, D34）

读取分流规则:
  - 仅服务 `state == 'landed'` 的资源；未落地（`referenced`）返回 404（前端应使用 `source_url` 或先落地）。
  - 内容哈希不变，统一返回 `ETag: "<sha256>"` 与 `Cache-Control: public, max-age=31536000, immutable`，支持 `If-None-Match` -> 304。
  - `assets.path` 非空（>=5MB，位于 `data/blobs/<sha256>`）：走 `FileResponse`（原生支持 HTTP Range 206 拖拽进度）。
  - `assets.path` 为空（<5MB，内联于 PostgreSQL `assets.data` bytea）：先只查轻量元数据列；支持 HTTP `Range` 子串读取（SQL `substring` 1-based）或整块返回。
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import FileResponse, Response
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.models.content import Asset
from app.services.blob_store import blob_file_path

router = APIRouter()


def _parse_range_header(range_header: str, total_size: int) -> tuple[int, int] | None:
    if not range_header or not range_header.startswith("bytes=") or total_size <= 0:
        return None
    spec = range_header[6:].split(",")[0].strip()
    if "-" not in spec:
        return None
    start_s, end_s = spec.split("-", 1)
    try:
        if start_s == "":
            suffix = int(end_s)
            if suffix <= 0:
                return None
            start = max(0, total_size - suffix)
            end = total_size - 1
        else:
            start = int(start_s)
            end = int(end_s) if end_s else total_size - 1
    except ValueError:
        return None
    if start < 0 or start >= total_size or end < start:
        return None
    return start, min(end, total_size - 1)


@router.get("/blob/{sha256}")
def get_asset_blob(
    sha256: str,
    request: Request,
    db: Session = Depends(get_db),
):
    """按字节哈希读取 blob——同一图片跨条目共享一个 URL，浏览器只下载一次。

    动因（2026-12-26）：音乐封面每曲目一行 asset，1305 行实际只有 4 种字节；
    per-asset_id URL 使浏览器缓存失效，首屏拉 ~25MB。内容寻址 URL 天然去重
    （ETag/immutable 与逐 asset 路由一致）。仅服务已落地且文件存在的 blob。
    """
    if len(sha256) != 64 or any(c not in "0123456789abcdef" for c in sha256):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Bad sha256")
    row = (
        db.query(Asset.mime)
        .filter(Asset.sha256 == sha256, Asset.state == "landed")
        .first()
    )
    if not row:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Asset not found or not landed")
    fp = blob_file_path(sha256)
    if not fp.is_file():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Blob file missing")
    etag = f'"{sha256}"'
    cache_headers = {
        "Cache-Control": "public, max-age=31536000, immutable",
        "Accept-Ranges": "bytes",
        "ETag": etag,
    }
    inm = request.headers.get("if-none-match")
    if inm and (inm.strip() == etag or inm.strip().strip('"') == sha256):
        return Response(status_code=status.HTTP_304_NOT_MODIFIED, headers=cache_headers)
    return FileResponse(path=str(fp), media_type=row.mime or "application/octet-stream", headers=cache_headers)


@router.get("/{asset_id}")
def get_asset(
    asset_id: str,
    request: Request,
    db: Session = Depends(get_db),
):
    row = (
        db.query(
            Asset.id,
            Asset.state,
            Asset.sha256,
            Asset.mime,
            Asset.size,
            Asset.path,
            Asset.filename,
        )
        .filter(Asset.id == asset_id)
        .first()
    )
    if not row or row.state != "landed":
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Asset not found or not landed")

    mime = row.mime or "application/octet-stream"
    etag = f'"{row.sha256}"' if row.sha256 else None
    cache_headers = {
        "Cache-Control": "public, max-age=31536000, immutable",
        "Accept-Ranges": "bytes",
    }
    if etag:
        cache_headers["ETag"] = etag
        inm = request.headers.get("if-none-match")
        if inm and (inm.strip() == etag or inm.strip().strip('"') == row.sha256):
            return Response(status_code=status.HTTP_304_NOT_MODIFIED, headers=cache_headers)

    # >= 5MB: 磁盘内容寻址大文件
    if row.path:
        fp = blob_file_path(row.path)
        if not fp.is_file():
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Blob file missing")
        return FileResponse(
            path=str(fp),
            media_type=mime,
            headers=cache_headers,
        )

    # < 5MB: PostgreSQL bytea 内联数据
    total_size = int(
        row.size
        if row.size is not None
        else (
            db.query(func.octet_length(Asset.data))
            .filter(Asset.id == asset_id)
            .scalar()
            or 0
        )
    )
    range_header = request.headers.get("range")
    byte_range = _parse_range_header(range_header, total_size) if range_header else None

    if byte_range is not None:
        start, end = byte_range
        length = end - start + 1
        chunk = (
            db.query(func.substring(Asset.data, start + 1, length))
            .filter(Asset.id == asset_id)
            .scalar()
        )
        if chunk is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Inline asset data empty")
        headers = {
            **cache_headers,
            "Content-Range": f"bytes {start}-{end}/{total_size}",
            "Content-Length": str(len(chunk)),
        }
        return Response(
            content=bytes(chunk),
            status_code=status.HTTP_206_PARTIAL_CONTENT,
            media_type=mime,
            headers=headers,
        )

    data = db.query(Asset.data).filter(Asset.id == asset_id).scalar()
    if data is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Inline asset data empty")
    raw = bytes(data)
    headers = {**cache_headers, "Content-Length": str(len(raw))}
    return Response(content=raw, media_type=mime, headers=headers)
