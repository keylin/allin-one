#!/usr/bin/env python3
"""v1 -> v2 全量数据迁移脚本（阶段 3 迁移演练与阶段 4 正式割接共用）

设计依据:
  - docs/design_data_model.md §4.2, §9
  - the-one `_spec/goal/30-模型.md` §1.3, `50-用例.md` §2.3
  - the-one `_spec/决策记录.md` D13–D17, D26, D31, D33–D35, D37–D40

运行环境（在 allin-one-v2 容器或工作目录为 backend/ 的环境中）:
  python /repo/scripts/migration/migrate_v1_to_v2.py \
    --v1-db-url "postgresql://postgres:xxx@postgres-v2:5432/allinone_v1_snap" \
    --v1-data-dir "/v1_data" \
    --reset-v2 \
    --pause-schedules
"""

from __future__ import annotations

import argparse
import json
import mimetypes
import os
import re
import shutil
import sys
import time
import uuid
from datetime import date, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert as pg_insert

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parents[1]
BACKEND_DIR = Path("/app") if Path("/app/alembic.ini").exists() else (REPO_ROOT / "backend")
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.core.config import settings
from app.core.database import SessionLocal, engine as v2_engine
from app.core.time import utcnow
from app.models.content import (
    Asset,
    CollectionRecord,
    ContentItem,
    DataPoint,
    ItemEvent,
    ItemLink,
    ItemState,
    PipelineItemStatus,
    SourceConfig,
)
from app.models.credential import PlatformCredential
from app.models.kinds import ContentKind
from app.models.series_registry import build_akshare_series_key
from app.models.source_types import SourceType
from app.models.sync_progress import SyncTaskProgress
from app.models.system_setting import SystemSetting
from app.services.blob_store import (
    blobs_dir,
    compute_file_sha256,
    compute_sha256,
    land_asset_from_file,
    put_blob_from_file,
)
from app.services.film_library import poster_source_url
from app.services.item_events import rebuild_all_states
from app.services.library_export import export_root_dir, rebuild_all_exports
from app.services.media_detection import detect_media_for_content
from app.services.promotion import _extract_raw_html, ensure_promotion_skeleton
from app.tasks.procrastinate_app import sync_defer
from app.tasks.promotion_tasks import run_post_promotion

LEGACY_MEDIA_URL_RE = re.compile(r"/api/media/([0-9a-f]{32})/images/([^\"')\s>]+)")


def _deterministic_id(namespace: str, key: str) -> str:
    return uuid.uuid5(uuid.NAMESPACE_URL, f"allin-v2-mig:{namespace}:{key}").hex


def _map_status_source_to_origin(status_source: str | None) -> str:
    mapping = {
        "manual": "manual",
        "emby_autofill": "sync:emby",
        "douban_import": "sync:douban",
    }
    return mapping.get(status_source or "", "manual")


def _map_kind(old_kind: str) -> str:
    if old_kind in ("article", "audio", "video"):
        return ContentKind.POST.value
    if old_kind in {k.value for k in ContentKind}:
        return old_kind
    return ContentKind.POST.value


def _map_media_role_and_mime(media_type: str, filename: str | None, url: str | None) -> tuple[str, str]:
    guessed = mimetypes.guess_type(filename or url or "")[0]
    if media_type == "image":
        return "inline", guessed or "image/jpeg"
    if media_type == "audio":
        return "enclosure", guessed or "audio/mpeg"
    if media_type == "video":
        return "enclosure", guessed or "video/mp4"
    if media_type == "ebook":
        return "file", guessed or "application/epub+zip"
    return "file", guessed or "application/octet-stream"


def _resolve_v1_file(v1_data_dir: Path, local_path: str | None) -> Path | None:
    if not local_path:
        return None
    rel = local_path.strip().lstrip("/")
    if rel.startswith("data/"):
        rel = rel[len("data/"):]
    cand = v1_data_dir / rel
    if cand.is_file():
        return cand
    alt = Path(local_path)
    if alt.is_file():
        return alt
    return None


def reset_v2_state() -> None:
    """清空 v2 库全部业务/运行数据与 blobs、export 目录"""
    print("[reset] 清空 v2 数据库业务表、队列与本地 blobs/export 目录...")
    with v2_engine.begin() as conn:
        conn.execute(
            sa.text(
                """
                TRUNCATE TABLE
                    item_events,
                    item_states,
                    item_links,
                    assets,
                    captures,
                    data_points,
                    content_items,
                    collection_records,
                    sync_task_progress,
                    source_configs,
                    platform_credentials,
                    system_settings,
                    procrastinate_events,
                    procrastinate_jobs
                RESTART IDENTITY CASCADE
                """
            )
        )
    for target_dir in (blobs_dir(), export_root_dir()):
        if target_dir.exists():
            for child in target_dir.iterdir():
                if child.is_dir():
                    shutil.rmtree(child)
                else:
                    child.unlink()


def _chunked(seq: list[dict[str, Any]], size: int = 2000):
    for i in range(0, len(seq), size):
        yield seq[i : i + size]


