"""阶段 2 自动化验收脚本：验证备忘/线索/研判回流闭环、通用 Markdown 导入与派生导出、穿越视图及统一推送接口

用法（在具备后端依赖且可连接 PostgreSQL 的环境中，工作目录为 /app 或 backend/）:
  VERIFY_ADMIN_DB_URL=postgresql://postgres:xxx@postgres-v2:5432/postgres python /scripts/verify/v2/verify_v2_stage2.py
"""

from __future__ import annotations

import base64
import os
import shutil
import subprocess
import sys
import tempfile
import uuid
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse, urlunparse

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parents[2]
BACKEND_DIR = Path("/app") if Path("/app/alembic.ini").exists() else (REPO_ROOT / "backend")
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))


def _make_verify_db_url(admin_url: str, db_name: str) -> str:
    parsed = urlparse(admin_url)
    return urlunparse(parsed._replace(path=f"/{db_name}"))


def main() -> int:
    import psycopg

    admin_url = os.environ.get("VERIFY_ADMIN_DB_URL") or os.environ.get("DATABASE_URL")
    if not admin_url:
        print("缺少 VERIFY_ADMIN_DB_URL 或 DATABASE_URL", file=sys.stderr)
        return 1

    parsed_admin = urlparse(admin_url)
    admin_conn_url = urlunparse(parsed_admin._replace(path="/postgres"))
    test_db_name = f"allinone_verify_s2_{uuid.uuid4().hex[:8]}"
    test_db_url = _make_verify_db_url(admin_url, test_db_name)
    temp_data_dir = Path(tempfile.mkdtemp(prefix="allin-v2-s2-"))

    print(f"[setup] 创建临时验证库 {test_db_name} 与临时目录 {temp_data_dir}")
    with psycopg.connect(admin_conn_url, autocommit=True) as conn:
        conn.execute(f'CREATE DATABASE "{test_db_name}"')

    try:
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

        os.environ["DATABASE_URL"] = test_db_url
        os.environ["DATA_DIR"] = str(temp_data_dir)
        os.environ["BLOBS_DIR"] = str(temp_data_dir / "blobs")
        os.environ["LOG_DIR"] = str(temp_data_dir / "logs")
        os.environ["API_KEY"] = ""

        from fastapi.testclient import TestClient
        from app.core.database import SessionLocal
        from app.core.timezone_utils import get_local_today
        from app.main import app
        from app.models.content import ContentItem, DataPoint, ItemEvent
        from app.models.kinds import ContentKind
        from app.services.item_events import append_event, retract_event

        client = TestClient(app)

        # ── Suite 1: /api/health 别名与备忘 -> 线索 -> 研判回流闭环 ──
        r_health = client.get("/api/health")
        assert r_health.status_code == 200 and "checks" in r_health.json(), r_health.text

        r_memo = client.post(
            "/api/content/memo",
            json={
                "content": "核查海外云厂商 Q3 CapEx 指引是否出现拐点\n关注电力变压器交付周期。",
                "tags": ["AI基建", "CapEx"],
                "is_lead": True,
            },
        )
        assert r_memo.status_code == 200 and r_memo.json()["code"] == 0, r_memo.text
        memo_id = r_memo.json()["data"]["id"]
        assert r_memo.json()["data"]["status"] == "inbox"
        assert r_memo.json()["data"]["is_lead"] is True

        # 验证派生导出文件落盘
        exported_notes = list((temp_data_dir / "export" / "note").rglob(f"{memo_id}.md"))
        assert len(exported_notes) == 1, f"备忘导出文件缺失: {exported_notes}"

        # 验证待处理备忘池与线索查询（备忘归属源称「备忘」、不混入 FEED_SCOPE、不计入未读）
        r_inbox = client.get("/api/content", params={"kind": "note", "state_status": "inbox"})
        assert r_inbox.json()["total"] == 1
        assert r_inbox.json()["data"][0]["body"].startswith("核查海外云厂商")
        assert r_inbox.json()["data"][0]["source_name"] == "备忘"
        assert r_inbox.json()["data"][0]["is_unread"] is False
        assert client.get("/api/content").json()["total"] == 0
        assert client.get("/api/content/stats").json()["data"]["unread"] == 0

        r_leads = client.get("/api/content", params={"kind": "all", "is_lead": "true"})
        assert r_leads.json()["total"] == 1 and r_leads.json()["data"][0]["id"] == memo_id

        # 投递 the-one 研判结论 -> 自动将 note 转为 processed，且暴露 latest_judgment
        r_judge = client.post(
            f"/api/content/{memo_id}/judgment",
            json={
                "text": "北美四大云厂 CapEx 上修 12%，瓶颈仍在电网并网而非芯片",
                "verdict": "track",
                "tracking_line": "AI算力与能源约束",
                "ref": "topics/ai-capex-power.md",
                "origin": "avatar:digest",
            },
        )
        assert r_judge.status_code == 200 and r_judge.json()["code"] == 0, r_judge.text

        r_inbox_after = client.get("/api/content", params={"kind": "note", "state_status": "inbox"})
        assert r_inbox_after.json()["total"] == 0, "研判后 note 应自动退出 inbox"

        r_detail = client.get(f"/api/content/{memo_id}").json()["data"]
        assert r_detail["state"]["status"] == "processed"
        assert r_detail["latest_judgment"]["verdict"] == "track"
        assert r_detail["latest_judgment"]["ref"] == "topics/ai-capex-power.md"

        # 验证共享全文检索能搜到 judged 事件文字（D25）
        r_search = client.get("/api/content/search", params={"q": "电网并网"})
        assert r_search.json()["total"] == 1 and r_search.json()["data"][0]["id"] == memo_id

        # 验证取消线索
        r_unlead = client.delete(f"/api/content/{memo_id}/lead")
        assert r_unlead.json()["data"]["is_lead"] is False
        print("[PASS] Suite 1: 备忘 -> 线索 -> judged 研判回流 -> 全文检索闭环通过")

        # ── Suite 2: 通用 Markdown 导入（含附件幂等与路径改写）与导出重建 ──
        tiny_png = base64.b64encode(
            b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15\xc4\x89"
            b"\x00\x00\x00\nIDATx\x9cc\x00\x01\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
        ).decode("ascii")

        md_doc = """---
title: 信用货币体系下的边际买家迁移
author: Lin
date: 2026-11-29
tags: [宏观, 流动性]
url: https://example.com/macro-liquidity
---

核心观察见下图：

![流动性分层](../_assets/liquidity-layer.png)
"""
        import_payload = {
            "items": [
                {
                    "markdown": md_doc,
                    "kind": "doc",
                    "original_path": "archive/2026/macro-liquidity.md",
                    "assets": [
                        {
                            "filename": "liquidity-layer.png",
                            "original_ref": "../_assets/liquidity-layer.png",
                            "mime": "image/png",
                            "data_base64": tiny_png,
                        }
                    ],
                },
                {
                    "markdown": "---\ntitle: \"资产和资本的区别是什么？\"\ncreated: 2021年1月10日 星期日 23:56:05\nsource: Apple Notes\n---\n\n资产是固化的权力，资本是流动的权利。",
                    "kind": "note",
                    "initial_status": "processed",
                    "original_path": "journal/2021-01/资产和资本的区别是什么？.md",
                },
            ]
        }
        r_imp1 = client.post("/api/library/import", json=import_payload).json()
        assert r_imp1["code"] == 0 and r_imp1["data"]["created"] == 2, r_imp1
        doc_id = r_imp1["data"]["items"][0]["id"]
        apple_note_id = r_imp1["data"]["items"][1]["id"]

        # 验证已裁撤的 journal kind 被明确拒绝（D39）
        r_bad_kind = client.post(
            "/api/library/import",
            json={"markdown": "# test", "kind": "journal"},
        )
        assert r_bad_kind.status_code == 400 or r_bad_kind.json()["code"] == 400

        # 二次重复导入同一路径：必须幂等更新，id 不变，附件不重复膨胀
        r_imp2 = client.post("/api/library/import", json=import_payload).json()
        assert r_imp2["code"] == 0 and r_imp2["data"]["created"] == 0 and r_imp2["data"]["updated"] == 2
        assert r_imp2["data"]["items"][0]["id"] == doc_id

        doc_detail = client.get(f"/api/content/{doc_id}").json()["data"]
        assert len(doc_detail["assets"]) == 1, f"重复导入不应产生多份 asset: {doc_detail['assets']}"
        asset_id = doc_detail["assets"][0]["id"]
        assert f"/api/assets/{asset_id}" in doc_detail["body"], doc_detail["body"]
        assert client.get(f"/api/assets/{asset_id}").status_code == 200

        apple_detail = client.get(f"/api/content/{apple_note_id}").json()["data"]
        assert apple_detail["state"]["status"] == "processed"
        assert apple_detail["published_at"].startswith("2021-01-10")

        # 全量重建派生导出目录
        r_reb = client.post("/api/library/rebuild-exports").json()
        assert r_reb["code"] == 0 and r_reb["data"]["exported"] >= 3, r_reb
        assert len(list((temp_data_dir / "export" / "doc").rglob(f"{doc_id}.md"))) == 1
        assert len(list((temp_data_dir / "export" / "note").rglob(f"{apple_note_id}.md"))) == 1
        print("[PASS] Suite 2: Markdown 幂等导入（含 Apple Notes 历史备忘）、图片落盘改写与导出重建通过")

        # ── Suite 3: 简报投递 + 穿越视图 `/api/timeline`（事件折叠 + 粗粒度过滤 + 时序日聚合） ──
        today_str = get_local_today()
        r_brief = client.post(
            "/api/content/brief",
            json={
                "title": f"每日简报 — {today_str}",
                "content": "## 重点信号\n- 北美电网交付周期跟踪\n\n## 昨日回顾\n- 消化备忘 1 条",
                "subtype": "daily",
            },
        ).json()
        assert r_brief["code"] == 0, r_brief
        with SessionLocal() as db:
            # 写入一条将被撤销的事件 + 一条粗粒度年份观影事件 -> 均不应出现在今日穿越中
            ev_retracted = append_event(db, doc_id, "opened", origin="manual")
            retracted_id = ev_retracted.id
            retract_event(db, retracted_id, origin="manual")

            film = ContentItem(
                id=uuid.uuid4().hex,
                kind=ContentKind.FILM.value,
                title="银翼杀手 2049",
                external_id="tmdb:movie:335984",
                raw_data={"kind": "movie", "year": 2017},
                pipeline_status="ready",
            )
            db.add(film)
            db.flush()
            append_event(
                db,
                film.id,
                "watched",
                origin="manual",
                at=datetime.utcnow(),
                precision="year",
                meta={"rating": 9},
            )

            # 写入两条今日时序点（weight=last, steps=sum）
            now_utc = datetime.utcnow().replace(microsecond=0)
            db.add_all(
                [
                    DataPoint(id=uuid.uuid4().hex, series="health.weight", ts=now_utc, value=68.4),
                    DataPoint(id=uuid.uuid4().hex, series="health.steps", ts=now_utc, value=4200),
                ]
            )
            db.commit()

        r_tl = client.get("/api/timeline", params={"date": today_str}).json()
        assert r_tl["code"] == 0, r_tl
        tl_data = r_tl["data"]
        ev_ids = {e["id"] for e in tl_data["events"]}
        assert retracted_id not in ev_ids, "已 retract 的事件不应出现在穿越时间线"
        assert not any(e["precision"] == "year" for e in tl_data["events"]), "粗粒度年份事件不应混入具体某天"
        assert any(e["type"] == "judged" for e in tl_data["events"]), "今日 judged 事件应出现在穿越上半区"
        assert any(i["kind"] == "brief" and i.get("body") for i in tl_data["items"]), "今日 brief 应带正文出现在穿越上半区"

        dp_by_series = {d["series"]: d for d in tl_data["data_points"]}
        assert dp_by_series["health.weight"]["value"] == 68.4
        assert dp_by_series["health.steps"]["value"] == 4200

        r_act = client.get("/api/timeline/active-dates", params={"month": today_str[:7]}).json()
        assert r_act["code"] == 0 and today_str in r_act["data"]["dates"]
        print("[PASS] Suite 3: 穿越 API 上半区有效事件折叠与下半区时序日聚合通过")

        # ── Suite 4: 统一外部推送接口（覆盖 runner=SYNCER + accepts_push=True 的微信读书/B站） ──
        for stype, payload_key, sample in [
            (
                "sync.wechat_read",
                "books",
                [{"external_id": "wr-1001", "title": "反脆弱", "author": "塔勒布", "reading_progress": 0.45, "annotations": []}],
            ),
            (
                "sync.bilibili",
                "videos",
                [{"bvid": "BV1xx411c7mD", "title": "架构演进实录", "url": "https://www.bilibili.com/video/BV1xx411c7mD"}],
            ),
            (
                "sync.chrome_bookmarks",
                "bookmarks",
                [{"url": "https://karpathy.ai/", "title": "Andrej Karpathy", "folder": "AI"}],
            ),
        ]:
            r_setup = client.post("/api/sync/setup", params={"source_type": stype}).json()
            assert r_setup["code"] == 0, r_setup
            sid = r_setup["data"]["source_id"]

            r_push = client.post("/api/sync/push", json={"source_id": sid, payload_key: sample}).json()
            assert r_push["code"] == 0, r_push

            r_pstat = client.get("/api/sync/push-status", params={"source_id": sid}).json()
            assert r_pstat["code"] == 0 and r_pstat["data"]["last_sync_at"].endswith("Z"), r_pstat
        print("[PASS] Suite 4: 统一推送接口 setup / push / push-status(RFC3339 Z) 全域通过")

        # ── Suite 5: 删除永久条目同步清理派生导出文件 ──
        r_del = client.delete(f"/api/content/{apple_note_id}").json()
        assert r_del["code"] == 0
        assert len(list((temp_data_dir / "export" / "note").rglob(f"{apple_note_id}.md"))) == 0
        print("[PASS] Suite 5: 删除资料库条目同步移除 data/export/ 派生文件通过")

        print("\n=== ALL STAGE 2 VERIFICATION SUITES PASSED ===")
        return 0
    finally:
        shutil.rmtree(temp_data_dir, ignore_errors=True)
        with psycopg.connect(admin_conn_url, autocommit=True) as conn:
            conn.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s AND pid <> pg_backend_pid()",
                (test_db_name,),
            )
            conn.execute(f'DROP DATABASE IF EXISTS "{test_db_name}"')
        print(f"[teardown] 已清理临时库 {test_db_name}")


if __name__ == "__main__":
    raise SystemExit(main())
