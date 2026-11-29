"""Web Scraper 采集器 — 通过 CSS 选择器抓取网页列表"""

import hashlib
import logging
from datetime import datetime
from urllib.parse import urldefrag

import httpx
from bs4 import BeautifulSoup
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.content import SourceConfig, ContentItem, ContentStatus
from app.models.content import ContentKind
from app.services.collectors.base import BaseCollector
from app.services.collectors.utils import coerce_config

logger = logging.getLogger(__name__)

# 不少站点对没有 UA 的请求直接拒绝；用一个普通、自洽的桌面浏览器 UA
_BROWSER_HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}


class ScraperCollector(BaseCollector):
    """通用网页抓取器，通过 CSS 选择器提取列表项"""

    async def collect(self, source: SourceConfig, db: Session) -> list[ContentItem]:
        """从网页抓取内容列表

        config_json 格式:
        {
            "item_selector": ".article-item",       # 列表项选择器 (必填)
            "title_selector": "h2",                 # 标题选择器 (相对于 item)
            "link_selector": "a",                   # 链接选择器
            "link_attr": "href",                    # 链接属性
            "author_selector": ".author",           # 作者选择器 (可选)
            "use_browserless": false                # 是否强制使用 L2
        }
        """
        if not source.url:
            raise ValueError(f"No URL configured for source '{source.name}'")

        config = coerce_config(source.config_json)
        item_selector = config.get("item_selector")
        if not item_selector:
            raise ValueError(f"No item_selector in config for source '{source.name}'")

        # 抓取页面
        html = await self._fetch_page(source.url, config.get("use_browserless", False))

        # 解析提取
        soup = BeautifulSoup(html, "lxml")
        items = soup.select(item_selector)

        new_items = []
        for idx, item_elem in enumerate(items):
            try:
                title, link, author = self._extract_item_data(item_elem, config)
                if not title:
                    continue

                # 规范化链接：补全为绝对地址、去掉 #fragment
                # （如 V2EX 的 /t/123#reply147，回复数一变 fragment 就变，不能进去重键）
                abs_link = ""
                if link:
                    abs_link = link if link.startswith("http") else self._resolve_url(source.url, link)
                    abs_link = urldefrag(abs_link)[0]

                # external_id 只由「这条内容是谁」决定：有链接用链接，没有才退回标题。
                # 不能掺列表里的序号——榜单类页面的排名时刻在变，掺了序号同一条会被反复当成新内容。
                external_id = hashlib.md5(
                    (abs_link or f"{source.url}|{title}").encode()
                ).hexdigest()

                content_item = ContentItem(
                    kind=ContentKind.POST.value,
                    source_id=source.id,
                    title=title[:500],
                    external_id=external_id,
                    url=abs_link or source.url,
                    author=author,
                    pipeline_status=ContentStatus.PENDING.value,
                    published_at=None,  # 网页抓取通常无时间戳
                )

                with db.begin_nested():
                    db.add(content_item)
                    db.flush()
                new_items.append(content_item)

            except IntegrityError:
                pass  # SAVEPOINT 已自动回滚，外层事务不受影响
            except Exception as e:
                logger.warning(f"[ScraperCollector] Failed to parse item: {e}")
                continue

        if new_items:
            db.commit()

        logger.info(f"[ScraperCollector] Collected {len(new_items)} items from {source.name}")
        return new_items

    async def _fetch_page(self, url: str, use_browserless: bool = False) -> str:
        """抓取页面 HTML — L1 HTTP 或 L2 Browserless，失败时抛异常"""
        # L1: 普通 HTTP 请求
        if not use_browserless:
            try:
                async with httpx.AsyncClient(timeout=30, follow_redirects=True, headers=_BROWSER_HEADERS) as client:
                    resp = await client.get(url)
                    resp.raise_for_status()
                    return resp.text
            except Exception as e:
                logger.warning(f"[ScraperCollector] L1 failed for {url}: {e}, trying L2")

        # L2: Browserless 渲染（失败则抛异常）
        return await self._fetch_with_browserless(url, settings.BROWSERLESS_URL)

    async def _fetch_with_browserless(self, url: str, browserless_url: str) -> str:
        """使用 Browserless 渲染页面"""
        from app.core.config import browserless_params

        endpoint = f"{browserless_url.rstrip('/')}/content"

        async with httpx.AsyncClient(timeout=60) as client:
            resp = await client.post(
                endpoint,
                json={"url": url, "gotoOptions": {"waitUntil": "networkidle0"}},
                params=browserless_params(),
            )
            resp.raise_for_status()
            return resp.text

    def _extract_item_data(self, item_elem, config: dict) -> tuple[str, str, str | None]:
        """从列表项元素中提取数据

        Returns:
            (title, link, author)
        """
        title_selector = config.get("title_selector", "")
        link_selector = config.get("link_selector", "a")
        link_attr = config.get("link_attr", "href")
        author_selector = config.get("author_selector", "")

        # 提取标题
        title = ""
        if title_selector:
            title_elem = item_elem.select_one(title_selector)
            title = title_elem.get_text(strip=True) if title_elem else ""
        else:
            # 默认使用整个 item 的文本
            title = item_elem.get_text(strip=True)

        # 提取链接
        link = ""
        link_elem = item_elem.select_one(link_selector) if link_selector else item_elem.find("a")
        if link_elem and link_elem.has_attr(link_attr):
            link = link_elem[link_attr]

        # 提取作者 (可选)
        author = None
        if author_selector:
            author_elem = item_elem.select_one(author_selector)
            author = author_elem.get_text(strip=True) if author_elem else None

        return title, link, author

    def _resolve_url(self, base_url: str, relative_url: str | None) -> str | None:
        """解析相对 URL 为绝对 URL"""
        if not relative_url:
            return None

        if relative_url.startswith(("http://", "https://")):
            return relative_url

        from urllib.parse import urljoin
        return urljoin(base_url, relative_url)
