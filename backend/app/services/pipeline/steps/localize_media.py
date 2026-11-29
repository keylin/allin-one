"""Pipeline step: localize_media（v2）—— 检测并登记/落地资源到 `assets`，改写图片 src 为 `/api/assets/<id>`"""

from __future__ import annotations

import logging
from pathlib import Path
from urllib.parse import urljoin, urlparse

import httpx
from bs4 import BeautifulSoup

from app.core.database import SessionLocal
from app.models.content import Asset, ContentItem, ItemState
from app.models.kinds import get_kind_spec
from app.services.blob_store import land_asset_bytes, register_referenced_asset
from app.services.media_detection import url_matches_video_pattern
from app.services.promotion import _download_url_bytes, _download_video_with_ytdlp

logger = logging.getLogger(__name__)

_BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
}


def _extract_raw_html(raw: dict | None) -> str:
    if not isinstance(raw, dict):
        return ""
    contents = raw.get("content")
    if isinstance(contents, list) and contents:
        first = contents[0]
        val = first.get("value", "") if isinstance(first, dict) else str(first)
        if val:
            return val
    return str(raw.get("summary") or "")


def _handle_localize_media(context: dict) -> dict:
    """扫描并按策略登记或落地资源（`forever` 保留策略或已收藏条目落地全部资源）"""
    content_id = context["content_id"]
    content_url = context.get("content_url", "")

    with SessionLocal() as db:
        content = db.get(ContentItem, content_id)
        if not content:
            return {"status": "skipped", "reason": "content not found"}
        html_content = content.body or _extract_raw_html(content.raw_data)
        kspec = get_kind_spec(content.kind)
        state = db.get(ItemState, content_id)
        must_land = bool((kspec and kspec.retention == "forever") or (state and state.favorited_at))

        enclosures_landed = 0
        if must_land:
            pending_assets = (
                db.query(Asset)
                .filter(
                    Asset.content_id == content_id,
                    Asset.state != "landed",
                    Asset.role.in_(["file", "enclosure", "cover"]),
                )
                .all()
            )
            for asset in pending_assets:
                if not asset.source_url:
                    continue
                if url_matches_video_pattern(asset.source_url):
                    if _download_video_with_ytdlp(db, content, asset, asset.source_url):
                        enclosures_landed += 1
                else:
                    try:
                        data, ct = _download_url_bytes(asset.source_url, content_url, timeout=180)
                        fname = Path(urlparse(asset.source_url).path).name or "media.bin"
                        land_asset_bytes(db, asset, data, mime=ct, filename=fname)
                        enclosures_landed += 1
                    except Exception as e:
                        logger.warning(f"[localize_media] asset download failed {asset.source_url}: {e}")
            db.commit()

    if not html_content or "<img" not in html_content.lower():
        return {
            "status": "done",
            "media_items_created": 0,
            "enclosures_landed": enclosures_landed,
            "summary": {"enclosure": enclosures_landed},
        }

    soup = BeautifulSoup(html_content, "lxml")
    dl_headers = dict(_BROWSER_HEADERS)
    if content_url:
        parsed_base = urlparse(content_url)
        if parsed_base.scheme and parsed_base.netloc:
            dl_headers["Referer"] = f"{parsed_base.scheme}://{parsed_base.netloc}/"

    created_count = 0
    downloaded_count = 0

    with SessionLocal() as db:
        for img in soup.find_all("img"):
            src = (img.get("src") or "").strip()
            if not src or src.startswith("data:") or src.startswith("/api/assets/"):
                continue
            resolved = (
                "https:" + src
                if src.startswith("//")
                else (src if src.startswith(("http://", "https://")) else urljoin(content_url or "", src))
            )
            if not resolved.startswith(("http://", "https://")):
                continue

            w, h = img.get("width", ""), img.get("height", "")
            try:
                if (w and int(w) < 32) or (h and int(h) < 32):
                    continue
            except (TypeError, ValueError):
                pass

            asset = register_referenced_asset(
                db,
                content_id,
                role="inline",
                source_url=resolved,
                meta={"alt": img.get("alt", "")},
            )
            created_count += 1

            if must_land and asset.state != "landed":
                try:
                    with httpx.Client(timeout=20, follow_redirects=True, headers=dl_headers) as client:
                        resp = client.get(resolved)
                        resp.raise_for_status()
                        ct = (resp.headers.get("content-type") or "").split(";")[0].strip() or "image/jpeg"
                        fname = Path(urlparse(resolved).path).name or "image.jpg"
                        land_asset_bytes(db, asset, resp.content, mime=ct, filename=fname)
                    img["src"] = f"/api/assets/{asset.id}"
                    downloaded_count += 1
                except Exception as e:
                    logger.warning(f"[localize_media] image download failed {resolved[:80]}: {e}")

        content = db.get(ContentItem, content_id)
        if content:
            content.body = str(soup)
        db.commit()

    return {
        "status": "done",
        "media_items_created": created_count,
        "images_downloaded": downloaded_count,
        "enclosures_landed": enclosures_landed,
        "summary": {"image": created_count, "enclosure": enclosures_landed},
    }
