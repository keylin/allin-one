"""收藏晋升文库服务（DM §6, D7, D16, D33, D35）

规则:
  - 手动收藏 `promote_to` 登记过的领域（`post -> doc`）时触发晋升；同步收藏（`origin=sync:*`）不触发。
  - 新建一条 `doc` 条目 + `item_links(from_id=doc.id, to_id=post.id, rel='derived_from')`，不改原条目 kind。
  - 判定完成的三个充要条件:
      1. 全文落地 (`doc.body` 非空)
      2. 全部资源落地 (`doc` 关联的所有 `Asset.state == 'landed'`，含插图与音视频主媒体)
      3. 正文 `img` 已全部改写为本地 `/api/assets/<asset_id>` 地址
  - 任一条件失败，`doc.pipeline_status = 'failed'`（进入重试队列），成功后置为 `'ready'`。
  - 取消收藏不删除已晋升出的 `doc` 条目。
"""

from __future__ import annotations

import logging
import mimetypes
import os
import tempfile
import uuid
from pathlib import Path
from urllib.parse import urljoin, urlparse

import httpx
from bs4 import BeautifulSoup
from sqlalchemy.orm import Session

from app.core.time import utcnow
from app.models.content import Asset, ContentItem, ItemLink, PipelineItemStatus, SourceConfig
from app.models.kinds import ContentKind, get_kind_spec
from app.models.source_types import SourceType
from app.services.blob_store import (
    create_landed_asset,
    land_asset_bytes,
    land_asset_from_file,
    register_referenced_asset,
)
from app.services.media_detection import detect_media_for_content, url_matches_video_pattern

logger = logging.getLogger(__name__)

_BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
}


def get_or_create_doc_source(db: Session) -> SourceConfig:
    src = (
        db.query(SourceConfig)
        .filter(SourceConfig.source_type == SourceType.USER_DOC.value)
        .first()
    )
    if src:
        return src
    src = SourceConfig(
        id=uuid.uuid4().hex,
        name="文档库",
        source_type=SourceType.USER_DOC.value,
        schedule_enabled=False,
        schedule_mode="manual",
        is_active=True,
    )
    db.add(src)
    db.flush()
    return src


def find_promoted_doc(db: Session, source_item_id: str) -> ContentItem | None:
    """查找某原条目已晋升生成的 doc 条目"""
    link = (
        db.query(ItemLink)
        .join(ContentItem, ContentItem.id == ItemLink.from_id)
        .filter(
            ItemLink.to_id == source_item_id,
            ItemLink.rel == "derived_from",
            ContentItem.kind == ContentKind.DOC.value,
        )
        .first()
    )
    return db.get(ContentItem, link.from_id) if link else None


def ensure_promotion_skeleton(db: Session, post: ContentItem) -> ContentItem | None:
    """在手动收藏事务内同步创建待落地的 `doc` 骨架与 `derived_from` 链接（幂等）"""
    kspec = get_kind_spec(post.kind)
    if not kspec or kspec.promote_to != ContentKind.DOC:
        return None

    existing = find_promoted_doc(db, post.id)
    if existing:
        return existing

    doc_source = get_or_create_doc_source(db)
    doc = ContentItem(
        id=uuid.uuid4().hex,
        source_id=doc_source.id,
        kind=ContentKind.DOC.value,
        title=post.title,
        external_id=f"promoted:{post.id}",
        url=post.url,
        author=post.author,
        raw_data={
            **(post.raw_data if isinstance(post.raw_data, dict) else {}),
            "promoted_from": post.id,
        },
        body=post.body,
        analysis_result=post.analysis_result,
        pipeline_status=PipelineItemStatus.PENDING.value,
        published_at=post.published_at,
        collected_at=utcnow(),
        title_hash=post.title_hash,
    )
    db.add(doc)
    db.flush()

    db.add(
        ItemLink(
            from_id=doc.id,
            to_id=post.id,
            rel="derived_from",
            origin="manual",
            created_at=utcnow(),
        )
    )

    # 复制原 post 已登记的 enclosure / inline 资源引用到 doc
    for src_asset in post.assets:
        cloned = Asset(
            id=uuid.uuid4().hex,
            content_id=doc.id,
            role=src_asset.role,
            source_url=src_asset.source_url,
            filename=src_asset.filename,
            mime=src_asset.mime,
            size=src_asset.size,
            state=src_asset.state,
            sha256=src_asset.sha256,
            data=src_asset.data,
            path=src_asset.path,
            meta=dict(src_asset.meta) if isinstance(src_asset.meta, dict) else None,
        )
        db.add(cloned)

    db.flush()
    return doc


def _extract_raw_html(raw_data: dict | None) -> str:
    if not isinstance(raw_data, dict):
        return ""
    contents = raw_data.get("content")
    if isinstance(contents, list) and contents:
        first = contents[0]
        val = first.get("value", "") if isinstance(first, dict) else str(first)
        if val:
            return val
    return str(raw_data.get("summary") or raw_data.get("description") or "")


