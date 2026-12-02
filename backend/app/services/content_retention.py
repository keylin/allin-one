"""内容保留与分层清理服务 —— 从 `kinds.retention` 策略单点生成（DM §6, D15, D17, D23, D34）

规则:
  - `retention == 'forever'` 的 kind 永不自动清理。
  - `retention == 'period'` 的 kind（如 `post`, `brief`）在超过保留期 (`collected_at < cutoff`) 时分三档处置:
      1. **保留（不碰）**: 已收藏 (`favorited_at IS NOT NULL`)、已打线索 (`lead_at IS NOT NULL`)、或被 `derived_from` 引用（已晋升文库或提取了资源条目）。
      2. **压缩（保留骨架与事件，回收空间）**: 存在任意 `item_events`（已读、打开、播放等）—— 清空 `body` 与 `raw_data`，关联 `assets` 释放本体退回 `referenced`，引用计数归零的 blob 回收；条目骨架与行为历史永久保留。
      3. **删除（彻底移除）**: 没有任何 `item_events` —— 整条级联删除，回收无引用 blob。
"""

from __future__ import annotations

import logging
from datetime import datetime

from sqlalchemy import exists, or_
from sqlalchemy.orm import Session

from app.core.time import utcnow
from app.models.content import Asset, ContentItem, ItemEvent, ItemLink, ItemState, SourceConfig
from app.models.kinds import forever_retention_kinds, period_retention_kinds
from app.services.blob_store import compress_asset, maybe_gc_blob

logger = logging.getLogger(__name__)


def is_protected_clause():
    """受保护条件: 收藏 / 线索 / 被 derived_from 引用"""
    is_fav_or_lead = exists().where(
        (ItemState.content_id == ContentItem.id)
        & or_(ItemState.favorited_at.isnot(None), ItemState.lead_at.isnot(None))
    )
    is_derived_target = exists().where(
        (ItemLink.to_id == ContentItem.id) & (ItemLink.rel == "derived_from")
    )
    return or_(is_fav_or_lead, is_derived_target)


def has_events_clause():
    return exists().where(ItemEvent.content_id == ContentItem.id)


def classify_expired_items(
    db: Session,
    cutoff: datetime,
    source_id: str | None = None,
) -> tuple[list[str], list[str]]:
    """返回 `(to_delete_ids, to_compress_ids)`。

    注意: 已被压缩过的条目（`body IS NULL AND raw_data IS NULL` 且无 landed 资源）不再重复进入 `to_compress_ids`。
    """
    period_kinds = period_retention_kinds()
    if not period_kinds:
        return [], []

    base = db.query(ContentItem.id).filter(
        ContentItem.kind.in_(period_kinds),
        ContentItem.collected_at < cutoff,
        ~is_protected_clause(),
    )
    if source_id:
        base = base.filter(ContentItem.source_id == source_id)

    to_delete = [cid for (cid,) in base.filter(~has_events_clause()).all()]

    has_landed_asset = exists().where(
        (Asset.content_id == ContentItem.id) & (Asset.state == "landed")
    )
    needs_compression = or_(
        ContentItem.body.isnot(None),
        ContentItem.raw_data.isnot(None),
        has_landed_asset,
    )
    to_compress = [
        cid
        for (cid,) in base.filter(has_events_clause(), needs_compression).all()
    ]
    return to_delete, to_compress


def execute_retention_cleanup_for_ids(
    db: Session,
    to_delete_ids: list[str],
    to_compress_ids: list[str],
) -> dict[str, int]:
    """对给定 ID 列表执行删除与压缩，并按引用计数回收大文件 blob"""
    candidate_blobs: set[str] = set()

    deleted_count = 0
    if to_delete_ids:
        for (sha,) in (
            db.query(Asset.path)
            .filter(Asset.content_id.in_(to_delete_ids), Asset.path.isnot(None))
            .all()
        ):
            candidate_blobs.add(sha)
        deleted_count = (
            db.query(ContentItem)
            .filter(ContentItem.id.in_(to_delete_ids))
            .delete(synchronize_session=False)
        )

    compressed_count = 0
    if to_compress_ids:
        now = utcnow()
        assets = (
            db.query(Asset)
            .filter(Asset.content_id.in_(to_compress_ids), Asset.state == "landed")
            .all()
        )
        for asset in assets:
            freed = compress_asset(db, asset)
            if freed:
                candidate_blobs.add(freed)

        compressed_count = (
            db.query(ContentItem)
            .filter(ContentItem.id.in_(to_compress_ids))
            .update(
                {
                    ContentItem.body: None,
                    ContentItem.raw_data: None,
                    ContentItem.updated_at: now,
                },
                synchronize_session=False,
            )
        )

    db.commit()

    blobs_reclaimed = sum(1 for sha in candidate_blobs if maybe_gc_blob(db, sha))
    return {
        "deleted": deleted_count,
        "compressed": compressed_count,
        "blobs_reclaimed": blobs_reclaimed,
    }


def delete_items_with_blobs(db: Session, content_ids: list[str]) -> int:
    """用户显式删除条目：级联删掉关联的资源、状态、事件、链接、流水线，并按引用计数回收 blob（D34）"""
    if not content_ids:
        return 0
    blob_shas = {
        sha
        for (sha,) in db.query(Asset.path)
        .filter(Asset.content_id.in_(content_ids), Asset.path.isnot(None))
        .all()
    }
    kinds_by_id = {
        cid: kind
        for cid, kind in db.query(ContentItem.id, ContentItem.kind)
        .filter(ContentItem.id.in_(content_ids))
        .all()
    }
    deleted = (
        db.query(ContentItem)
        .filter(ContentItem.id.in_(content_ids))
        .delete(synchronize_session=False)
    )
    db.commit()
    for sha in blob_shas:
        maybe_gc_blob(db, sha)

    # 永久资料库条目的派生 Markdown 导出随删除一并移除（DM §7）
    from app.services.library_export import remove_exported_item

    forever = set(forever_retention_kinds())
    for cid, kind in kinds_by_id.items():
        if kind in forever:
            remove_exported_item(cid, kind)
    return deleted


def is_source_retention_eligible(source: SourceConfig) -> bool:
    """该数据源下是否可能存在按保留期清理的内容"""
    return True  # 具体条目清理完全由条目自身的 kinds.retention == 'period' 判定