def _make_asset_dict_from_file(
    *,
    asset_id: str,
    content_id: str,
    role: str,
    source_url: str | None,
    file_path: Path,
    mime: str | None,
    filename: str | None,
    meta: dict[str, Any] | None,
    created_at: datetime,
) -> dict[str, Any]:
    fname = filename or file_path.name
    eff_mime = mime or mimetypes.guess_type(fname)[0] or "application/octet-stream"
    size = file_path.stat().st_size
    if size < settings.INLINE_ASSET_MAX_BYTES:
        raw_bytes = file_path.read_bytes()
        sha = compute_sha256(raw_bytes)
        data_col: bytes | None = raw_bytes
        path_col: str | None = None
    else:
        sha, size = put_blob_from_file(file_path)
        data_col = None
        path_col = sha

    return {
        "id": asset_id,
        "content_id": content_id,
        "role": role,
        "source_url": source_url,
        "filename": fname,
        "mime": eff_mime,
        "size": size,
        "state": "landed",
        "sha256": sha,
        "data": data_col,
        "path": path_col,
        "meta": meta,
        "created_at": created_at,
        "updated_at": created_at,
    }


def _rewrite_body_images_for_post(body: str | None, content_id: str, fname_to_asset: dict[tuple[str, str], str]) -> str | None:
    if not body or "/api/media/" not in body:
        return body

    def _repl(m: re.Match) -> str:
        cid, fname = m.group(1), m.group(2)
        aid = fname_to_asset.get((cid, fname))
        return f"/api/assets/{aid}" if aid else m.group(0)

    return LEGACY_MEDIA_URL_RE.sub(_repl, body)


def _finalize_offline_doc_promotion(
    doc: ContentItem,
    post_id: str,
    doc_assets: list[Asset],
    post_asset_to_doc_asset: dict[str, str],
    fname_to_doc_asset: dict[tuple[str, str], str],
) -> tuple[bool, str]:
    """尝试仅用已落地的本地资源完成 doc 正文改写与晋升校验，无需发起外网请求"""
    raw = doc.raw_data if isinstance(doc.raw_data, dict) else {}
    body = doc.body or _extract_raw_html(raw)
    if not body or not body.strip():
        return False, "empty_body"

    # 1. 先替换旧 /api/media/<cid>/images/<fname> 与原 post 的 /api/assets/<post_asset_id>
    if "/api/media/" in body:
        body = LEGACY_MEDIA_URL_RE.sub(
            lambda m: f"/api/assets/{fname_to_doc_asset[(m.group(1), m.group(2))]}"
            if (m.group(1), m.group(2)) in fname_to_doc_asset
            else m.group(0),
            body,
        )
    for paid, daid in post_asset_to_doc_asset.items():
        if f"/api/assets/{paid}" in body:
            body = body.replace(f"/api/assets/{paid}", f"/api/assets/{daid}")

    src_url_to_landed_id = {
        a.source_url: a.id for a in doc_assets if a.state == "landed" and a.source_url
    }

    rewritten_ok = True
    if "<img" in body.lower():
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
            w, h = img.get("width", ""), img.get("height", "")
            try:
                if (w and int(w) < 16) or (h and int(h) < 16):
                    img.decompose()
                    continue
            except (TypeError, ValueError):
                pass
            matched_id = src_url_to_landed_id.get(resolved) or src_url_to_landed_id.get(src)
            if matched_id:
                img["src"] = f"/api/assets/{matched_id}"
            else:
                rewritten_ok = False
        body = str(soup)

    doc.body = body
    unlanded = [a for a in doc_assets if a.state != "landed"]
    if bool((doc.body or "").strip()) and not unlanded and rewritten_ok:
        doc.pipeline_status = PipelineItemStatus.READY.value
        doc.updated_at = utcnow()
        return True, "ready"
    return False, f"unlanded={len(unlanded)},rewritten_ok={rewritten_ok}"


