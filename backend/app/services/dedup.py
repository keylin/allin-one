"""内容相似度去重服务 —— 基于 SimHash 指纹与 `item_links(rel='duplicate_of')`（D13, D15）"""

from __future__ import annotations

import hashlib
import logging
import re
import struct
from datetime import timedelta

from sqlalchemy import exists
from sqlalchemy.orm import Session

from app.core.time import utcnow
from app.models.content import ContentItem, ItemLink

logger = logging.getLogger(__name__)

DEFAULT_THRESHOLD = 3


def is_duplicate_clause():
    """SQL 条件: 当前 ContentItem 被标记为其他条目的 duplicate_of"""
    return exists().where(
        (ItemLink.from_id == ContentItem.id) & (ItemLink.rel == "duplicate_of")
    )


def is_not_duplicate_clause():
    """SQL 条件: 当前 ContentItem 是非重复原件"""
    return ~is_duplicate_clause()


def normalize_title(title: str) -> str:
    if not title:
        return ""
    text = title.lower().strip()
    text = re.sub(r"[\[【].*?[\]】]", "", text)
    text = re.sub(r"^(转发|转载|分享|fwd)[：:\s]+", "", text)
    text = re.sub(r"^[\w\u4e00-\u9fff]{2,6}\d{1,2}月\d{1,2}日[电｜丨|\s]*", "", text)
    text = re.sub(r"^[\w\u4e00-\u9fff]*?快讯[，：:\s]*", "", text)
    text = re.sub(r"[（(][^）)]{1,10}[）)]\s*$", "", text)
    text = re.sub(r"[—\-]{1,2}[\w\u4e00-\u9fff]{2,8}\s*$", "", text)
    text = re.sub(r"[^\w\u4e00-\u9fff\u3400-\u4dbf]", "", text)
    return text


def _token_hash(token: str) -> int:
    h = hashlib.md5(token.encode("utf-8")).digest()
    return struct.unpack("<q", h[:8])[0]


def simhash(text: str, ngram_size: int = 3) -> int | None:
    if not text:
        return None
    tokens = (
        [text]
        if len(text) < ngram_size
        else [text[i : i + ngram_size] for i in range(len(text) - ngram_size + 1)]
    )
    v = [0] * 64
    for token in tokens:
        h = _token_hash(token)
        for i in range(64):
            v[i] += 1 if (h & (1 << i)) else -1

    fingerprint = 0
    for i in range(64):
        if v[i] > 0:
            fingerprint |= 1 << i
    if fingerprint >= (1 << 63):
        fingerprint -= 1 << 64
    return fingerprint


def hamming_distance(h1: int, h2: int) -> int:
    x = (h1 & 0xFFFFFFFFFFFFFFFF) ^ (h2 & 0xFFFFFFFFFFFFFFFF)
    count = 0
    while x:
        count += 1
        x &= x - 1
    return count


def compute_title_hash(title: str) -> int | None:
    return simhash(normalize_title(title))


def find_similar_content(
    db: Session,
    title: str,
    exclude_source_id: str | None = None,
    exclude_item_id: str | None = None,
    threshold: int = DEFAULT_THRESHOLD,
    days_lookback: int = 30,
) -> ContentItem | None:
    target_hash = compute_title_hash(title)
    if target_hash is None:
        return None

    query = db.query(ContentItem).filter(
        ContentItem.title_hash.isnot(None),
        is_not_duplicate_clause(),
    )
    if exclude_source_id:
        query = query.filter(ContentItem.source_id != exclude_source_id)
    if exclude_item_id:
        query = query.filter(ContentItem.id != exclude_item_id)

    cutoff = utcnow() - timedelta(days=days_lookback)
    candidates = (
        query.filter(ContentItem.collected_at >= cutoff)
        .order_by(ContentItem.collected_at.desc())
        .limit(5000)
        .all()
    )

    best_match = None
    best_distance = threshold + 1
    for item in candidates:
        dist = hamming_distance(target_hash, item.title_hash)
        if dist <= threshold and dist < best_distance:
            best_match = item
            best_distance = dist
            if dist == 0:
                break
    return best_match


def check_and_mark_duplicates(
    db: Session,
    new_items: list[ContentItem],
    source_id: str | None = None,
    threshold: int = DEFAULT_THRESHOLD,
) -> int:
    if not new_items:
        return 0

    duplicates_found = 0
    for item in new_items:
        item.title_hash = compute_title_hash(item.title)
        if item.title_hash is None:
            continue
        similar = find_similar_content(
            db,
            item.title,
            exclude_source_id=source_id,
            exclude_item_id=item.id,
            threshold=threshold,
        )
        if similar:
            exists_link = (
                db.query(ItemLink)
                .filter(
                    ItemLink.from_id == item.id,
                    ItemLink.to_id == similar.id,
                    ItemLink.rel == "duplicate_of",
                )
                .first()
            )
            if not exists_link:
                db.add(
                    ItemLink(
                        from_id=item.id,
                        to_id=similar.id,
                        rel="duplicate_of",
                        origin="system",
                        meta={"distance": hamming_distance(item.title_hash, similar.title_hash)},
                    )
                )
                duplicates_found += 1

    if duplicates_found > 0:
        db.flush()
        logger.info(f"[dedup] 本批次 {len(new_items)} 条中标记 {duplicates_found} 条为重复")
    return duplicates_found
