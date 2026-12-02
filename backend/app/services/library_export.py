"""永久资料库派生 Markdown 导出服务（DM §7, goal/30-模型 §2.5）

规则:
  - `retention == 'forever'` 的条目在写入/修改时同步导出到 `data/export/<kind>/<yyyy>/<id>.md`。
  - 导出目录属于纯派生品（不进备份范围），可随时调用 `rebuild_all_exports(db)` 全量重建。
"""

from __future__ import annotations

import json
import logging
import shutil
from pathlib import Path

from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.content import ContentItem, ItemState
from app.models.kinds import forever_retention_kinds, get_kind_spec

logger = logging.getLogger(__name__)


def export_root_dir() -> Path:
    data_root = Path(getattr(settings, "DATA_DIR", "data"))
    root = data_root / "export"
    root.mkdir(parents=True, exist_ok=True)
    return root


def _yaml_scalar(val) -> str:
    if val is None:
        return "null"
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, (int, float)):
        return str(val)
    return json.dumps(str(val), ensure_ascii=False)


def export_library_item(db: Session, item: ContentItem) -> Path | None:
    """将单条永久保留领域的条目导出为 `data/export/<kind>/<yyyy>/<id>.md`"""
    kspec = get_kind_spec(item.kind)
    if not kspec or kspec.retention != "forever":
        return None

    anchor_dt = item.published_at or item.collected_at or item.created_at
    year_str = f"{anchor_dt.year:04d}" if anchor_dt else "0000"
    target_dir = export_root_dir() / item.kind / year_str
    target_dir.mkdir(parents=True, exist_ok=True)
    target_path = target_dir / f"{item.id}.md"

    st = db.get(ItemState, item.id)
    raw = item.raw_data if isinstance(item.raw_data, dict) else {}

    fm_lines = [
        "---",
        f"id: {_yaml_scalar(item.id)}",
        f"kind: {_yaml_scalar(item.kind)}",
        f"title: {_yaml_scalar(item.title)}",
    ]
    if item.author:
        fm_lines.append(f"author: {_yaml_scalar(item.author)}")
    if item.url:
        fm_lines.append(f"url: {_yaml_scalar(item.url)}")
    if item.published_at:
        fm_lines.append(f"published_at: {_yaml_scalar(item.published_at.isoformat())}")
    if item.collected_at:
        fm_lines.append(f"collected_at: {_yaml_scalar(item.collected_at.isoformat())}")
    if st and st.status:
        fm_lines.append(f"status: {_yaml_scalar(st.status)}")
    if st and st.tags:
        fm_lines.append(f"tags: {json.dumps(list(st.tags), ensure_ascii=False)}")
    if raw.get("original_path"):
        fm_lines.append(f"original_path: {_yaml_scalar(raw['original_path'])}")
    fm_lines.append("---")

    body_text = (item.body or "").rstrip()
    content_md = "\n".join(fm_lines) + "\n\n" + (body_text + "\n" if body_text else f"# {item.title}\n")

    tmp_path = target_path.with_suffix(".md.tmp")
    tmp_path.write_text(content_md, encoding="utf-8")
    tmp_path.replace(target_path)
    return target_path


def remove_exported_item(item_id: str, kind: str | None = None) -> int:
    """删除某条目的派生导出文件"""
    root = export_root_dir()
    removed = 0
    pattern = f"{kind}/*/{item_id}.md" if kind else f"*/*/{item_id}.md"
    for p in root.glob(pattern):
        try:
            p.unlink()
            removed += 1
        except OSError:
            pass
    return removed


def rebuild_all_exports(db: Session) -> dict:
    """清空并从数据库全量重建 `data/export/`"""
    root = export_root_dir()
    for child in list(root.iterdir()):
        if child.is_dir():
            shutil.rmtree(child, ignore_errors=True)
        else:
            child.unlink(missing_ok=True)

    kinds = list(forever_retention_kinds())
    items = db.query(ContentItem).filter(ContentItem.kind.in_(kinds)).all()
    by_kind: dict[str, int] = {}
    exported = 0
    for item in items:
        if export_library_item(db, item) is not None:
            exported += 1
            by_kind[item.kind] = by_kind.get(item.kind, 0) + 1

    return {"exported": exported, "by_kind": by_kind, "export_dir": str(root)}
