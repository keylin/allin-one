"""数据源级联删除服务 —— 按 `kinds.retention == 'forever'` 保护永久资料库源"""

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.models.content import (
    Asset,
    Capture,
    CollectionRecord,
    ContentItem,
    DataPoint,
    SourceConfig,
)
from app.models.kinds import forever_retention_kinds
from app.models.pipeline import PipelineExecution, PipelineStep
from app.models.source_types import is_forever_source
from app.services.blob_store import maybe_gc_blob


class SourceDeleteBlocked(Exception):
    """删除被拒绝：该数据源承载永久资料库内容，不能只删源、把内容留成无主数据"""


def _check_forever_sources(source_ids: list[str], db: Session) -> None:
    forever_kinds = forever_retention_kinds()
    rows = (
        db.query(SourceConfig.name, SourceConfig.source_type, ContentItem.kind, func.count(ContentItem.id))
        .join(ContentItem, ContentItem.source_id == SourceConfig.id)
        .filter(SourceConfig.id.in_(source_ids))
        .group_by(SourceConfig.id, SourceConfig.name, SourceConfig.source_type, ContentItem.kind)
        .all()
    )
    blocked: dict[str, int] = {}
    for name, source_type, kind, count in rows:
        if is_forever_source(source_type) or kind in forever_kinds:
            blocked[name] = blocked.get(name, 0) + count

    if blocked:
        summary = "、".join(f"{n}（{c} 条）" for n, c in blocked.items())
        raise SourceDeleteBlocked(
            f"以下数据源承载永久资料库内容，不能只删除数据源而保留内容: {summary}。"
            "如确需删除，请选择同时级联删除关联内容"
        )


def cascade_delete_source(source_ids: list[str], db: Session, cascade: bool) -> dict:
    if not cascade:
        _check_forever_sources(source_ids, db)

    content_count = (
        db.query(func.count(ContentItem.id))
        .filter(ContentItem.source_id.in_(source_ids))
        .scalar()
        or 0
    )

    candidate_blobs: set[str] = set()
    if cascade and content_count > 0:
        content_ids = [
            cid
            for (cid,) in db.query(ContentItem.id)
            .filter(ContentItem.source_id.in_(source_ids))
            .all()
        ]
        for (sha,) in (
            db.query(Asset.path)
            .filter(Asset.content_id.in_(content_ids), Asset.path.isnot(None))
            .all()
        ):
            candidate_blobs.add(sha)

        execution_ids = [
            eid
            for (eid,) in db.query(PipelineExecution.id)
            .filter(PipelineExecution.content_id.in_(content_ids))
            .all()
        ]
        if execution_ids:
            db.query(PipelineStep).filter(PipelineStep.pipeline_id.in_(execution_ids)).delete(
                synchronize_session=False
            )
            db.query(PipelineExecution).filter(PipelineExecution.id.in_(execution_ids)).delete(
                synchronize_session=False
            )
        db.query(ContentItem).filter(ContentItem.id.in_(content_ids)).delete(
            synchronize_session=False
        )
    elif content_count > 0:
        db.query(ContentItem).filter(ContentItem.source_id.in_(source_ids)).update(
            {"source_id": None}, synchronize_session=False
        )

    if cascade:
        for (sha,) in (
            db.query(Capture.sha256)
            .filter(Capture.source_id.in_(source_ids))
            .all()
        ):
            candidate_blobs.add(sha)
        db.query(Capture).filter(Capture.source_id.in_(source_ids)).delete(
            synchronize_session=False
        )

    db.query(CollectionRecord).filter(CollectionRecord.source_id.in_(source_ids)).delete(
        synchronize_session=False
    )
    db.query(DataPoint).filter(DataPoint.source_id.in_(source_ids)).delete(
        synchronize_session=False
    )

    orphan_exec_ids = [
        eid
        for (eid,) in db.query(PipelineExecution.id)
        .filter(PipelineExecution.source_id.in_(source_ids))
        .all()
    ]
    if orphan_exec_ids:
        db.query(PipelineStep).filter(PipelineStep.pipeline_id.in_(orphan_exec_ids)).delete(
            synchronize_session=False
        )
        db.query(PipelineExecution).filter(PipelineExecution.id.in_(orphan_exec_ids)).delete(
            synchronize_session=False
        )

    deleted = (
        db.query(SourceConfig)
        .filter(SourceConfig.id.in_(source_ids))
        .delete(synchronize_session=False)
    )
    db.flush()

    for sha in candidate_blobs:
        maybe_gc_blob(db, sha)

    return {"deleted": deleted, "content_count": content_count, "content_deleted": cascade}
