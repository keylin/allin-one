"""阶段 1 自动化验收脚本：验证 v2 数据模型、双后端存储、事件投影、晋升、检索与分层清理

用法（在具备后端依赖且可连接 PostgreSQL 的环境中，工作目录为 backend/）:
  VERIFY_ADMIN_DB_URL=postgresql://postgres:xxx@postgres-v2:5432/postgres python ../scripts/verify/v2/verify_v2_stage1.py
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import uuid
from datetime import timedelta
from pathlib import Path
from urllib.parse import urlparse, urlunparse

SCRIPT_DIR = Path(__file__).resolve().parent
DRIFT_SCRIPT = SCRIPT_DIR.parent / "drift" / "schema_drift.py"
REPO_ROOT = SCRIPT_DIR.parents[2]
BACKEND_DIR = Path("/app") if Path("/app/alembic.ini").exists() else (REPO_ROOT / "backend")
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))


def _make_verify_db_url(admin_url: str, db_name: str) -> str:
    parsed = urlparse(admin_url)
    return urlunparse(parsed._replace(path=f"/{db_name}"))


def main() -> int:
    import psycopg
    import sqlalchemy as sa

    admin_url = os.environ.get("VERIFY_ADMIN_DB_URL") or os.environ.get("DATABASE_URL")
    if not admin_url:
        print("缺少 VERIFY_ADMIN_DB_URL 或 DATABASE_URL", file=sys.stderr)
        return 1

    parsed_admin = urlparse(admin_url)
    admin_conn_url = urlunparse(parsed_admin._replace(path="/postgres"))
    test_db_name = f"allinone_verify_{uuid.uuid4().hex[:8]}"
    test_db_url = _make_verify_db_url(admin_url, test_db_name)
    temp_data_dir = Path(tempfile.mkdtemp(prefix="allin-v2-verify-"))

    print(f"[setup] 创建临时验证库 {test_db_name} 与临时存储目录 {temp_data_dir}")
    with psycopg.connect(admin_conn_url, autocommit=True) as conn:
        conn.execute(f'CREATE DATABASE "{test_db_name}"')

    try:
        # 1. 运行 Alembic 迁移
        env = {
            **os.environ,
            "PYTHONPATH": str(BACKEND_DIR),
            "DATABASE_URL": test_db_url,
            "DATA_DIR": str(temp_data_dir),
            "BLOBS_DIR": str(temp_data_dir / "blobs"),
            "LOG_DIR": str(temp_data_dir / "logs"),
            "API_KEY": "",
        }
        subprocess.run(
            [sys.executable, "-m", "alembic", "upgrade", "head"],
            cwd=str(BACKEND_DIR),
            env=env,
            check=True,
        )
        print("[PASS] 1a. Alembic upgrade head 成功")

        # 绑定当前进程环境变量后导入 app
        os.environ["DATABASE_URL"] = test_db_url
        os.environ["DATA_DIR"] = str(temp_data_dir)
        os.environ["BLOBS_DIR"] = str(temp_data_dir / "blobs")
        os.environ["LOG_DIR"] = str(temp_data_dir / "logs")
        os.environ["API_KEY"] = ""

        # 1b. 运行 schema_drift.py check + 验证 pg_trgm 与 STORAGE EXTERNAL
        drift_proc = subprocess.run(
            [sys.executable, str(DRIFT_SCRIPT), "check"],
            cwd=str(BACKEND_DIR),
            env=env,
            capture_output=True,
            text=True,
        )
        if drift_proc.returncode != 0:
            print(drift_proc.stdout, drift_proc.stderr, file=sys.stderr)
            raise AssertionError("schema_drift check 失败")
        print(f"[PASS] 1b. {drift_proc.stdout.strip()}")

        from fastapi.testclient import TestClient

        from app.core.database import SessionLocal, engine
        from app.core.time import utcnow
        from app.main import app
        from app.models.content import (
            Asset,
            Capture,
            ContentItem,
            DataPoint,
            ItemEvent,
            ItemLink,
            ItemState,
            SourceConfig,
        )
        from app.models.kinds import ContentKind
        from app.services.blob_store import create_landed_asset, record_capture, register_referenced_asset, verify_blobs
        from app.services.content_retention import classify_expired_items, execute_retention_cleanup_for_ids
        from app.services.item_events import rebuild_all_states, set_attitude
        from app.services.promotion import execute_promotion

        with engine.connect() as conn:
            has_trgm = conn.execute(
                sa.text("SELECT 1 FROM pg_extension WHERE extname = 'pg_trgm'")
            ).scalar()
            assert has_trgm == 1, "pg_trgm 扩展未启用"
            attstorage = conn.execute(
                sa.text(
                    "SELECT attstorage FROM pg_attribute "
                    "WHERE attrelid = 'assets'::regclass AND attname = 'data'"
                )
            ).scalar()
            attstorage_str = attstorage.decode() if isinstance(attstorage, bytes) else str(attstorage)
            assert attstorage_str == "e", f"assets.data 存储策略应为 EXTERNAL ('e')，实际为 {attstorage_str!r}"
        print("[PASS] 1c. pg_trgm 扩展已启用且 assets.data 为 STORAGE EXTERNAL")

        client = TestClient(app)

        with SessionLocal() as db:
            # 2. Capture 落盘与同哈希复用验证
            rss_src = SourceConfig(
                id=uuid.uuid4().hex,
                name="测试 RSS",
                source_type="rss.standard",
                url="https://example.com/feed.xml",
                is_active=True,
                schedule_enabled=False,
            )
            emby_src = SourceConfig(
                id=uuid.uuid4().hex,
                name="Emby 媒体库",
                source_type="sync.emby",
                is_active=True,
                schedule_enabled=False,
            )
            book_src = SourceConfig(
                id=uuid.uuid4().hex,
                name="Apple Books",
                source_type="sync.apple_books",
                is_active=True,
                schedule_enabled=False,
            )
            fin_src = SourceConfig(
                id=uuid.uuid4().hex,
                name="中国 CPI",
                source_type="api.akshare",
                is_active=True,
                schedule_enabled=False,
            )
            db.add_all([rss_src, emby_src, book_src, fin_src])
            db.commit()

            payload = b'{"Items":[{"Name":"Blade Runner 2049"}]}'
            cap1, created1 = record_capture(db, emby_src.id, payload)
            db.commit()
            cap2, created2 = record_capture(db, emby_src.id, payload)
            db.commit()
            assert created1 is True and created2 is False and cap1.id == cap2.id
            blob_files = list((temp_data_dir / "blobs").rglob("*"))
            blob_regular = [p for p in blob_files if p.is_file()]
            assert len(blob_regular) == 1, f"相同 sha256 应只落盘 1 份文件，实际 {len(blob_regular)}"
            print("[PASS] 2. Capture 落盘与 sha256 内容寻址去重通过")

            # 3. 双后端 Asset (<5MB bytea vs >=5MB blobs) + ETag + HTTP Range
            file_item = ContentItem(
                id=uuid.uuid4().hex,
                kind=ContentKind.FILE.value,
                source_id=rss_src.id,
                title="存储测试条目",
                external_id="file-test-1",
                pipeline_status="ready",
            )
            db.add(file_item)
            db.flush()

            small_bytes = b"\x89PNG\r\n\x1a\n" + (b"S" * 65536)
            large_bytes = b"L" * (5 * 1024 * 1024 + 4096)

            small_asset = create_landed_asset(
                db, file_item.id, role="poster", raw_bytes=small_bytes, mime="image/png", filename="small.png"
            )
            large_asset = create_landed_asset(
                db, file_item.id, role="file", raw_bytes=large_bytes, mime="video/mp4", filename="large.mp4"
            )
            db.commit()

            db.refresh(small_asset)
            db.refresh(large_asset)
            assert small_asset.state == "landed" and small_asset.data == small_bytes and small_asset.path is None
            assert large_asset.state == "landed" and large_asset.data is None and large_asset.path == large_asset.sha256

            for label, aid, raw in [("small<5MB", small_asset.id, small_bytes), ("large>=5MB", large_asset.id, large_bytes)]:
                r200 = client.get(f"/api/assets/{aid}")
                assert r200.status_code == 200 and r200.content == raw, f"{label} 200 响应不匹配"
                etag = r200.headers.get("etag")
                assert etag, f"{label} 缺少 ETag"
                r304 = client.get(f"/api/assets/{aid}", headers={"If-None-Match": etag})
                assert r304.status_code == 304, f"{label} ETag 304 失败: {r304.status_code}"
                r206 = client.get(f"/api/assets/{aid}", headers={"Range": "bytes=10-109"})
                assert r206.status_code == 206 and r206.content == raw[10:110], f"{label} Range 206 失败"

            v_res = verify_blobs(db, check_hash=True)
            assert v_res["ok"] is True, f"verify_blobs 异常: {v_res}"

            # 回归校验：携带 landed Assets + ItemState 时 GET /api/content/{id} 与 GET /api/content?kind=all 正常返回 200
            file_item_id = file_item.id
            set_attitude(db, file_item, "favorite", True, origin="manual")
            db.commit()
            r_detail_assets = client.get(f"/api/content/{file_item_id}")
            assert r_detail_assets.status_code == 200 and r_detail_assets.json()["code"] == 0, (
                f"GET /api/content/{{id}} 含资源时响应失败: {r_detail_assets.status_code} {r_detail_assets.text}"
            )
            assert len(r_detail_assets.json()["data"]["assets"]) == 2
            assert r_detail_assets.json()["data"]["is_favorited"] is True
            r_list_assets = client.get("/api/content", params={"kind": "all"})
            assert r_list_assets.status_code == 200 and r_list_assets.json()["code"] == 0, (
                f"GET /api/content?kind=all 含资源时响应失败: {r_list_assets.status_code} {r_list_assets.text}"
            )
            print("[PASS] 3. 双后端存储 (<5MB bytea / >=5MB blobs) + ETag 304 + Range 206 + verify_blobs 通过")

            # 4. 事件引擎：来源优先级 (manual > sync:*) + amend + retract + 幂等重建
            film_item = ContentItem(
                id=uuid.uuid4().hex,
                kind=ContentKind.FILM.value,
                source_id=emby_src.id,
                title="银翼杀手 2049",
                external_id="tmdb:movie:335984",
                raw_data={"kind": "movie", "year": 2017, "tmdb_id": 335984, "emby": {"in_library": True}},
                pipeline_status="ready",
            )
            book_item = ContentItem(
                id=uuid.uuid4().hex,
                kind=ContentKind.BOOK.value,
                source_id=book_src.id,
                title="数据主权导论",
                author="Lin",
                external_id="book-1",
                raw_data={"source": "apple_books", "format": "epub"},
                pipeline_status="ready",
            )
            db.add_all([film_item, book_item])
            db.commit()

            # sync:emby 设 watched -> manual 改 want -> sync:emby 再设 watched 不得覆盖 manual
            set_attitude(db, film_item, "status", "watched", origin="sync:emby")
            db.commit()
            assert db.get(ItemState, film_item.id).status == "watched"

            set_attitude(db, film_item, "status", "want", origin="manual")
            db.commit()
            assert db.get(ItemState, film_item.id).status == "want"

            set_attitude(db, film_item, "status", "watched", origin="sync:emby")
            db.commit()
            assert db.get(ItemState, film_item.id).status == "want", "低优先级 sync:emby 不得覆盖 manual 表态"

            # 通过 REST 添加观看记录 + amend + retract
            r_mark = client.post(
                f"/api/content/{film_item.id}/mark",
                json={"status": "watched", "my_rating": 8, "watched_at": "2026-10-01", "comment": "初看震撼"},
            )
            assert r_mark.status_code == 200 and r_mark.json()["code"] == 0
            logs = r_mark.json()["data"]["record"]["logs"]
            assert len(logs) == 1 and logs[0]["my_rating"] == 8
            log_id = logs[0]["id"]
            db.expire_all()
            assert db.get(ItemState, film_item.id).rating == 8

            r_amend = client.patch(
                f"/api/content/{film_item.id}/events/{log_id}",
                json={"my_rating": 10, "comment": "二刷满分"},
            )
            assert r_amend.status_code == 200 and r_amend.json()["data"]["record"]["my_rating"] == 10
            db.expire_all()
            assert db.get(ItemState, film_item.id).rating == 10
            # 原事件行未原地修改
            orig_ev = db.get(ItemEvent, log_id)
            assert orig_ev.note == "初看震撼" and (orig_ev.meta or {}).get("rating") == 8

            # 图书划线创建 + 分章节查询 + amend + retract
            r_hl = client.post(
                f"/api/content/{book_item.id}/mark",
                json={
                    "event": {
                        "type": "highlight",
                        "text": "我始终保留原始数据，随时可以选择其他服务来处理我的数据。",
                        "note": "自由原则",
                        "location": "第一章",
                        "meta": {"color": "yellow"},
                    }
                },
            )
            assert r_hl.status_code == 200 and r_hl.json()["code"] == 0
            hl_id = r_hl.json()["data"]["event"]["id"]

            r_ev_list = client.get(
                "/api/content/events",
                params={"content_id": book_item.id, "group_by_location": True},
            )
            assert r_ev_list.json()["data"]["total"] == 1
            assert r_ev_list.json()["data"]["chapters"][0]["chapter"] == "第一章"

            # 校验 rebuild_all_states 幂等性
            db.expire_all()
            before_states = {
                s.content_id: (s.status, s.rating, s.favorited_at, s.note, tuple(s.tags or []))
                for s in db.query(ItemState).all()
            }
            rebuild_all_states(db)
            db.commit()
            after_states = {
                s.content_id: (s.status, s.rating, s.favorited_at, s.note, tuple(s.tags or []))
                for s in db.query(ItemState).all()
            }
            assert before_states == after_states, f"状态投影重建前后不一致: {before_states} vs {after_states}"

            # retract 划线后有效列表归零，但物理行保留
            r_del_hl = client.delete(f"/api/content/{book_item.id}/events/{hl_id}")
            assert r_del_hl.status_code == 200
            r_ev_after = client.get("/api/content/events", params={"content_id": book_item.id})
            assert r_ev_after.json()["total"] == 0
            assert db.get(ItemEvent, hl_id) is not None
            print("[PASS] 4. 事件引擎（优先级投影 / amend / retract / 幂等重建）全部通过")

            # 5. 手动收藏 post -> doc 晋升 + 统一检索去重隐藏原 post
            post_item = ContentItem(
                id=uuid.uuid4().hex,
                kind=ContentKind.POST.value,
                source_id=rss_src.id,
                title="独一无二晋升测试文章",
                external_id="post-promo-1",
                body="<p>这是一篇将被永久收藏晋升为文稿的测试内容。</p>",
                pipeline_status="ready",
            )
            db.add(post_item)
            db.commit()

            r_fav = client.post(f"/api/content/{post_item.id}/favorite")
            assert r_fav.status_code == 200 and r_fav.json()["data"]["is_favorited"] is True
            promoted_doc_id = r_fav.json()["data"]["promoted_doc_id"]
            assert promoted_doc_id, "收藏 post 应立即创建 doc 晋升副本"
            db.expire_all()
            execute_promotion(db, promoted_doc_id)
            promoted_doc = db.get(ContentItem, promoted_doc_id)
            assert promoted_doc is not None and promoted_doc.kind == ContentKind.DOC.value
            link = (
                db.query(ItemLink)
                .filter_by(from_id=promoted_doc_id, to_id=post_item.id, rel="derived_from")
                .first()
            )
            assert link is not None

            r_search = client.get("/api/content/search", params={"q": "独一无二晋升测试"})
            hit_ids = [it["id"] for it in r_search.json()["data"]]
            assert promoted_doc_id in hit_ids and post_item.id not in hit_ids, (
                f"默认检索应返回晋升后的 doc 并隐藏原 post，实际命中: {hit_ids}"
            )
            r_search_post = client.get("/api/content/search", params={"q": "独一无二晋升测试", "kind": "post"})
            assert post_item.id in [it["id"] for it in r_search_post.json()["data"]]
            print("[PASS] 5. 手动收藏 post -> doc 晋升与统一检索去重规则通过")

            # 6. DataPoint 时序读写验证
            now = utcnow()
            db.add(
                DataPoint(
                    series="finance.macro_china_cpi",
                    ts=now,
                    value=1.523,
                    source_id=fin_src.id,
                )
            )
            db.commit()
            r_series = client.get("/api/finance/timeseries/finance.macro_china_cpi")
            assert r_series.status_code == 200 and len(r_series.json()["data"]["series"]) == 1
            assert abs(r_series.json()["data"]["series"][0]["value"] - 1.523) < 1e-6
            print("[PASS] 6. DataPoint 通用时序表读写通过")

            # 7. 流条目分层保留清理：无事件物理删除 vs 已读有事件压缩壳 vs 收藏/被引用豁免
            old_time = now - timedelta(days=60)
            p_unseen = ContentItem(
                id=uuid.uuid4().hex,
                kind=ContentKind.POST.value,
                source_id=rss_src.id,
                title="过期未读无事件条目",
                external_id="exp-unseen",
                body="将被删除",
                raw_data={"raw": 1},
                collected_at=old_time,
                pipeline_status="ready",
            )
            p_read = ContentItem(
                id=uuid.uuid4().hex,
                kind=ContentKind.POST.value,
                source_id=rss_src.id,
                title="过期已读有事件条目",
                external_id="exp-read",
                body="<p>正文将被释放，标题与已读时间线永久保留</p>",
                raw_data={"raw": 2},
                collected_at=old_time,
                pipeline_status="ready",
            )
            p_promoted_src = post_item
            p_promoted_src.collected_at = old_time
            db.add_all([p_unseen, p_read])
            db.flush()

            read_asset = create_landed_asset(
                db,
                p_read.id,
                role="inline",
                raw_bytes=b"img-bytes-to-reclaim",
                mime="image/jpeg",
                source_url="https://example.com/pic.jpg",
            )
            unseen_id = p_unseen.id
            read_id = p_read.id
            read_asset_id = read_asset.id
            promo_src_id = p_promoted_src.id
            set_attitude(db, p_read, "status", "read", origin="manual")
            db.commit()

            cutoff = now - timedelta(days=30)
            to_del, to_comp = classify_expired_items(db, cutoff, source_id=rss_src.id)
            assert unseen_id in to_del, "无事件过期 post 应进入物理删除列表"
            assert read_id in to_comp, "有事件过期 post 应进入压缩列表"
            assert promo_src_id not in to_del and promo_src_id not in to_comp, (
                "已收藏且被 derived_from 引用的 post 必须豁免清理"
            )

            res_clean = execute_retention_cleanup_for_ids(db, to_del, to_comp)
            assert res_clean["deleted"] == 1 and res_clean["compressed"] == 1
            db.expire_all()
            assert db.get(ContentItem, unseen_id) is None
            comp_item = db.get(ContentItem, read_id)
            assert comp_item is not None and comp_item.title == "过期已读有事件条目"
            assert comp_item.body is None and comp_item.raw_data is None
            comp_asset = db.get(Asset, read_asset_id)
            assert comp_asset.state == "referenced" and comp_asset.data is None
            assert db.get(ItemState, read_id).status == "read"
            print("[PASS] 7. 流条目分层保留清理（删除 vs 压缩壳 vs 豁免保护）通过")

        print("\n=== ALL 7 STAGE 1 VERIFICATION SUITES PASSED ===")
        return 0
    finally:
        shutil.rmtree(temp_data_dir, ignore_errors=True)
        try:
            with psycopg.connect(admin_conn_url, autocommit=True) as conn:
                conn.execute(
                    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s",
                    (test_db_name,),
                )
                conn.execute(f'DROP DATABASE IF EXISTS "{test_db_name}"')
            print(f"[cleanup] 已销毁临时验证库 {test_db_name}")
        except Exception as e:
            print(f"[cleanup] 销毁临时库警告: {e}", file=sys.stderr)


if __name__ == "__main__":
    sys.exit(main())
