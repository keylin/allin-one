"""通用永久资料库导入与派生导出重建 API（DM §7, §9.2, goal/40-流程 §1.7 & §2.3）

提供:
  - `POST /api/library/import`: Markdown + YAML frontmatter 通用幂等导入（支持 `doc` / `note` / `bookmark` 及内嵌附件 base64 落盘与路径改写）
  - `POST /api/library/rebuild-exports`: 从数据库全量重建 `data/export/<kind>/<yyyy>/<id>.md`
"""

from __future__ import annotations

import base64
import hashlib
import logging
import mimetypes
import re
import uuid
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.time import utcnow
from app.models.content import ContentItem, ItemState, PipelineItemStatus, SourceConfig
from app.models.kinds import KINDS, ContentKind, get_kind_spec
from app.models.source_types import SourceType
from app.schemas import error_response
from app.services.blob_store import create_landed_asset
from app.services.dedup import compute_title_hash
from app.services.item_events import set_attitude
from app.services.library_export import export_library_item, rebuild_all_exports

logger = logging.getLogger(__name__)
router = APIRouter()

_FRONTMATTER_RE = re.compile(r"\A---\s*\r?\n(.*?)\r?\n---\s*(?:\r?\n|$)", re.DOTALL)

_KIND_TO_USER_SOURCE: dict[str, tuple[str, str]] = {
    ContentKind.DOC.value: (SourceType.USER_DOC.value, "文档库"),
    ContentKind.NOTE.value: (SourceType.USER_NOTE.value, "备忘"),
    ContentKind.FILE.value: (SourceType.USER_FILE.value, "个人文件"),
}


class ImportAssetPayload(BaseModel):
    filename: str
    data_base64: str
    mime: str | None = None
    role: str = "inline"
    original_ref: str | None = None  # 原文中出现的相对引用（如 `../_assets/foo.png`），落盘后自动改写为 `/api/assets/<id>`


class LibraryImportItem(BaseModel):
    markdown: str
    kind: str = ContentKind.DOC.value
    title: str | None = None
    author: str | None = None
    url: str | None = None
    published_at: str | None = None
    original_path: str | None = None
    external_id: str | None = None
    tags: list[str] | None = None
    initial_status: str | None = None  # 备忘历史导入（如 Apple Notes）可显式传 processed
    assets: list[ImportAssetPayload] = Field(default_factory=list)


class LibraryImportRequest(BaseModel):
    items: list[LibraryImportItem] | None = None
    # 单篇直传简写兼容
    markdown: str | None = None
    kind: str = ContentKind.DOC.value
    title: str | None = None
    author: str | None = None
    url: str | None = None
    published_at: str | None = None
    original_path: str | None = None
    external_id: str | None = None
    tags: list[str] | None = None
    initial_status: str | None = None
    assets: list[ImportAssetPayload] = Field(default_factory=list)


def _parse_frontmatter(md_text: str) -> tuple[dict[str, Any], str]:
    """轻量解析 YAML frontmatter（不强耦合外部复杂对象，支持标量与列表）"""
    m = _FRONTMATTER_RE.match(md_text or "")
    if not m:
        return {}, md_text or ""

    raw_yaml = m.group(1)
    body = (md_text or "")[m.end():]
    meta: dict[str, Any] = {}
    try:
        import yaml  # PyYAML（若环境已装优先用）

        loaded = yaml.safe_load(raw_yaml)
        if isinstance(loaded, dict):
            for k, v in loaded.items():
                if hasattr(v, "isoformat"):
                    meta[str(k)] = v.isoformat()
                else:
                    meta[str(k)] = v
            return meta, body
    except Exception:
        pass

    current_list_key: str | None = None
    for line in raw_yaml.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("- ") and current_list_key:
            val = stripped[2:].strip().strip('"').strip("'")
            meta.setdefault(current_list_key, []).append(val)
            continue
        current_list_key = None
        if ":" in line:
            k, v = line.split(":", 1)
            key = k.strip()
            val = v.strip()
            if not val:
                current_list_key = key
                meta[key] = []
            elif val.startswith("[") and val.endswith("]"):
                parts = [p.strip().strip('"').strip("'") for p in val[1:-1].split(",") if p.strip()]
                meta[key] = parts
            else:
                meta[key] = val.strip('"').strip("'")
    return meta, body