def _fetch_fulltext_sync(url: str | None, fallback_html: str) -> str:
    """抓取全文 HTML/Markdown；若原 HTML 已足够长则优先保留 HTML（保留原图标签供改写）"""
    if fallback_html and len(fallback_html.strip()) >= 400:
        return fallback_html
    if not url or not url.startswith(("http://", "https://")):
        return fallback_html
    try:
        from app.services.enrichment import _detect_anti_scraping, _extract_with_trafilatura

        with httpx.Client(timeout=25, follow_redirects=True, headers=_BROWSER_HEADERS) as client:
            resp = client.get(url)
            resp.raise_for_status()
            html = resp.text
        soup = BeautifulSoup(html, "lxml")
        plain = soup.get_text(separator="\n", strip=True)
        if not _detect_anti_scraping(html, plain):
            extracted = _extract_with_trafilatura(html, url=url)
            if extracted and len(extracted.strip()) > len(fallback_html.strip()):
                return extracted
    except Exception as e:
        logger.warning(f"[promotion] fulltext fetch fallback for {url}: {e}")
    return fallback_html


def _download_url_bytes(url: str, referer_base: str | None = None, timeout: int = 60) -> tuple[bytes, str | None]:
    headers = dict(_BROWSER_HEADERS)
    if referer_base:
        p = urlparse(referer_base)
        if p.scheme and p.netloc:
            headers["Referer"] = f"{p.scheme}://{p.netloc}/"
    with httpx.Client(timeout=timeout, follow_redirects=True, headers=headers) as client:
        resp = client.get(url)
        resp.raise_for_status()
        ct = (resp.headers.get("content-type") or "").split(";")[0].strip() or None
        return resp.content, ct


def _download_video_with_ytdlp(db: Session, doc: ContentItem, asset: Asset, url: str) -> bool:
    """对在线视频 URL 用 yt-dlp 下载落地到 blobs"""
    try:
        import yt_dlp
    except ImportError:
        logger.warning("[promotion] yt_dlp not installed, cannot download video enclosure")
        return False

    with tempfile.TemporaryDirectory(prefix="allin-ytdlp-") as tmpdir:
        ydl_opts = {
            "outtmpl": os.path.join(tmpdir, "video.%(ext)s"),
            "format": "bestvideo[height<=1080]+bestaudio/best[height<=1080]/best",
            "format_sort": ["codec:h264:m4a"],
            "merge_output_format": "mp4",
            "writethumbnail": True,
            "ignoreerrors": False,
            "quiet": True,
            "no_warnings": True,
        }
        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(url, download=True)
        except Exception as e:
            logger.warning(f"[promotion] yt-dlp failed for {url}: {e}")
            return False

        video_file: Path | None = None
        thumb_file: Path | None = None
        for entry in Path(tmpdir).iterdir():
            if entry.suffix.lower() in (".mp4", ".webm", ".mkv"):
                video_file = entry
            elif entry.suffix.lower() in (".jpg", ".jpeg", ".png", ".webp"):
                thumb_file = entry

        if not video_file or not video_file.is_file():
            return False

        meta = {
            "duration": info.get("duration") if isinstance(info, dict) else None,
            "width": info.get("width") if isinstance(info, dict) else None,
            "height": info.get("height") if isinstance(info, dict) else None,
        }
        land_asset_from_file(
            db,
            asset,
            video_file,
            mime=mimetypes.guess_type(video_file.name)[0] or "video/mp4",
            filename=video_file.name,
            meta=meta,
        )
        if thumb_file and thumb_file.is_file():
            create_landed_asset(
                db,
                doc.id,
                role="cover",
                raw_bytes=thumb_file.read_bytes(),
                mime=mimetypes.guess_type(thumb_file.name)[0] or "image/jpeg",
                filename=thumb_file.name,
            )
        if isinstance(info, dict) and not doc.body and info.get("description"):
            doc.body = str(info["description"])
        return True