def run_migration(
    *,
    v1_db_url: str,
    v1_data_dir: Path,
    reset_v2: bool,
    pause_schedules: bool,
    defer_unlanded_promotions: bool,
    manifest_out: Path | None,
) -> dict[str, Any]:
    t0 = time.monotonic()
    if reset_v2:
        reset_v2_state()

    v1_engine = sa.create_engine(v1_db_url)
    now = utcnow()
    stats: dict[str, Any] = {}

    with v1_engine.connect() as v1_conn:
        # 1. platform_credentials & system_settings & source_configs
        creds = [dict(r._mapping) for r in v1_conn.execute(sa.text("SELECT * FROM platform_credentials"))]
        sys_settings = [dict(r._mapping) for r in v1_conn.execute(sa.text("SELECT * FROM system_settings"))]
        sources = [dict(r._mapping) for r in v1_conn.execute(sa.text("SELECT * FROM source_configs"))]

        paused_source_ids: list[str] = []
        src_rows: list[dict[str, Any]] = []
        source_by_id: dict[str, dict[str, Any]] = {}
        for s in sources:
            source_by_id[s["id"]] = s
            sched_enabled = bool(s["schedule_enabled"])
            if pause_schedules and sched_enabled:
                paused_source_ids.append(s["id"])
                sched_enabled = False
            src_rows.append(
                {
                    "id": s["id"],
                    "name": s["name"],
                    "source_type": s["source_type"],
                    "url": s["url"],
                    "description": s["description"],
                    "schedule_enabled": sched_enabled,
                    "schedule_mode": s.get("schedule_mode") or "auto",
                    "schedule_interval_override": s.get("schedule_interval_override"),
                    "calculated_interval": s.get("calculated_interval"),
                    "next_collection_at": s.get("next_collection_at"),
                    "periodicity_data": s.get("periodicity_data"),
                    "periodicity_updated_at": s.get("periodicity_updated_at"),
                    "hotspot_level": s.get("hotspot_level"),
                    "hotspot_detected_at": s.get("hotspot_detected_at"),
                    "config_json": s.get("config_json"),
                    "credential_id": s.get("credential_id"),
                    "auto_cleanup_enabled": bool(s.get("auto_cleanup_enabled") or False),
                    "retention_days": s.get("retention_days"),
                    "last_collected_at": s.get("last_collected_at"),
                    "consecutive_failures": s.get("consecutive_failures") or 0,
                    "is_active": bool(s["is_active"]) if s["is_active"] is not None else True,
                    "created_at": s.get("created_at") or now,
                    "updated_at": s.get("updated_at") or now,
                }
            )

        with v2_engine.begin() as v2_conn:
            if creds:
                v2_conn.execute(pg_insert(PlatformCredential.__table__).on_conflict_do_nothing(), creds)
            if sys_settings:
                v2_conn.execute(pg_insert(SystemSetting.__table__).on_conflict_do_nothing(), sys_settings)
            if src_rows:
                v2_conn.execute(pg_insert(SourceConfig.__table__).on_conflict_do_nothing(), src_rows)

        stats["platform_credentials"] = len(creds)
        stats["system_settings"] = len(sys_settings)
        stats["source_configs"] = len(src_rows)
        stats["paused_schedules"] = len(paused_source_ids)
        print(f"[1/8] 已迁入凭证 {len(creds)} 条、系统设置 {len(sys_settings)} 条、数据源 {len(src_rows)} 个（暂停调度 {len(paused_source_ids)} 个）")

        # 2. collection_records & sync_task_progress
        col_recs = [dict(r._mapping) for r in v1_conn.execute(sa.text("SELECT * FROM collection_records"))]
        sync_progs = [dict(r._mapping) for r in v1_conn.execute(sa.text("SELECT * FROM sync_task_progress"))]
        for sp in sync_progs:
            if sp.get("status") in ("pending", "running"):
                sp["status"] = "failed"
                sp["error_message"] = sp.get("error_message") or "migrated stale running state"

        with v2_engine.begin() as v2_conn:
            for chunk in _chunked(col_recs, 5000):
                v2_conn.execute(pg_insert(CollectionRecord.__table__).on_conflict_do_nothing(), chunk)
            for chunk in _chunked(sync_progs, 1000):
                v2_conn.execute(pg_insert(SyncTaskProgress.__table__).on_conflict_do_nothing(), chunk)
        stats["collection_records"] = len(col_recs)
        stats["sync_task_progress"] = len(sync_progs)
        print(f"[2/8] 已迁入采集历史 {len(col_recs)} 条、同步进度 {len(sync_progs)} 条")

        # 3. content_items & duplicate_of links
        v1_items = [dict(r._mapping) for r in v1_conn.execute(sa.text("SELECT * FROM content_items"))]
        valid_cids = {it["id"] for it in v1_items}
        content_rows: list[dict[str, Any]] = []
        dup_links: list[dict[str, Any]] = []
        film_raw_by_id: dict[str, dict[str, Any]] = {}
        v1_item_by_id: dict[str, dict[str, Any]] = {}

        for it in v1_items:
            v1_item_by_id[it["id"]] = it
            src = source_by_id.get(it["source_id"] or "")
            if src and src.get("source_type") == SourceType.SYSTEM_NOTIFICATION.value:
                new_kind = ContentKind.BRIEF.value
            else:
                new_kind = _map_kind(it["kind"])

            if new_kind == ContentKind.FILM.value:
                film_raw_by_id[it["id"]] = it["raw_data"] if isinstance(it["raw_data"], dict) else {}

            old_st = it.get("status") or "ready"
            p_status = "failed" if old_st == "failed" else PipelineItemStatus.READY.value

            ar = it.get("analysis_result")
            if isinstance(ar, dict) and ar and "produced_at" not in ar and "producers" not in ar:
                ar = {
                    "legacy": {
                        **ar,
                        "model": "legacy-v1",
                        "model_version": "unknown",
                        "prompt_version": "legacy",
                        "produced_at": (it.get("updated_at") or it.get("created_at") or now).isoformat(),
                    }
                }

            body_text = it.get("processed_content")
            body_text = body_text if (body_text and body_text.strip()) else None

            content_rows.append(
                {
                    "id": it["id"],
                    "source_id": it["source_id"],
                    "capture_id": None,
                    "kind": new_kind,
                    "title": it["title"],
                    "external_id": it["external_id"],
                    "url": it["url"],
                    "author": it["author"],
                    "raw_data": it["raw_data"],
                    "body": body_text,
                    "analysis_result": ar,
                    "pipeline_status": p_status,
                    "published_at": it["published_at"],
                    "collected_at": it["collected_at"] or it["created_at"] or now,
                    "title_hash": it["title_hash"],
                    "created_at": it["created_at"] or now,
                    "updated_at": it["updated_at"] or now,
                }
            )

            dup_of = it.get("duplicate_of_id")
            if dup_of and dup_of in valid_cids and dup_of != it["id"]:
                dup_links.append(
                    {
                        "from_id": it["id"],
                        "to_id": dup_of,
                        "rel": "duplicate_of",
                        "origin": "system",
                        "created_at": it["collected_at"] or it["created_at"] or now,
                        "meta": {"migrated": True},
                    }
                )

        with v2_engine.begin() as v2_conn:
            for chunk in _chunked(content_rows, 1000):
                v2_conn.execute(pg_insert(ContentItem.__table__).on_conflict_do_nothing(), chunk)
            if dup_links:
                v2_conn.execute(pg_insert(ItemLink.__table__).on_conflict_do_nothing(), dup_links)

        stats["content_items"] = len(content_rows)
        stats["duplicate_links"] = len(dup_links)
        print(f"[3/8] 已迁入内容条目 {len(content_rows)} 条、去重关系 {len(dup_links)} 条")

        # 4. 收编海报 data/posters/ -> assets(role='poster', state='landed')
        posters_dir = v1_data_dir / "posters"
        newest_poster_by_cid: dict[str, Path] = {}
        if posters_dir.is_dir():
            for fp in posters_dir.iterdir():
                if not fp.is_file():
                    continue
                prefix = fp.name.split("-", 1)[0]
                if len(prefix) == 32 and prefix in film_raw_by_id:
                    prev = newest_poster_by_cid.get(prefix)
                    if prev is None or fp.stat().st_mtime >= prev.stat().st_mtime:
                        newest_poster_by_cid[prefix] = fp

        poster_asset_rows: list[dict[str, Any]] = []
        for cid, fp in sorted(newest_poster_by_cid.items()):
            raw = film_raw_by_id.get(cid) or {}
            poster_meta = raw.get("poster") if isinstance(raw.get("poster"), dict) else {}
            src_url = poster_source_url(poster_meta) if poster_meta else f"legacy://poster/{fp.name}"
            if not src_url:
                src_url = f"legacy://poster/{fp.name}"
            aid = _deterministic_id("poster", cid)
            poster_asset_rows.append(
                _make_asset_dict_from_file(
                    asset_id=aid,
                    content_id=cid,
                    role="poster",
                    source_url=src_url,
                    file_path=fp,
                    mime=None,
                    filename=f"{cid}-poster{fp.suffix.lower() or '.jpg'}",
                    meta={"migrated_poster_file": fp.name},
                    created_at=v1_item_by_id[cid].get("created_at") or now,
                )
            )

        with v2_engine.begin() as v2_conn:
            for chunk in _chunked(poster_asset_rows, 250):
                v2_conn.execute(pg_insert(Asset.__table__).on_conflict_do_nothing(), chunk)

        stats["poster_assets"] = len(poster_asset_rows)
        print(f"[4/8] 已收编影视海报 {len(poster_asset_rows)} 张进 assets(bytea)")

        # 5. 收编 media_items -> assets + 被收藏图片提升为 file + 被收藏音频触发所属 post 收藏（D34, D35）
        v1_medias = [dict(r._mapping) for r in v1_conn.execute(sa.text("SELECT * FROM media_items"))]
        media_asset_rows: list[dict[str, Any]] = []
        elevated_file_items: list[dict[str, Any]] = []
        elevated_file_assets: list[dict[str, Any]] = []
        elevated_file_links: list[dict[str, Any]] = []
        elevated_file_events: list[dict[str, Any]] = []
        audio_promoted_posts: dict[str, datetime] = {}  # post_id -> favorited_at
        playback_positions: dict[str, int] = {}
        played_events: list[dict[str, Any]] = []
        fname_to_post_asset: dict[tuple[str, str], str] = {}

        user_file_source_id: str | None = None
        for s in src_rows:
            if s["source_type"] == SourceType.USER_FILE.value:
                user_file_source_id = s["id"]
                break

        need_file_source = any(
            m["is_favorited"] and m["media_type"] == "image" and _resolve_v1_file(v1_data_dir, m.get("local_path"))
            for m in v1_medias
        )
        if need_file_source and not user_file_source_id:
            user_file_source_id = _deterministic_id("source", "user.file")
            with v2_engine.begin() as v2_conn:
                v2_conn.execute(
                    pg_insert(SourceConfig.__table__).on_conflict_do_nothing(),
                    [
                        {
                            "id": user_file_source_id,
                            "name": "个人文件",
                            "source_type": SourceType.USER_FILE.value,
                            "schedule_enabled": False,
                            "schedule_mode": "manual",
                            "auto_cleanup_enabled": False,
                            "consecutive_failures": 0,
                            "is_active": True,
                            "created_at": now,
                            "updated_at": now,
                        }
                    ],
                )

        for m in v1_medias:
            cid = m["content_id"]
            if cid not in valid_cids:
                continue
            role, default_mime = _map_media_role_and_mime(m["media_type"], m.get("filename"), m.get("original_url"))
            local_fp = _resolve_v1_file(v1_data_dir, m.get("local_path")) if m.get("status") == "downloaded" else None
            m_created = m.get("created_at") or now

            if local_fp is not None:
                adict = _make_asset_dict_from_file(
                    asset_id=m["id"],
                    content_id=cid,
                    role=role,
                    source_url=m["original_url"],
                    file_path=local_fp,
                    mime=default_mime,
                    filename=m.get("filename") or local_fp.name,
                    meta=m.get("metadata_json"),
                    created_at=m_created,
                )
                media_asset_rows.append(adict)
                if m.get("filename"):
                    fname_to_post_asset[(cid, m["filename"])] = m["id"]
            else:
                media_asset_rows.append(
                    {
                        "id": m["id"],
                        "content_id": cid,
                        "role": role,
                        "source_url": m["original_url"],
                        "filename": m.get("filename"),
                        "mime": default_mime,
                        "size": None,
                        "state": "referenced",
                        "sha256": None,
                        "data": None,
                        "path": None,
                        "meta": m.get("metadata_json"),
                        "created_at": m_created,
                        "updated_at": m_created,
                    }
                )

            if m.get("playback_position") and int(m["playback_position"]) > 0:
                playback_positions[cid] = max(playback_positions.get(cid, 0), int(m["playback_position"]))
            if m.get("last_played_at") is not None:
                played_events.append(
                    {
                        "id": _deterministic_id("played", m["id"]),
                        "content_id": cid,
                        "type": "played",
                        "at": m["last_played_at"],
                        "precision": "day",
                        "text": None,
                        "note": None,
                        "location": None,
                        "external_id": None,
                        "origin": "manual",
                        "capture_id": None,
                        "target_id": None,
                        "meta": {"migrated": True, "media_id": m["id"]},
                        "created_at": m["last_played_at"],
                    }
                )

            # D35: 被收藏的媒体处理
            if m.get("is_favorited"):
                fav_ts = m.get("favorited_at") or m_created
                if m["media_type"] == "image" and local_fp is not None:
                    parent_it = v1_item_by_id[cid]
                    file_cid = _deterministic_id("elevated-file", m["id"])
                    file_aid = _deterministic_id("elevated-file-asset", m["id"])
                    fname = m.get("filename") or local_fp.name
                    elevated_file_items.append(
                        {
                            "id": file_cid,
                            "source_id": user_file_source_id,
                            "capture_id": None,
                            "kind": ContentKind.FILE.value,
                            "title": f"{parent_it['title'][:60]} - {fname}",
                            "external_id": f"elevated-media:{m['id']}",
                            "url": m["original_url"],
                            "author": parent_it.get("author"),
                            "raw_data": {
                                "elevated_from_media_id": m["id"],
                                "parent_content_id": cid,
                                "original_url": m["original_url"],
                            },
                            "body": None,
                            "analysis_result": None,
                            "pipeline_status": PipelineItemStatus.READY.value,
                            "published_at": parent_it.get("published_at"),
                            "collected_at": fav_ts,
                            "title_hash": None,
                            "created_at": fav_ts,
                            "updated_at": fav_ts,
                        }
                    )
                    elevated_file_assets.append(
                        _make_asset_dict_from_file(
                            asset_id=file_aid,
                            content_id=file_cid,
                            role="file",
                            source_url=m["original_url"],
                            file_path=local_fp,
                            mime=default_mime,
                            filename=fname,
                            meta=m.get("metadata_json"),
                            created_at=fav_ts,
                        )
                    )
                    elevated_file_links.append(
                        {
                            "from_id": file_cid,
                            "to_id": cid,
                            "rel": "derived_from",
                            "origin": "manual",
                            "created_at": fav_ts,
                            "meta": {"migrated": True, "media_id": m["id"]},
                        }
                    )
                    elevated_file_events.append(
                        {
                            "id": _deterministic_id("elevated-file-fav", m["id"]),
                            "content_id": file_cid,
                            "type": "set:favorite",
                            "at": fav_ts,
                            "precision": None,
                            "text": None,
                            "note": None,
                            "location": None,
                            "external_id": None,
                            "origin": "manual",
                            "capture_id": None,
                            "target_id": None,
                            "meta": {"value": True, "migrated": True},
                            "created_at": fav_ts,
                        }
                    )
                elif m["media_type"] == "audio":
                    audio_promoted_posts[cid] = fav_ts

        with v2_engine.begin() as v2_conn:
            for chunk in _chunked(media_asset_rows, 250):
                v2_conn.execute(pg_insert(Asset.__table__).on_conflict_do_nothing(), chunk)
            if elevated_file_items:
                v2_conn.execute(pg_insert(ContentItem.__table__).on_conflict_do_nothing(), elevated_file_items)
                v2_conn.execute(pg_insert(Asset.__table__).on_conflict_do_nothing(), elevated_file_assets)
                v2_conn.execute(pg_insert(ItemLink.__table__).on_conflict_do_nothing(), elevated_file_links)

            # 改写原 post.body 中遗留的 /api/media/<cid>/images/<fname>
            if fname_to_post_asset:
                affected_cids = {cid for (cid, _) in fname_to_post_asset}
                rows_to_fix = v2_conn.execute(
                    sa.select(ContentItem.id, ContentItem.body).where(
                        ContentItem.id.in_(affected_cids), ContentItem.body.isnot(None)
                    )
                ).all()
                for r_cid, r_body in rows_to_fix:
                    new_body = _rewrite_body_images_for_post(r_body, r_cid, fname_to_post_asset)
                    if new_body != r_body:
                        v2_conn.execute(
                            sa.update(ContentItem).where(ContentItem.id == r_cid).values(body=new_body)
                        )

        # 为没有显式 media_items 的 RSS 播客/视频条目补登 referenced enclosure（与 v2 采集器行为一致）
        existing_enclosure_cids = {
            r["content_id"] for r in media_asset_rows if r["role"] == "enclosure"
        }
        detected_enclosures: list[dict[str, Any]] = []
        for cr in content_rows:
            if cr["kind"] == ContentKind.POST.value and cr["id"] not in existing_enclosure_cids:
                raw_d = cr["raw_data"] if isinstance(cr["raw_data"], dict) else {}
                for idx, det in enumerate(detect_media_for_content(cr["url"], raw_d)):
                    mime_d = "video/mp4" if det.media_type == "video" else "audio/mpeg"
                    detected_enclosures.append(
                        {
                            "id": _deterministic_id("det-enc", f"{cr['id']}:{idx}:{det.original_url}"),
                            "content_id": cr["id"],
                            "role": "enclosure",
                            "source_url": det.original_url,
                            "filename": None,
                            "mime": mime_d,
                            "size": None,
                            "state": "referenced",
                            "sha256": None,
                            "data": None,
                            "path": None,
                            "meta": None,
                            "created_at": cr["created_at"],
                            "updated_at": cr["created_at"],
                        }
                    )
        if detected_enclosures:
            with v2_engine.begin() as v2_conn:
                for chunk in _chunked(detected_enclosures, 500):
                    v2_conn.execute(pg_insert(Asset.__table__).on_conflict_do_nothing(), chunk)

        stats["media_assets"] = len(media_asset_rows)
        stats["elevated_image_files"] = len(elevated_file_items)
        stats["audio_favorited_parent_posts"] = len(audio_promoted_posts)
        print(
            f"[5/8] 已收编媒体资源 {len(media_asset_rows)} 条，提升被收藏图片为独立 file {len(elevated_file_items)} 条，"
            f"被收藏音频归并至所属 post {len(audio_promoted_posts)} 条"
        )

        # 6. 生成全部初始事件（watch_records / watch_logs / reading_progress / book_annotations / content_items 态度）
        watch_records = [dict(r._mapping) for r in v1_conn.execute(sa.text("SELECT * FROM watch_records"))]
        watch_logs = [dict(r._mapping) for r in v1_conn.execute(sa.text("SELECT * FROM watch_logs"))]
        reading_progs = [dict(r._mapping) for r in v1_conn.execute(sa.text("SELECT * FROM reading_progress"))]
        book_annots = [dict(r._mapping) for r in v1_conn.execute(sa.text("SELECT * FROM book_annotations"))]
        fin_points = [dict(r._mapping) for r in v1_conn.execute(sa.text("SELECT * FROM finance_data_points"))]

        wr_by_id: dict[str, dict[str, Any]] = {}
        event_rows: list[dict[str, Any]] = list(elevated_file_events) + list(played_events)
        observations: dict[str, dict[str, Any]] = {}  # cid -> {progress, extra}

        for cid, pos in playback_positions.items():
            observations.setdefault(cid, {"progress": None, "extra": {}})["extra"]["position"] = pos

        wr_status_cnt = wr_tags_cnt = 0
        for wr in watch_records:
            cid = wr["content_id"]
            if cid not in valid_cids:
                continue
            wr_by_id[wr["id"]] = wr
            ev_ts = wr.get("updated_at") or wr.get("created_at") or now
            origin = _map_status_source_to_origin(wr.get("status_source"))
            event_rows.append(
                {
                    "id": _deterministic_id("wr-status", wr["id"]),
                    "content_id": cid,
                    "type": "set:status",
                    "at": ev_ts,
                    "precision": None,
                    "text": None,
                    "note": None,
                    "location": None,
                    "external_id": None,
                    "origin": origin,
                    "capture_id": None,
                    "target_id": None,
                    "meta": {"value": wr["status"], "migrated": True},
                    "created_at": ev_ts,
                }
            )
            wr_status_cnt += 1
            tags = [t.strip() for t in (wr.get("tags") or []) if t and t.strip()]
            if tags:
                event_rows.append(
                    {
                        "id": _deterministic_id("wr-tags", wr["id"]),
                        "content_id": cid,
                        "type": "set:tags",
                        "at": ev_ts,
                        "precision": None,
                        "text": None,
                        "note": None,
                        "location": None,
                        "external_id": None,
                        "origin": "manual",
                        "capture_id": None,
                        "target_id": None,
                        "meta": {"value": tags, "migrated": True},
                        "created_at": ev_ts,
                    }
                )
                wr_tags_cnt += 1

        wl_cnt = 0
        for wl in watch_logs:
            wr = wr_by_id.get(wl["record_id"])
            if not wr:
                continue
            w_date: date | None = wl.get("watched_at")
            at_dt = datetime(w_date.year, w_date.month, w_date.day) if w_date else None
            w_meta: dict[str, Any] = {"migrated": True}
            if wl.get("my_rating") is not None:
                w_meta["rating"] = int(wl["my_rating"])
            event_rows.append(
                {
                    "id": wl["id"],
                    "content_id": wr["content_id"],
                    "type": "watched",
                    "at": at_dt,
                    "precision": wl.get("watched_precision"),
                    "text": None,
                    "note": wl.get("note"),
                    "location": None,
                    "external_id": None,
                    "origin": "manual",
                    "capture_id": None,
                    "target_id": None,
                    "meta": w_meta,
                    "created_at": wl.get("created_at") or now,
                }
            )
            wl_cnt += 1

        for rp in reading_progs:
            cid = rp["content_id"]
            if cid not in valid_cids:
                continue
            obs = observations.setdefault(cid, {"progress": None, "extra": {}})
            obs["progress"] = rp.get("progress")
            pos_dict = {
                k: rp.get(k)
                for k in ("cfi", "section_index", "section_title")
                if rp.get(k) is not None
            }
            if pos_dict:
                obs["extra"]["position"] = pos_dict

        for ba in book_annots:
            cid = ba["content_id"]
            if cid not in valid_cids:
                continue
            ev_type = ba.get("type") if ba.get("type") in ("highlight", "note") else "highlight"
            ev_ts = ba.get("updated_at") or ba.get("created_at") or now
            event_rows.append(
                {
                    "id": ba["id"],
                    "content_id": cid,
                    "type": ev_type,
                    "at": ev_ts,
                    "precision": None,
                    "text": ba.get("selected_text"),
                    "note": ba.get("note"),
                    "location": ba.get("location"),
                    "external_id": ba.get("external_id"),
                    "origin": "manual",
                    "capture_id": None,
                    "target_id": None,
                    "meta": {
                        "migrated": True,
                        **{k: ba.get(k) for k in ("color", "cfi_range", "section_index") if ba.get(k) is not None},
                    },
                    "created_at": ba.get("created_at") or now,
                }
            )

        read_cnt = opened_cnt = fav_post_cnt = 0
        favorited_post_ids: list[str] = []
        for it in v1_items:
            cid = it["id"]
            mapped_kind = _map_kind(it["kind"])
            if it.get("last_viewed_at") is not None and mapped_kind == ContentKind.POST.value:
                ts = it["last_viewed_at"]
                event_rows.append(
                    {
                        "id": _deterministic_id("post-read", cid),
                        "content_id": cid,
                        "type": "set:status",
                        "at": ts,
                        "precision": None,
                        "text": None,
                        "note": None,
                        "location": None,
                        "external_id": None,
                        "origin": "manual",
                        "capture_id": None,
                        "target_id": None,
                        "meta": {"value": "read", "migrated": True},
                        "created_at": ts,
                    }
                )
                read_cnt += 1

            if it.get("opened_at") is not None:
                ts = it["opened_at"]
                event_rows.append(
                    {
                        "id": _deterministic_id("opened", cid),
                        "content_id": cid,
                        "type": "opened",
                        "at": ts,
                        "precision": None,
                        "text": None,
                        "note": None,
                        "location": None,
                        "external_id": None,
                        "origin": "manual",
                        "capture_id": None,
                        "target_id": None,
                        "meta": {"migrated": True},
                        "created_at": ts,
                    }
                )
                opened_cnt += 1

            is_fav = bool(it.get("is_favorited")) or (cid in audio_promoted_posts)
            if is_fav:
                fav_ts = (
                    it.get("favorited_at")
                    or audio_promoted_posts.get(cid)
                    or it.get("updated_at")
                    or it.get("collected_at")
                    or now
                )
                event_rows.append(
                    {
                        "id": _deterministic_id("fav", cid),
                        "content_id": cid,
                        "type": "set:favorite",
                        "at": fav_ts,
                        "precision": None,
                        "text": None,
                        "note": None,
                        "location": None,
                        "external_id": None,
                        "origin": "manual",
                        "capture_id": None,
                        "target_id": None,
                        "meta": {"value": True, "migrated": True},
                        "created_at": fav_ts,
                    }
                )
                if mapped_kind == ContentKind.POST.value:
                    favorited_post_ids.append(cid)
                    fav_post_cnt += 1

        # finance_data_points -> data_points
        dp_rows: list[dict[str, Any]] = []
        for fp in fin_points:
            src = source_by_id.get(fp["source_id"]) or {}
            cfg = src.get("config_json") or {}
            if isinstance(cfg, str):
                try:
                    cfg = json.loads(cfg)
                except Exception:
                    cfg = {}
            indicator = cfg.get("indicator") or fp.get("category") or "legacy"
            series_key = build_akshare_series_key(indicator, cfg.get("params") if isinstance(cfg, dict) else None)
            ts = fp.get("published_at") or fp.get("collected_at") or now
            val = fp.get("value") if fp.get("value") is not None else (fp.get("close") or fp.get("unit_nav"))
            dp_rows.append(
                {
                    "id": fp["id"],
                    "series": series_key,
                    "source_id": fp["source_id"],
                    "ts": ts,
                    "value": val,
                    "meta": {
                        "date_key": fp.get("date_key"),
                        "category": fp.get("category"),
                        **{
                            k: fp.get(k)
                            for k in ("open", "high", "low", "close", "volume", "unit_nav", "cumulative_nav")
                            if fp.get(k) is not None
                        },
                    },
                    "created_at": fp.get("created_at") or now,
                }
            )

        with v2_engine.begin() as v2_conn:
            for chunk in _chunked(event_rows, 2000):
                v2_conn.execute(pg_insert(ItemEvent.__table__).on_conflict_do_nothing(), chunk)
            if dp_rows:
                for chunk in _chunked(dp_rows, 2000):
                    v2_conn.execute(pg_insert(DataPoint.__table__).on_conflict_do_nothing(), chunk)
            if observations:
                obs_rows = [
                    {
                        "content_id": cid,
                        "tags": [],
                        "progress": obs["progress"],
                        "extra": obs["extra"] or None,
                        "updated_at": now,
                    }
                    for cid, obs in observations.items()
                ]
                v2_conn.execute(pg_insert(ItemState.__table__).on_conflict_do_nothing(), obs_rows)

        stats["events_inserted"] = len(event_rows)
        stats["watch_status_events"] = wr_status_cnt
        stats["watch_tags_events"] = wr_tags_cnt
        stats["watched_events"] = wl_cnt
        stats["read_events"] = read_cnt
        stats["opened_events"] = opened_cnt
        stats["favorited_posts"] = fav_post_cnt
        print(
            f"[6/8] 已写入初始事件 {len(event_rows)} 条（影视状态 {wr_status_cnt} / 标签 {wr_tags_cnt} / 观看记录 {wl_cnt} / "
            f"已读 {read_cnt} / 打开 {opened_cnt} / 收藏 post {fav_post_cnt}）"
        )

    # 7. 全量投影 item_states + 处理收藏 post -> doc 晋升
    with SessionLocal() as db:
        proj_res = rebuild_all_states(db)
        stats["rebuilt_states"] = proj_res["rebuilt_items"]
        print(f"[7/8] 事件状态投影完成：{proj_res['rebuilt_items']} 条 item_states")

        promoted_ready = 0
        promoted_queued = 0
        for post_id in favorited_post_ids:
            post = db.get(ContentItem, post_id)
            if not post:
                continue
            doc = ensure_promotion_skeleton(db, post)
            if not doc:
                continue
            post_assets = db.query(Asset).filter(Asset.content_id == post.id).all()
            doc_assets = db.query(Asset).filter(Asset.content_id == doc.id).all()
            # 按 source_url + role 对齐原 post 资源与克隆出的 doc 资源
            post_to_doc_aid: dict[str, str] = {}
            fname_to_doc_aid: dict[tuple[str, str], str] = {}
            for pa in post_assets:
                matched = next(
                    (da for da in doc_assets if da.source_url == pa.source_url and da.role == pa.role),
                    None,
                )
                if matched:
                    post_to_doc_aid[pa.id] = matched.id
                    if pa.filename:
                        fname_to_doc_aid[(post.id, pa.filename)] = matched.id

            ok, _reason = _finalize_offline_doc_promotion(
                doc, post.id, doc_assets, post_to_doc_aid, fname_to_doc_aid
            )
            db.flush()
            if ok:
                promoted_ready += 1
            else:
                doc.pipeline_status = PipelineItemStatus.PENDING.value
                promoted_queued += 1
        db.commit()

        # 对尚未离线完备的晋升 doc 入队后台重试队列
        if defer_unlanded_promotions and promoted_queued > 0:
            pending_doc_ids = [
                did
                for (did,) in db.query(ContentItem.id)
                .filter(
                    ContentItem.kind == ContentKind.DOC.value,
                    ContentItem.pipeline_status != PipelineItemStatus.READY.value,
                )
                .all()
            ]
            for did in pending_doc_ids:
                sync_defer(run_post_promotion, doc_id=did)

        export_res = rebuild_all_exports(db)
        stats["promoted_docs_ready_offline"] = promoted_ready
        stats["promoted_docs_queued"] = promoted_queued
        stats["exported_markdown_files"] = export_res["exported"]
        print(
            f"[8/8] 收藏晋升处理完成：离线就绪 {promoted_ready} 篇，入队待抓取 {promoted_queued} 篇；"
            f"已导出永久资料库 Markdown {export_res['exported']} 份"
        )

    stats["elapsed_seconds"] = round(time.monotonic() - t0, 2)
    stats["paused_source_ids"] = paused_source_ids
    if manifest_out:
        manifest_out.parent.mkdir(parents=True, exist_ok=True)
        manifest_out.write_text(json.dumps(stats, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"=== v1 -> v2 迁移完成，总耗时 {stats['elapsed_seconds']}s ===")
    return stats


def main() -> int:
    parser = argparse.ArgumentParser(description="Migrate Allin-One v1 snapshot to v2 schema")
    parser.add_argument("--v1-db-url", required=True, help="只读 v1 快照库连接串")
    parser.add_argument("--v1-data-dir", required=True, help="只读 v1 data 目录路径（含 posters/ 与 media/）")
    parser.add_argument("--reset-v2", action="store_true", help="迁移前清空 v2 库与 blobs/export 目录")
    parser.add_argument("--pause-schedules", action="store_true", help="演练模式：暂停迁入源的定时调度开关")
    parser.add_argument(
        "--no-defer-promotions",
        action="store_true",
        help="不向 Procrastinate 投递未落地晋升任务（保留 pending 状态骨架供检查）",
    )
    parser.add_argument("--manifest-out", default="", help="输出迁移统计 JSON 文件路径")
    args = parser.parse_args()

    run_migration(
        v1_db_url=args.v1_db_url,
        v1_data_dir=Path(args.v1_data_dir),
        reset_v2=args.reset_v2,
        pause_schedules=args.pause_schedules,
        defer_unlanded_promotions=not args.no_defer_promotions,
        manifest_out=Path(args.manifest_out) if args.manifest_out else None,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