def _parse_flexible_datetime(val: Any) -> datetime | None:
    if val is None or val == "":
        return None
    s = str(val).strip()
    for candidate in (s, s.replace("Z", "+00:00")):
        try:
            dt = datetime.fromisoformat(candidate)
            return dt.replace(tzinfo=None)
        except ValueError:
            pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d", "%Y/%m/%d"):
        try:
            return datetime.strptime(s[:19], fmt)
        except ValueError:
            continue
    # 兼容 Apple Notes 导出格式：2021年1月10日 星期日 23:56:05
    m_cn = re.search(
        r"(\d{4})年(\d{1,2})月(\d{1,2})日(?:\s*星期\S+)?(?:\s*(\d{1,2}):(\d{1,2})(?::(\d{1,2}))?)?",
        s,
    )
    if m_cn:
        y, mo, d = int(m_cn.group(1)), int(m_cn.group(2)), int(m_cn.group(3))
        hh = int(m_cn.group(4) or 0)
        mm = int(m_cn.group(5) or 0)
        ss = int(m_cn.group(6) or 0)
        try:
            return datetime(y, mo, d, hh, mm, ss)
        except ValueError:
            pass
    return None


def _get_or_create_library_source(db: Session, kind: str) -> SourceConfig:
    stype, default_name = _KIND_TO_USER_SOURCE.get(kind, (SourceType.USER_DOC.value, "文档库"))
    existing = db.query(SourceConfig).filter(SourceConfig.source_type == stype).first()
    if existing:
        return existing
    src = SourceConfig(
        id=uuid.uuid4().hex,
        name=default_name,
        source_type=stype,
        schedule_enabled=False,
        schedule_mode="manual",
        is_active=True,
    )
    db.add(src)
    db.flush()
    return src