def execute_promotion(db: Session, doc_id: str) -> tuple[bool, str]:
    """执行单条 `doc` 晋升的三步落地与校验；返回 (ok, reason)"""
    doc = db.get(ContentItem, doc_id)
    if not doc or doc.kind != ContentKind.DOC.value:
        return False, "doc not found"

    doc.pipeline_status = PipelineItemStatus.PROCESSING.value
    db.commit()

    raw = doc.raw_data if isinstance(doc.raw_data, dict) else {}
    # 1. 确保主媒体已登记（如视频 URL、播客音频 enclosure）
    for det in detect_media_for_content(doc.url, raw):
        mime_default = "video/mp4" if det.media_type == "video" else "audio/mpeg"
        register_referenced_asset(
            db,
            doc.id,
            role="enclosure",
            source_url=det.original_url,
            mime=mime_default,
        )
    db.flush()

    # 2. 落地所有非 inline 的 referenced 资源（如主媒体音频/视频）
    all_assets_ok = True
    enclosures = (
        db.query(Asset)
        .filter(Asset.content_id == doc.id, Asset.state != "landed", Asset.role != "inline")
        .all()
    )
    for asset in enclosures:
        if not asset.source_url:
            all_assets_ok = False
            continue
        if url_matches_video_pattern(asset.source_url):
            if not _download_video_with_ytdlp(db, doc, asset, asset.source_url):
                all_assets_ok = False
        else:
            try:
                data, ct = _download_url_bytes(asset.source_url, doc.url, timeout=180)
                fname = Path(urlparse(asset.source_url).path).name or "media.bin"
                land_asset_bytes(db, asset, data, mime=ct, filename=fname)
            except Exception as e:
                logger.warning(f"[promotion] enclosure download failed {asset.source_url}: {e}")
                all_assets_ok = False

    # 3. 确保全文存在
    body = doc.body or _extract_raw_html(raw)
    if not body or len(body.strip()) < 20:
        body = _fetch_fulltext_sync(doc.url, body or "")

    # 4. 扫描 HTML 中的 <img>，全部下载落地并改写为 /api/assets/<id>
    rewritten_ok = True
    if body and "<img" in body.lower():
        soup = BeautifulSoup(body, "lxml")
        for img in soup.find_all("img"):
            src = (img.get("src") or "").strip()
            if not src or src.startswith("data:") or src.startswith("/api/assets/"):
                continue
            resolved = (
                "https:" + src
                if src.startswith("//")
                else (src if src.startswith(("http://", "https://")) else urljoin(doc.url or "", src))
            )
            if not resolved.startswith(("http://", "https://")):
                continue

            # 跳过追踪像素尺寸
            w, h = img.get("width", ""), img.get("height", "")
            try:
                if (w and int(w) < 16) or (h and int(h) < 16):
                    img.decompose()
                    continue
            except (TypeError, ValueError):
                pass

            asset = register_referenced_asset(
                db,
                doc.id,
                role="inline",
                source_url=resolved,
                meta={"alt": img.get("alt", "")},
            )
            if asset.state != "landed":
                try:
                    img_bytes, ct = _download_url_bytes(resolved, doc.url, timeout=25)
                    fname = Path(urlparse(resolved).path).name or "image.jpg"
                    land_asset_bytes(db, asset, img_bytes, mime=ct or "image/jpeg", filename=fname)
                except Exception as e:
                    logger.warning(f"[promotion] inline img download failed {resolved[:80]}: {e}")
                    all_assets_ok = False
                    rewritten_ok = False
                    continue
            img["src"] = f"/api/assets/{asset.id}"
        body = str(soup)

    doc.body = body or None
    db.flush()

    # 5. 三项硬判据核验（D7, D16）
    has_body = bool((doc.body or "").strip())
    unlanded_count = (
        db.query(Asset)
        .filter(Asset.content_id == doc.id, Asset.state != "landed")
        .count()
    )
    if has_body and unlanded_count == 0 and rewritten_ok:
        doc.pipeline_status = PipelineItemStatus.READY.value
        doc.updated_at = utcnow()
        db.commit()
        try:
            from app.services.library_export import export_library_item
            export_library_item(db, doc)
        except Exception as e:
            logger.warning(f"[promotion] export_library_item failed for doc={doc.id}: {e}")
        return True, "ready"

    doc.pipeline_status = PipelineItemStatus.FAILED.value
    doc.updated_at = utcnow()
    db.commit()
    reasons = []
    if not has_body:
        reasons.append("empty_body")
    if unlanded_count:
        reasons.append(f"unlanded_assets={unlanded_count}")
    if not rewritten_ok:
        reasons.append("img_rewrite_incomplete")
    return False, ",".join(reasons)


def execute_video_file_download(db: Session, content_id: str) -> tuple[bool, str]:
    """执行手动视频下载条目 (`kind=file`) 的 yt-dlp 资源落地（D22, D38）"""
    item = db.get(ContentItem, content_id)
    if not item:
        return False, "content not found"

    item.pipeline_status = PipelineItemStatus.PROCESSING.value
    db.commit()

    assets = (
        db.query(Asset)
        .filter(Asset.content_id == item.id, Asset.state != "landed")
        .all()
    )
    ok = bool(assets)
    for asset in assets:
        if not asset.source_url or not _download_video_with_ytdlp(db, item, asset, asset.source_url):
            ok = False

    item.pipeline_status = PipelineItemStatus.READY.value if ok else PipelineItemStatus.FAILED.value
    item.updated_at = utcnow()
    db.commit()
    return ok, ("ready" if ok else "video_download_failed")
