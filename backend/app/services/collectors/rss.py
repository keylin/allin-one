"""RSS 采集器 — 统一处理 rss.hub 和 rss.standard（产出 post 条目 + referenced 资源）"""

import calendar
import hashlib
import json
import logging
import re
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

import feedparser
import httpx
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.content import ContentItem, PipelineItemStatus, SourceConfig
from app.models.kinds import ContentKind
from app.services.blob_store import register_referenced_asset
from app.services.collectors.base import BaseCollector, report_found
from app.services.collectors.utils import resolve_rss_feed_url
from app.services.media_detection import detect_media_for_content, feed_may_contain_embed_player

logger = logging.getLogger(__name__)


class RSSCollector(BaseCollector):
    """统一 RSS/Atom 采集器，支持 RSSHub 和标准 RSS"""

    async def collect(self, source: SourceConfig, db: Session) -> list[ContentItem]:
        feed_url = self._resolve_feed_url(source)
        if not feed_url:
            raise ValueError(f"No feed URL configured for source '{source.name}'")

        logger.info(f"[RSSCollector] Fetching {source.name}: {feed_url}")
        raw_text = await self._fetch_feed(feed_url)

        feed = feedparser.parse(raw_text)
        if feed.bozo and not feed.entries:
            raise ValueError(f"Feed parse failed for '{source.name}': {feed.bozo_exception}")

        # feedparser 默认净化会剥掉 <iframe>，而 RSSHub embed=1 的 B站动态把真实
        # 视频地址放在描述 iframe 里（条目 link 仍是 t.bilibili.com 动态页）。
        # 媒体检测用未净化副本；存储的 raw_data 仍是净化后的版本。
        media_feed = (
            feedparser.parse(raw_text, sanitize_html=False)
            if feed_may_contain_embed_player(raw_text)
            else feed
        )

        existing_urls = {
            url
            for (url,) in db.query(ContentItem.url)
            .filter(ContentItem.source_id == source.id, ContentItem.url.isnot(None))
            .all()
        }

        report_found(len(feed.entries))
        new_items: list[ContentItem] = []
        for entry, media_entry in zip(feed.entries, media_feed.entries):
            url = self._fix_link(entry.get("link"))
            if url and url in existing_urls:
                continue

            external_id = self._extract_external_id(entry)
            raw_dict = self._entry_to_dict(entry)
            detect_dict = raw_dict if media_entry is entry else self._entry_to_dict(media_entry)
            item = ContentItem(
                kind=ContentKind.POST.value,
                source_id=source.id,
                title=(entry.get("title") or "Untitled")[:500],
                external_id=external_id,
                url=url,
                author=entry.get("author"),
                raw_data=raw_dict,
                pipeline_status=PipelineItemStatus.READY.value,
                published_at=self._parse_published(entry),
            )
            try:
                with db.begin_nested():
                    db.add(item)
                    db.flush()
                    for det in detect_media_for_content(url, detect_dict):
                        mime = "video/mp4" if det.media_type == "video" else "audio/mpeg"
                        register_referenced_asset(
                            db,
                            item.id,
                            role="enclosure",
                            source_url=det.original_url,
                            mime=mime,
                        )
                new_items.append(item)
                if url:
                    existing_urls.add(url)
            except IntegrityError:
                logger.debug(f"Duplicate entry skipped: {url or external_id}")

        if new_items:
            db.commit()
        logger.info(
            f"[RSSCollector] {source.name}: {len(new_items)} new / {len(feed.entries)} total entries"
        )
        return new_items

    def _resolve_feed_url(self, source: SourceConfig) -> str | None:
        try:
            return resolve_rss_feed_url(source, settings.RSSHUB_URL)
        except ValueError as e:
            logger.error(f"Failed to resolve feed URL: {e}")
            raise

    async def _fetch_feed(self, url: str) -> str:
        async with httpx.AsyncClient(timeout=30, follow_redirects=True) as client:
            resp = await client.get(url)
            resp.raise_for_status()
            return resp.text

    @staticmethod
    def _fix_link(link: str | None) -> str | None:
        if not link:
            return link
        m = re.match(r"https?://[^/]+/(https?://.*)", link)
        return m.group(1) if m else link

    def _extract_external_id(self, entry: dict) -> str:
        eid = entry.get("link") or entry.get("id") or entry.get("title", "")
        if not eid:
            eid = json.dumps(entry, sort_keys=True, default=str)
        return hashlib.md5(eid.encode()).hexdigest()

    def _parse_published(self, entry: dict) -> datetime | None:
        for field in ("published_parsed", "updated_parsed"):
            tp = entry.get(field)
            if tp:
                try:
                    return datetime.fromtimestamp(calendar.timegm(tp), tz=timezone.utc).replace(tzinfo=None)
                except Exception:
                    pass
        for field in ("published", "updated"):
            val = entry.get(field)
            if val:
                try:
                    return parsedate_to_datetime(val).astimezone(timezone.utc).replace(tzinfo=None)
                except Exception:
                    pass
        return None

    def _entry_to_dict(self, entry) -> dict:
        result = {}
        for key in ("title", "link", "id", "author", "published", "updated", "summary"):
            if key in entry:
                result[key] = entry[key]
        if "content" in entry:
            result["content"] = [
                {"value": c.get("value", ""), "type": c.get("type", "")}
                for c in entry.get("content", [])
            ]
        if entry.get("enclosures"):
            result["enclosures"] = [
                {"href": e.get("href"), "type": e.get("type"), "length": e.get("length")}
                for e in entry["enclosures"]
            ]
        if entry.get("media_content"):
            result["media_content"] = [
                {"url": m.get("url"), "medium": m.get("medium"), "type": m.get("type")}
                for m in entry["media_content"]
            ]
        return result