@router.post("/import")
def import_library_markdown(body: LibraryImportRequest, db: Session = Depends(get_db)):
    """通用 Markdown + frontmatter 导入接口（按 `external_id / original_path / 标题哈希` 幂等）"""
    batch = list(body.items or [])
    if not batch and body.markdown is not None:
        batch.append(
            LibraryImportItem(
                markdown=body.markdown,
                kind=body.kind,
                title=body.title,
                author=body.author,
                url=body.url,
                published_at=body.published_at,
                original_path=body.original_path,
                external_id=body.external_id,
                tags=body.tags,
                initial_status=body.initial_status,
                assets=body.assets,
            )
        )
    if not batch:
        return error_response(400, "请提供至少一条待导入内容（items 或 markdown）")

    created_count = 0
    updated_count = 0
    results: list[dict[str, Any]] = []
    now = utcnow()

    for idx, entry in enumerate(batch):
        target_kind = (entry.kind or body.kind or ContentKind.DOC.value).strip()
        kspec = get_kind_spec(target_kind)
        if not kspec or target_kind not in KINDS:
            return error_response(400, f"第 {idx + 1} 条: 未知的 kind='{target_kind}'")
        if kspec.retention != "forever":
            return error_response(400, f"第 {idx + 1} 条: kind='{target_kind}' 不是永久资料库类型，不支持导入")

        fm, md_body = _parse_frontmatter(entry.markdown)

        # 标题推导优先级：显式参数 > frontmatter.title > 首行一级标题 > original_path 文件名 > 正文首行
        title = (entry.title or str(fm.get("title") or "")).strip()
        if not title:
            for line in md_body.splitlines():
                s = line.strip()
                if s.startswith("# "):
                    title = s[2:].strip()[:200]
                    break
        if not title and entry.original_path:
            title = entry.original_path.rsplit("/", 1)[-1].removesuffix(".md")
        if not title:
            first_nonempty = next((ln.strip() for ln in md_body.splitlines() if ln.strip()), "")
            title = re.sub(r"^#+\s*", "", first_nonempty)[:120] or f"未命名{kspec.label}"

        pub_raw = (
            entry.published_at
            or fm.get("published_at")
            or fm.get("created")
            or fm.get("date")
            or fm.get("created_at")
        )
        pub_dt = _parse_flexible_datetime(pub_raw)
        if pub_dt is None and entry.original_path:
            m_date = re.search(r"(\d{4}-\d{2}-\d{2})", entry.original_path)
            if m_date:
                pub_dt = _parse_flexible_datetime(m_date.group(1))
        pub_dt = pub_dt or now

        author = (entry.author or str(fm.get("author") or "")).strip() or None
        url = (entry.url or str(fm.get("url") or fm.get("source_url") or fm.get("link") or "")).strip() or None

        # 幂等键：优先显式 external_id，其次 original_path，最后按 kind + 日期(备忘) + 规范化标题计算 sha256
        norm_title = re.sub(r"\s+", " ", title.strip().lower())
        dedup_seed = (
            entry.original_path.strip()
            if entry.original_path and entry.original_path.strip()
            else (
                f"{target_kind}:{pub_dt.strftime('%Y-%m-%d')}:{norm_title}"
                if target_kind == ContentKind.NOTE.value
                else f"{target_kind}:{norm_title}"
            )
        )
        ext_id = (entry.external_id or "").strip() or (
            f"import:{target_kind}:{hashlib.sha256(dedup_seed.encode('utf-8')).hexdigest()[:28]}"
        )

        source = _get_or_create_library_source(db, target_kind)
        existing = (
            db.query(ContentItem)
            .filter(ContentItem.source_id == source.id, ContentItem.external_id == ext_id)
            .first()
        )

        raw_payload: dict[str, Any] = {"frontmatter": fm, "imported_at": now.isoformat()}
        if entry.original_path:
            raw_payload["original_path"] = entry.original_path

        is_new = existing is None
        if is_new:
            item = ContentItem(
                id=uuid.uuid4().hex,
                kind=target_kind,
                source_id=source.id,
                title=title,
                external_id=ext_id,
                url=url,
                author=author,
                body=md_body.strip() or None,
                raw_data=raw_payload,
                published_at=pub_dt,
                collected_at=now,
                title_hash=compute_title_hash(title),
                pipeline_status=PipelineItemStatus.READY.value,
            )
            db.add(item)
            db.flush()
            created_count += 1
        else:
            item = existing
            item.title = title
            item.url = url or item.url
            item.author = author or item.author
            item.body = md_body.strip() or item.body
            item.raw_data = raw_payload
            item.published_at = pub_dt
            item.title_hash = compute_title_hash(title)
            item.pipeline_status = PipelineItemStatus.READY.value
            item.updated_at = now
            db.flush()
            updated_count += 1

        # 附件落地并改写正文引用
        body_rewritten = item.body or ""
        landed_asset_ids: list[str] = []
        for asset_in in entry.assets:
            try:
                raw_bytes = base64.b64decode(asset_in.data_base64)
            except Exception as e:
                return error_response(400, f"第 {idx + 1} 条附件 {asset_in.filename} base64 解码失败: {e}")
            mime = (
                asset_in.mime
                or mimetypes.guess_type(asset_in.filename)[0]
                or "application/octet-stream"
            )
            asset_obj = create_landed_asset(
                db,
                item.id,
                role=asset_in.role or "inline",
                raw_bytes=raw_bytes,
                # 稳定定位键：重复导入同一附件复用同一 asset 行（幂等），不会累积副本
                source_url=f"import:{asset_in.original_ref or asset_in.filename}",
                mime=mime,
                filename=asset_in.filename,
            )
            landed_asset_ids.append(asset_obj.id)
            local_url = f"/api/assets/{asset_obj.id}"
            for needle in filter(None, [asset_in.original_ref, asset_in.filename]):
                if needle in body_rewritten:
                    body_rewritten = body_rewritten.replace(needle, local_url)

        if landed_asset_ids:
            item.body = body_rewritten or None

        # 标签与备忘初始状态
        fm_tags = fm.get("tags")
        merged_tags: list[str] = []
        if isinstance(fm_tags, list):
            merged_tags.extend(str(t).strip() for t in fm_tags if str(t).strip())
        elif isinstance(fm_tags, str) and fm_tags.strip():
            merged_tags.extend(t.strip() for t in fm_tags.split(",") if t.strip())
        if entry.tags:
            merged_tags.extend(t.strip() for t in entry.tags if t and t.strip())
        merged_tags = list(dict.fromkeys(merged_tags))
        if merged_tags:
            set_attitude(db, item, "tags", merged_tags, origin="manual")

        if target_kind == ContentKind.NOTE.value:
            st = db.get(ItemState, item.id)
            desired_status = (entry.initial_status or str(fm.get("status") or "")).strip() or "inbox"
            if desired_status in ("inbox", "processed") and (not st or not st.status or entry.initial_status):
                set_attitude(db, item, "status", desired_status, origin="manual")

        db.flush()
        export_library_item(db, item)
        results.append(
            {
                "id": item.id,
                "kind": item.kind,
                "title": item.title,
                "external_id": item.external_id,
                "original_path": entry.original_path,
                "created": is_new,
                "assets_landed": len(landed_asset_ids),
            }
        )

    db.commit()
    return {
        "code": 0,
        "data": {
            "total": len(results),
            "created": created_count,
            "updated": updated_count,
            "items": results,
        },
        "message": f"导入完成：新增 {created_count} 条，幂等更新 {updated_count} 条",
    }


@router.post("/rebuild-exports")
def trigger_rebuild_exports(db: Session = Depends(get_db)):
    """全量重建 `data/export/<kind>/<yyyy>/<id>.md` 派生目录"""
    stats = rebuild_all_exports(db)
    return {"code": 0, "data": stats, "message": f"已重建 {stats['exported']} 份导出文件"}
