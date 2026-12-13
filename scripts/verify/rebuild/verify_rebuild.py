#!/usr/bin/env python3
"""v1 -> v2 全量数据迁移自动对账、模型不变量与全文检索基准验证脚本（D31, D37）

设计依据:
  - the-one `_spec/goal/50-用例.md` §2.2, §2.3
  - the-one `_spec/决策记录.md` D31, D37
  - docs/design_data_model.md §8.6, §9

退出码:
  0 = 全部核对项通过（全绿）
  1 = 任一核对项未通过
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
from pathlib import Path
from typing import Any

import sqlalchemy as sa

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parents[2]
BACKEND_DIR = Path("/app") if Path("/app/alembic.ini").exists() else (REPO_ROOT / "backend")
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.core.database import SessionLocal, engine as v2_engine
from app.models.content import Asset, ContentItem, ItemEvent, ItemLink, ItemState, PipelineItemStatus, SourceConfig
from app.models.kinds import ContentKind, forever_retention_kinds
from app.services.blob_store import verify_blobs
from app.services.item_events import rebuild_all_states, sorted_watched_events
from app.services.search_service import search_items


class CheckReport:
    def __init__(self) -> None:
        self.checks: list[dict[str, Any]] = []
        self.failed = 0

    def record(self, name: str, ok: bool, detail: Any) -> None:
        status = "PASS" if ok else "FAIL"
        print(f"[{status}] {name}: {detail}")
        self.checks.append({"name": name, "ok": ok, "detail": detail})
        if not ok:
            self.failed += 1


def main() -> int:
    parser = argparse.ArgumentParser(description="Reconcile v1 snapshot against migrated v2 database")
    parser.add_argument("--v1-db-url", required=True, help="只读 v1 快照库连接串")
    parser.add_argument("--v1-data-dir", required=True, help="只读 v1 data 目录（核对海报基数）")
    parser.add_argument("--expect-archive", type=int, default=0, help="期望已导入的 archive/ 文档篇数（0=跳过）")
    parser.add_argument("--expect-apple-notes", type=int, default=0, help="期望已导入的 journal/ 历史备忘条数（0=跳过）")
    parser.add_argument("--expect-assets-files", type=int, default=0, help="期望已导入的 _assets/ 独立文件数（0=跳过）")
    parser.add_argument("--content-refs-json", default="", help="可选：the-one 中扫描出的 content:<id> 列表 JSON 文件")
    parser.add_argument("--report-out", default="", help="输出对账 JSON 报告路径")
    args = parser.parse_args()

    t0 = time.monotonic()
    rep = CheckReport()
    v1_engine = sa.create_engine(args.v1_db_url)
    v1_data_dir = Path(args.v1_data_dir)

    with v1_engine.connect() as v1_conn, SessionLocal() as db:
        # ── 1. 条数与 ID 稳定性逐表对账 ──
        v1_ids = {r[0] for r in v1_conn.execute(sa.text("SELECT id FROM content_items"))}
        v2_ids = {r[0] for r in db.execute(sa.text("SELECT id FROM content_items"))}
        missing_ids = v1_ids - v2_ids
        rep.record(
            "1a. 旧 content_items ID 100% 保留",
            len(missing_ids) == 0,
            f"v1={len(v1_ids)}, missing_in_v2={len(missing_ids)}",
        )

        if args.content_refs_json and Path(args.content_refs_json).is_file():
            ext_refs = json.loads(Path(args.content_refs_json).read_text("utf-8"))
            unresolved = [cid for cid in ext_refs if cid not in v2_ids]
            rep.record(
                "1b. the-one Markdown 中 content:<id> 引用可解析",
                len(unresolved) == 0,
                f"checked={len(ext_refs)}, unresolved={len(unresolved)}",
            )
        else:
            rep.record("1b. the-one Markdown 中 content:<id> 引用可解析", True, "0 条外部引用（无需解析）")

        v1_src_ids = {r[0] for r in v1_conn.execute(sa.text("SELECT id FROM source_configs"))}
        v2_src_ids = {r[0] for r in db.execute(sa.text("SELECT id FROM source_configs"))}
        rep.record(
            "1c. 数据源 ID 100% 保留",
            len(v1_src_ids - v2_src_ids) == 0,
            f"v1={len(v1_src_ids)}, v2_total={len(v2_src_ids)}",
        )

        v1_cred_cnt = v1_conn.execute(sa.text("SELECT count(*) FROM platform_credentials")).scalar() or 0
        v2_cred_cnt = db.execute(sa.text("SELECT count(*) FROM platform_credentials")).scalar() or 0
        rep.record("1d. 平台加密凭证条数一致", v1_cred_cnt == v2_cred_cnt, f"v1={v1_cred_cnt}, v2={v2_cred_cnt}")

        v1_stream_cnt = (
            v1_conn.execute(
                sa.text("SELECT count(*) FROM content_items WHERE kind IN ('article', 'audio', 'video')")
            ).scalar()
            or 0
        )
        v2_post_cnt = db.query(ContentItem).filter(ContentItem.kind == ContentKind.POST.value).count()
        rep.record(
            "1e. article/audio/video 合并为 post 条数一致",
            v1_stream_cnt == v2_post_cnt,
            f"v1_stream={v1_stream_cnt}, v2_post={v2_post_cnt}",
        )

        v1_film_cnt = v1_conn.execute(sa.text("SELECT count(*) FROM content_items WHERE kind = 'film'")).scalar() or 0
        v2_film_cnt = db.query(ContentItem).filter(ContentItem.kind == ContentKind.FILM.value).count()
        rep.record("1f. 影视条目数一致", v1_film_cnt == v2_film_cnt, f"v1={v1_film_cnt}, v2={v2_film_cnt}")

        v1_wr_cnt = v1_conn.execute(sa.text("SELECT count(*) FROM watch_records")).scalar() or 0
        v2_film_status_ev = (
            db.query(ItemEvent)
            .join(ContentItem, ContentItem.id == ItemEvent.content_id)
            .filter(ContentItem.kind == ContentKind.FILM.value, ItemEvent.type == "set:status")
            .count()
        )
        rep.record("1g. 影视状态 -> set:status 事件数一致", v1_wr_cnt == v2_film_status_ev, f"v1={v1_wr_cnt}, v2={v2_film_status_ev}")

        v1_tags_cnt = (
            v1_conn.execute(sa.text("SELECT count(*) FROM watch_records WHERE cardinality(tags) > 0")).scalar() or 0
        )
        v2_film_tags_ev = (
            db.query(ItemEvent)
            .join(ContentItem, ContentItem.id == ItemEvent.content_id)
            .filter(ContentItem.kind == ContentKind.FILM.value, ItemEvent.type == "set:tags")
            .count()
        )
        rep.record("1h. 影视标签 -> set:tags 事件数一致", v1_tags_cnt == v2_film_tags_ev, f"v1={v1_tags_cnt}, v2={v2_film_tags_ev}")

        v1_wl_cnt = v1_conn.execute(sa.text("SELECT count(*) FROM watch_logs")).scalar() or 0
        v2_watched_ev = db.query(ItemEvent).filter(ItemEvent.type == "watched").count()
        rep.record("1i. 观看记录 -> watched 事件数一致", v1_wl_cnt == v2_watched_ev, f"v1={v1_wl_cnt}, v2={v2_watched_ev}")

        v1_read_cnt = (
            v1_conn.execute(
                sa.text(
                    "SELECT count(*) FROM content_items "
                    "WHERE last_viewed_at IS NOT NULL AND kind IN ('article', 'audio', 'video')"
                )
            ).scalar()
            or 0
        )
        v2_read_states = (
            db.query(ItemState)
            .join(ContentItem, ContentItem.id == ItemState.content_id)
            .filter(ContentItem.kind == ContentKind.POST.value, ItemState.status == "read")
            .count()
        )
        rep.record("1j. 已读条目 -> post status=read 投影一致", v1_read_cnt == v2_read_states, f"v1={v1_read_cnt}, v2={v2_read_states}")

        v1_opened_cnt = (
            v1_conn.execute(sa.text("SELECT count(*) FROM content_items WHERE opened_at IS NOT NULL")).scalar() or 0
        )
        v2_opened_ev = db.query(ItemEvent).filter(ItemEvent.type == "opened").count()
        rep.record("1k. 打开记录 -> opened 事件数一致", v1_opened_cnt == v2_opened_ev, f"v1={v1_opened_cnt}, v2={v2_opened_ev}")

        v1_dup_cnt = (
            v1_conn.execute(
                sa.text(
                    "SELECT count(*) FROM content_items c "
                    "WHERE c.duplicate_of_id IS NOT NULL "
                    "AND c.duplicate_of_id <> c.id "
                    "AND EXISTS (SELECT 1 FROM content_items p WHERE p.id = c.duplicate_of_id)"
                )
            ).scalar()
            or 0
        )
        v2_dup_cnt = db.query(ItemLink).filter(ItemLink.rel == "duplicate_of").count()
        rep.record("1l. 去重关联 -> duplicate_of 链接数一致", v1_dup_cnt == v2_dup_cnt, f"v1={v1_dup_cnt}, v2={v2_dup_cnt}")

        # 被收藏图片 -> file 条目
        v1_fav_imgs = [
            dict(r._mapping)
            for r in v1_conn.execute(
                sa.text(
                    "SELECT id, local_path FROM media_items "
                    "WHERE is_favorited = true AND media_type = 'image' AND status = 'downloaded'"
                )
            )
        ]
        v2_elevated_files = (
            db.query(ContentItem)
            .filter(ContentItem.kind == ContentKind.FILE.value, ContentItem.external_id.like("elevated-media:%"))
            .count()
        )
        rep.record(
            "1m. 被收藏图片 -> 独立 file 条目数一致",
            len(v1_fav_imgs) == v2_elevated_files,
            f"v1_fav_images={len(v1_fav_imgs)}, v2_elevated_files={v2_elevated_files}",
        )

        # 收藏 post（含被收藏音频所属文章）-> set:favorite & 晋升 doc
        v1_fav_post_ids = {
            r[0]
            for r in v1_conn.execute(
                sa.text(
                    """
                    SELECT id FROM content_items WHERE is_favorited = true AND kind IN ('article', 'audio', 'video')
                    UNION
                    SELECT m.content_id FROM media_items m
                    JOIN content_items c ON c.id = m.content_id
                    WHERE m.is_favorited = true AND m.media_type = 'audio' AND c.kind IN ('article', 'audio', 'video')
                    """
                )
            )
        }
        v2_fav_post_ids = {
            r[0]
            for r in db.query(ItemState.content_id)
            .join(ContentItem, ContentItem.id == ItemState.content_id)
            .filter(ContentItem.kind == ContentKind.POST.value, ItemState.favorited_at.isnot(None))
            .all()
        }
        promoted_links = (
            db.query(ItemLink.to_id, ContentItem.id, ContentItem.pipeline_status)
            .join(ContentItem, ContentItem.id == ItemLink.from_id)
            .filter(ItemLink.rel == "derived_from", ContentItem.kind == ContentKind.DOC.value)
            .all()
        )
        promoted_by_post = {to_id: (doc_id, st) for to_id, doc_id, st in promoted_links}
        rep.record(
            "1n. 收藏 post 投影与 derived_from 晋升 doc 100% 对应",
            v1_fav_post_ids == v2_fav_post_ids and set(promoted_by_post.keys()) == v1_fav_post_ids,
            f"expected={len(v1_fav_post_ids)}, fav_states={len(v2_fav_post_ids)}, promoted_docs={len(promoted_by_post)}",
        )

        # 海报收编对账
        film_id_set = {
            r[0] for r in v1_conn.execute(sa.text("SELECT id FROM content_items WHERE kind = 'film'"))
        }
        posters_dir = v1_data_dir / "posters"
        expected_poster_films = set()
        if posters_dir.is_dir():
            for fp in posters_dir.iterdir():
                if fp.is_file():
                    pfx = fp.name.split("-", 1)[0]
                    if len(pfx) == 32 and pfx in film_id_set:
                        expected_poster_films.add(pfx)
        v2_poster_cnt = (
            db.query(Asset).filter(Asset.role == "poster", Asset.state == "landed").count()
        )
        rep.record(
            "1o. 影视海报收编进 assets(role=poster, landed) 数量一致",
            len(expected_poster_films) == v2_poster_cnt,
            f"disk_film_posters={len(expected_poster_films)}, v2_landed_posters={v2_poster_cnt}",
        )

        # ── 2. 影视逐部投影与评分比对（D31） ──
        v1_wrs = [dict(r._mapping) for r in v1_conn.execute(sa.text("SELECT * FROM watch_records"))]
        film_states = {
            s.content_id: s
            for s in db.query(ItemState)
            .join(ContentItem, ContentItem.id == ItemState.content_id)
            .filter(ContentItem.kind == ContentKind.FILM.value)
            .all()
        }
        film_events_by_cid: dict[str, list[ItemEvent]] = {}
        for ev in (
            db.query(ItemEvent)
            .join(ContentItem, ContentItem.id == ItemEvent.content_id)
            .filter(ContentItem.kind == ContentKind.FILM.value, ItemEvent.type == "watched")
            .all()
        ):
            film_events_by_cid.setdefault(ev.content_id, []).append(ev)

        status_mismatches = []
        tags_mismatches = []
        rating_mismatches = []
        for wr in v1_wrs:
            cid = wr["content_id"]
            if cid not in v2_ids:
                continue
            st = film_states.get(cid)
            proj_status = st.status if st else None
            if proj_status != wr["status"]:
                status_mismatches.append((cid, wr["status"], proj_status))
            exp_tags = [t.strip() for t in (wr.get("tags") or []) if t and t.strip()]
            got_tags = list(st.tags or []) if st else []
            if got_tags != exp_tags:
                tags_mismatches.append((cid, exp_tags, got_tags))

            w_evs = sorted_watched_events(film_events_by_cid.get(cid, []))
            latest_rated = next((e.meta.get("rating") for e in w_evs if e.meta.get("rating") is not None), None)
            proj_rating = st.rating if st else None
            if latest_rated != wr["my_rating"] or proj_rating != wr["my_rating"]:
                rating_mismatches.append((cid, wr["my_rating"], latest_rated, proj_rating))

        rep.record(
            "2a. 全部影片事件投影 status 与迁移前逐部一致",
            len(status_mismatches) == 0,
            f"checked={len(v1_wrs)}, mismatches={len(status_mismatches)}",
        )
        rep.record(
            "2b. 全部影片事件投影 tags 与迁移前逐部一致",
            len(tags_mismatches) == 0,
            f"checked={len(v1_wrs)}, mismatches={len(tags_mismatches)}",
        )
        rep.record(
            "2c. 最近一次 watched 评分与旧 my_rating 缓存逐部一致",
            len(rating_mismatches) == 0,
            f"checked={len(v1_wrs)}, mismatches={len(rating_mismatches)}",
        )

        # ── 3. 模型不变量核验（§2.2） ──
        null_origin_ev = (
            db.query(ItemEvent).filter(sa.or_(ItemEvent.origin.is_(None), ItemEvent.origin == "")).count()
        )
        rep.record("3a. 全部事件 origin 非空", null_origin_ev == 0, f"null_origin={null_origin_ev}")

        # 晋升完整性检查
        ready_doc_issues = []
        queued_or_retry_docs = 0
        for post_id, (doc_id, p_status) in promoted_by_post.items():
            if p_status == PipelineItemStatus.READY.value:
                doc_obj = db.get(ContentItem, doc_id)
                unlanded_cnt = (
                    db.query(Asset).filter(Asset.content_id == doc_id, Asset.state != "landed").count()
                )
                body_str = (doc_obj.body or "") if doc_obj else ""
                if not body_str.strip() or unlanded_cnt > 0 or "/api/media/" in body_str:
                    ready_doc_issues.append((doc_id, bool(body_str.strip()), unlanded_cnt))
            else:
                queued_or_retry_docs += 1
        rep.record(
            "3b. 已就绪晋升 doc 100% 满足正文/资源落地/路径改写，未就绪均在队列或失败待重试",
            len(ready_doc_issues) == 0,
            f"ready_ok={len(promoted_by_post) - queued_or_retry_docs}, queued_or_retry={queued_or_retry_docs}, issues={len(ready_doc_issues)}",
        )

        # 投影可重建性：快照现值 -> rebuild_all_states -> 零差异
        before_snap = {
            s.content_id: (s.status, s.rating, s.favorited_at, s.lead_at, s.note, tuple(s.tags or []))
            for s in db.query(ItemState).all()
        }
        rebuild_all_states(db)
        after_snap = {
            s.content_id: (s.status, s.rating, s.favorited_at, s.lead_at, s.note, tuple(s.tags or []))
            for s in db.query(ItemState).all()
        }
        proj_diffs = [
            cid for cid in (set(before_snap) | set(after_snap)) if before_snap.get(cid) != after_snap.get(cid)
        ]
        rep.record(
            "3c. item_states 从事件全量重建零差异（D14）",
            len(proj_diffs) == 0,
            f"states={len(after_snap)}, diffs={len(proj_diffs)}",
        )

        # ── 4. 资源完整性（磁盘 blobs + 数据库 bytea 全量 sha256 重算） ──
        blob_check = verify_blobs(db, check_hash=True)
        rep.record(
            "4a. 磁盘大文件 blobs 存在性与 sha256 校验",
            blob_check["ok"],
            f"checked_blob_assets={blob_check['checked_assets']}, missing={len(blob_check['missing_assets'])}, corrupted={len(blob_check['corrupted_assets'])}",
        )

        bytea_total = (
            db.execute(sa.text("SELECT count(*) FROM assets WHERE state = 'landed' AND data IS NOT NULL")).scalar()
            or 0
        )
        bytea_corrupt = (
            db.execute(
                sa.text(
                    "SELECT count(*) FROM assets "
                    "WHERE state = 'landed' AND data IS NOT NULL "
                    "AND encode(sha256(data), 'hex') <> sha256"
                )
            ).scalar()
            or 0
        )
        rep.record(
            "4b. Postgres bytea 内联资源全量 sha256 重算一致",
            bytea_corrupt == 0,
            f"checked_bytea_assets={bytea_total}, corrupted={bytea_corrupt}",
        )

        forever_unlanded = (
            db.query(Asset)
            .join(ContentItem, ContentItem.id == Asset.content_id)
            .filter(
                ContentItem.kind.in_(forever_retention_kinds()),
                ContentItem.pipeline_status == PipelineItemStatus.READY.value,
                Asset.state != "landed",
            )
            .count()
        )
        rep.record(
            "4c. 永久保留且 READY 的条目无未落地资源（D34）",
            forever_unlanded == 0,
            f"unlanded_in_ready_forever={forever_unlanded}",
        )

        # ── 5. the-one 历史文档库与 Apple Notes 备忘导入核对 ──
        if args.expect_archive > 0:
            arc_cnt = (
                db.execute(
                    sa.text(
                        "SELECT count(*) FROM content_items "
                        "WHERE kind = 'doc' AND raw_data->>'original_path' LIKE 'archive/%'"
                    )
                ).scalar()
                or 0
            )
            rep.record(
                "5a. the-one archive/ -> 文档库(doc) 篇数与原路径完整",
                arc_cnt == args.expect_archive,
                f"expected={args.expect_archive}, actual={arc_cnt}",
            )

        if args.expect_apple_notes > 0:
            note_cnt = (
                db.execute(
                    sa.text(
                        "SELECT count(*) FROM content_items "
                        "WHERE kind = 'note' AND raw_data->>'original_path' LIKE 'journal/%'"
                    )
                ).scalar()
                or 0
            )
            note_proc_cnt = (
                db.execute(
                    sa.text(
                        "SELECT count(*) FROM content_items c "
                        "JOIN item_states s ON s.content_id = c.id "
                        "WHERE c.kind = 'note' AND c.raw_data->>'original_path' LIKE 'journal/%' "
                        "AND s.status = 'processed'"
                    )
                ).scalar()
                or 0
            )
            historical_ts_cnt = (
                db.execute(
                    sa.text(
                        "SELECT count(*) FROM content_items "
                        "WHERE kind = 'note' AND raw_data->>'original_path' LIKE 'journal/%' "
                        "AND published_at < date_trunc('day', collected_at)"
                    )
                ).scalar()
                or 0
            )
            rep.record(
                "5b. the-one journal/ 历史笔记 -> 备忘(note, processed, 原始时间戳) 完整",
                note_cnt == args.expect_apple_notes
                and note_proc_cnt == args.expect_apple_notes
                and historical_ts_cnt == args.expect_apple_notes,
                f"expected={args.expect_apple_notes}, total={note_cnt}, processed={note_proc_cnt}, historical_ts={historical_ts_cnt}",
            )

        if args.expect_assets_files > 0:
            af_cnt = (
                db.execute(
                    sa.text(
                        "SELECT count(*) FROM content_items "
                        "WHERE kind = 'file' AND raw_data->>'original_path' LIKE '_assets/%'"
                    )
                ).scalar()
                or 0
            )
            rep.record(
                "5c. the-one _assets/ -> 独立文件(file) 数量与原路径完整",
                af_cnt == args.expect_assets_files,
                f"expected={args.expect_assets_files}, actual={af_cnt}",
            )

        # ── 6. 真实数据量级下共享全文检索耗时基准（DM §8.6: 常用查询 < 1000ms） ──
        total_v2_items = db.query(ContentItem).count()
        total_v2_events = db.query(ItemEvent).count()
        search_items(db, "warmup", limit=20)  # 预热连接与元数据缓存

        sample_queries = ["特朗普", "字节跳动", "人工智能", "美联储", "半导体", "投资", "attention", "AI"]
        latencies_ms: list[float] = []
        per_query: dict[str, dict[str, Any]] = {}
        for kw in sample_queries:
            ts_q = time.monotonic()
            res = search_items(db, kw, limit=20)
            ms = round((time.monotonic() - ts_q) * 1000, 1)
            latencies_ms.append(ms)
            per_query[kw] = {"ms": ms, "hits": res["total"]}

        max_ms = max(latencies_ms)
        p50_ms = round(statistics.median(latencies_ms), 1)
        rep.record(
            "6. 真实规模全文检索耗时达标（阈值 < 1000ms，DM §8.6）",
            max_ms < 1000.0,
            f"corpus_items={total_v2_items}, events={total_v2_events}, p50={p50_ms}ms, max={max_ms}ms, detail={per_query}",
        )

    summary = {
        "all_passed": rep.failed == 0,
        "failed_count": rep.failed,
        "total_checks": len(rep.checks),
        "elapsed_seconds": round(time.monotonic() - t0, 2),
        "checks": rep.checks,
    }
    if args.report_out:
        out_p = Path(args.report_out)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")

    if rep.failed == 0:
        print(f"\n=== ALL {len(rep.checks)} REBUILD VERIFICATION CHECKS PASSED ({summary['elapsed_seconds']}s) ===")
        return 0
    print(f"\n=== REBUILD VERIFICATION FAILED: {rep.failed} / {len(rep.checks)} checks failed ===", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
