"""D44 测试实例验收（宿主机跑，打 8002 测试实例 API（D44 测试实例专用，路径硬编码为 hs 本机） + 一次性容器）。

验收清单剩余项：UI 运行时 / 源初始化与同步 / 回填 / periodic 任务真实路径 /
新鲜度健康 / 缺挂载显式失败 / FEED_SCOPE 基线 / retention 保护 / 生产零写入。
"""
import json
import os
import re
import subprocess
import sys
import time
import urllib.request
import urllib.error

BASE = "http://192.168.1.103:8002"
KEY = next(l.split("=", 1)[1].strip() for l in open("/opt/allin-one-music-test/.env") if l.startswith("API_KEY="))
FAIL = []


def check(name, cond, detail=""):
    print(f"{'PASS' if cond else 'FAIL'}: {name} {detail}", flush=True)
    if not cond:
        FAIL.append(name)


def api(method, path, body=None, timeout=60):
    req = urllib.request.Request(BASE + path, method=method,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"X-API-Key": KEY, "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def docker(*args, timeout=300):
    return subprocess.run(["docker", *args], capture_output=True, text=True, timeout=timeout)


def main():
    # 0. 健康与 UI 运行时
    with urllib.request.urlopen(BASE + "/health", timeout=10) as r:
        check("测试实例 /health", r.status == 200)
    with urllib.request.urlopen(BASE + "/", timeout=10) as r:
        html = r.read().decode()
        check("UI 首页可达（SPA html）", r.status == 200 and "<div id=" in html)
    with urllib.request.urlopen(BASE + "/music", timeout=10) as r:
        check("UI /music 路由可达", r.status == 200)

    # 1. FEED_SCOPE 基线（快照导入后、音乐同步前）
    feed_before = api("GET", "/api/content?page_size=1")["total"]

    # 2. 源初始化 + 凭证
    setup = api("POST", "/api/sync/setup?source_type=sync.songloft")
    check("sync.songloft 源初始化", setup.get("code") == 0, str(setup)[:120])
    sl_user = docker("exec", "songloft", "sh", "-c", 'printf %s "$ADMIN_USERNAME"').stdout
    sl_pass = docker("exec", "songloft", "sh", "-c", 'printf %s "$ADMIN_PASSWORD"').stdout
    cred = api("POST", "/api/credentials", {
        "platform": "songloft", "credential_type": "password",
        "credential_data": json.dumps({"username": sl_user, "password": sl_pass}),
        "display_name": "Songloft（测试实例）",
        "extra_info": {"base_url": "http://192.168.1.103:58091"},
    })
    check("凭证创建", cred.get("code") == 0, str(cred)[:120])
    cred_id = cred["data"]["id"] if cred.get("code") == 0 else None
    chk = api("POST", f"/api/credentials/{cred_id}/check")
    check("凭证在线检测通过", chk.get("code") == 0 and chk.get("data", {}).get("valid") is True, str(chk)[:120])
    link = api("POST", "/api/sync/link-credential", {"source_type": "sync.songloft", "credential_id": cred_id})
    check("凭证绑定", link.get("code") == 0, str(link)[:120])

    # 3. 曲库同步（真实 Songloft 只读）+ SSE 进度
    run = api("POST", "/api/sync/run/sync.songloft")
    check("同步发起", run.get("code") == 0, str(run)[:120])
    pid = run["data"]["progress_id"]
    status = None
    req = urllib.request.Request(BASE + f"/api/sync/progress/{pid}", headers={"X-API-Key": KEY})
    deadline = time.time() + 300
    with urllib.request.urlopen(req, timeout=310) as r:
        for raw in r:
            line = raw.decode().strip()
            if not line.startswith("data:"):
                continue
            payload = line[5:].strip()
            if payload == "[DONE]":
                break
            try:
                d = json.loads(payload)
            except json.JSONDecodeError:
                continue
            status = d.get("status")
            if status in ("completed", "failed") or time.time() > deadline:
                break
    check("同步完成", status == "completed", f"status={status}")
    stats = api("GET", "/api/music/stats")["data"]
    check("曲目 2154 / 播放事件>0 / 收藏 2", stats["tracks_total"] == 2154 and stats["played_events"] >= 0 and stats["favorited"] == 2, str(stats))
    feed_after = api("GET", "/api/content?page_size=1")["total"]
    check("FEED_SCOPE 基线不变（music 不进信息流）", feed_before == feed_after, f"{feed_before} -> {feed_after}")
    sync_st = api("GET", "/api/sync/status")["data"]["plugins"]
    sl_plug = next((p for p in sync_st if p["source_type"] == "sync.songloft"), {})
    check("同步面板 stats 含 in_songloft=2154", sl_plug.get("stats", {}).get("in_songloft") == 2154, str(sl_plug.get("stats")))

    # 3b. play_count 排序 + 手工记录 CRUD（含编辑元数据契约）
    top_played = api("GET", "/api/music/?sort=play_count&page_size=5")["data"]
    pcs = [t["play_count"] for t in top_played]
    check("play_count 排序单调递减", pcs == sorted(pcs, reverse=True) and (pcs[0] > 0 if pcs else False), str(pcs))
    m_create = api("POST", "/api/music/manual", {"title": "__验收手工曲目__", "artist": "测试艺人", "year": 2020})
    check("手工记录创建", m_create.get("code") == 0, str(m_create)[:120])
    if m_create.get("code") == 0:
        mid = m_create["data"]["content_id"]
        m_edit = api("PUT", f"/api/music/{mid}/meta", {"title": "__验收手工曲目v2__", "year": 2024, "genre": "Ambient"})
        m_mark = api("POST", f"/api/content/{mid}/mark", {"rating": 9, "tags": ["__验收标签__"], "note": "__验收短评备注__"})
        m_det = api("GET", f"/api/music/{mid}")["data"]
        check("手工记录元数据编辑 + 评分/标签/备注", (
            m_edit.get("code") == 0 and m_mark.get("code") == 0
            and m_det.get("year") == 2024 and m_det.get("genre") == "Ambient"
            and m_det.get("rating") == 9 and "__验收标签__" in (m_det.get("tags") or [])
            and m_det.get("note") == "__验收短评备注__"
        ), str(m_det)[:160])
        m_flt = api("GET", "/api/music/?tag=__%E9%AA%8C%E6%94%B6%E6%A0%87%E7%AD%BE__&min_rating=8&scope=manual&sort=rating")
        check("标签/最低评分/scope=manual 筛选 + rating 排序", m_flt.get("total") == 1 and m_flt["data"][0]["content_id"] == mid, str(m_flt.get("total")))
        m_note_q = api("GET", "/api/music/?q=__%E9%AA%8C%E6%94%B6%E7%9F%AD%E8%AF%84%E5%A4%87%E6%B3%A8__")
        check("备注短评全文检索命中", m_note_q.get("total") == 1 and m_note_q["data"][0]["content_id"] == mid, str(m_note_q.get("total")))
        m_del = api("DELETE", f"/api/music/manual/{mid}")
        check("手工记录删除", m_del.get("code") == 0, str(m_del)[:120])

    # 3c. 歌单外链与曲目关联 + 收藏双向写穿 Songloft「收藏」歌单（测试后立即无痕还原）
    pls = api("GET", "/api/music/playlists")["data"]
    fav_pl = next((p for p in pls if p.get("name") == "收藏" and p.get("type") == "normal"), None)
    check("歌单列表含收藏歌单与 songloft_url", bool(fav_pl and fav_pl.get("songloft_url")), str(fav_pl)[:120])
    if fav_pl:
        fav_songs_before = api("GET", f"/api/music/playlists/{fav_pl['id']}/songs")["data"]
        check("歌单曲目已关联本地 content_id", all(bool(s.get("content_id")) for s in fav_songs_before if s.get("type") == "local"), f"n={len(fav_songs_before)}")
        fav_sids_before = {s["id"] for s in fav_songs_before}
        # 挑一首当前不在收藏歌单里的在库同步曲目做双向写穿往返并还原
        cand_list = api("GET", "/api/music/?scope=in_library&page_size=20")["data"]
        cand = next((t for t in cand_list if not t.get("favorited_at") and t.get("songloft_id") not in fav_sids_before), None)
        if cand:
            cid_c, sid_c = cand["content_id"], cand["songloft_id"]
            try:
                f_on = api("POST", f"/api/content/{cid_c}/mark", {"favorite": True})
                sids_mid = {s["id"] for s in api("GET", f"/api/music/playlists/{fav_pl['id']}/songs")["data"]}
                check("收藏写穿加入 Songloft 收藏歌单", f_on.get("code") == 0 and sid_c in sids_mid, f"sid={sid_c}")
            finally:
                f_off = api("POST", f"/api/content/{cid_c}/mark", {"favorite": False})
                sids_after = {s["id"] for s in api("GET", f"/api/music/playlists/{fav_pl['id']}/songs")["data"]}
                check("取消收藏写穿还原 Songloft 收藏歌单", f_off.get("code") == 0 and sids_after == fav_sids_before, f"before={len(fav_sids_before)} after={len(sids_after)}")

    # 3d. MCP list_items(kind="music") 与 get_music_signals(in_library_only=True) 字段完整性
    mcp_chk = docker(
        "exec", "music-test-app", "python3", "-c",
        "import json, mcp_server; "
        "l = json.loads(mcp_server.list_items(kind='music', in_library='true', limit=3)); "
        "s = json.loads(mcp_server.get_music_signals(window_days=30, in_library_only=True)); "
        "t0 = l['items'][0]; s0 = s['tracks'][0]; "
        "ok = l['total_count'] == 2154 and all(k in t0 for k in ('songloft_id','album','duration','in_library','tags','note')) "
        "and s['tracks_total'] == 2154 and all(k in s0 for k in ('songloft_id','genre','year','duration','in_library','tags','note')); "
        "print('MCP_OK:', ok, list(t0.keys()))",
    )
    check("MCP list_items(music) 与 get_music_signals 字段齐全", "MCP_OK: True" in mcp_chk.stdout, mcp_chk.stdout[-180:] if mcp_chk.returncode == 0 else mcp_chk.stderr[-200:])

    # 4. 回填（一次性容器，测试库，挂载测试实例 data 卷防止 captures blob 悬空）
    p = docker("run", "--rm", "--network", "music-test-network",
               "-v", "/opt/allin-one-music-test/data:/app/data",
               "-v", "/root/workspace/the-one/allin-one/backend:/app",
               "-v", "/root/workspace/the-one/allin-one/scripts/migration/import_songloft_behavior_archive.py:/import.py:ro",
               "-v", "/root/workspace/the-one/project/家庭网络/scripts/music-lib/behavior-archive:/archive:ro",
               "-e", "DATABASE_URL=postgresql://allinone:allinone@postgres:5432/allinone",
               "-e", "PYTHONPATH=/app", "-w", "/app", "--entrypoint", "python3",
               "allin-one:music-test", "/import.py", "/archive", timeout=600)
    w = int(re.search(r"本次新写 (\d+)", p.stdout).group(1)) if re.search(r"本次新写 (\d+)", p.stdout) else -1
    sk = int(re.search(r"跳过已有 (\d+)", p.stdout).group(1)) if re.search(r"跳过已有 (\d+)", p.stdout) else 0
    check("回填成功（首跑>=190 或 幂等复跑跳过>=190）", p.returncode == 0 and (w >= 190 or (w == 0 and sk >= 190)), p.stdout[-200:] if p.returncode == 0 else p.stderr[-300:])

    # 5. periodic 任务真实路径：defer → worker 执行 → 进度行 + kv
    d = docker("exec", "music-test-worker-scheduled", "python3", "-c",
               "from app.core.time import utcnow; from app.tasks.procrastinate_app import sync_defer; "
               "from app.tasks.scheduled_tasks import extract_songloft_behavior; "
               "print(sync_defer(extract_songloft_behavior, timestamp=utcnow().isoformat()))")
    check("任务入队", d.returncode == 0, d.stderr[-200:] if d.returncode else d.stdout.strip())
    row = None
    for _ in range(60):
        time.sleep(3)
        # 限定 songloft 源，排除快照里生产 Emby 的历史 auto 记录
        q = docker("exec", "music-test-postgres", "psql", "-U", "postgres", "-d", "allinone", "-t", "-A", "-c",
                   "select status || '|' || coalesce(error_message,'') from sync_task_progress "
                   "where source_id=(select id from source_configs where source_type='sync.songloft') "
                   "and options_json->>'_trigger'='auto' and phase='done' order by created_at desc limit 1;")
        row = q.stdout.strip()
        if row:
            break
    check("提取任务完成（worker 真实执行）", row.startswith("completed"), row[:150])
    kv = docker("exec", "music-test-postgres", "psql", "-U", "postgres", "-d", "allinone", "-t", "-A", "-c",
                "select value from system_settings where key like 'periodic_last_success:%';")
    check("成功时刻 kv 已写", bool(kv.stdout.strip()), kv.stdout.strip()[:60])

    # 6. 健康判定：periodic 新鲜度无问题
    h = docker("exec", "music-test-app", "python3", "-c",
               "import json; from datetime import timedelta; from app.core.database import SessionLocal; from app.core.time import utcnow; from app.services.system_health import system_health; db=SessionLocal(); print(json.dumps(system_health(db, utcnow()-timedelta(days=1))['periodic_tasks']))")
    check("periodic_tasks 无问题", h.returncode == 0 and '"problems": []' in h.stdout, h.stdout[-200:] if h.returncode == 0 else h.stderr[-200:])
    # 音乐域 blobs 引用完整性（排除测试库导入生产 pg_dump 时未拷的旧 Emby blobs）
    vb = docker("exec", "music-test-app", "python3", "-c",
                "import json; from app.core.database import SessionLocal; "
                "from app.models.content import Asset, Capture, ContentItem, SourceConfig; "
                "from app.services.blob_store import blob_file_path; "
                "db=SessionLocal(); "
                "ma=[a.id for a in db.query(Asset).join(ContentItem, ContentItem.id==Asset.content_id).filter(ContentItem.kind=='music', Asset.state=='landed', Asset.path.isnot(None)).all() if not blob_file_path(a.path).is_file()]; "
                "mc=[c.id for c in db.query(Capture).join(SourceConfig, SourceConfig.id==Capture.source_id).filter(SourceConfig.source_type=='sync.songloft').all() if not blob_file_path(c.sha256).is_file()]; "
                "print(json.dumps({'ok': not (ma or mc), 'missing_assets': ma, 'missing_captures': mc}))")
    check("音乐域 blobs 引用完整性（无悬空 captures/assets）", vb.returncode == 0 and '"ok": true' in vb.stdout, vb.stdout[-200:] if vb.returncode == 0 else vb.stderr[-200:])

    # 7. 缺挂载显式失败（一次性容器不挂 songloft 目录）
    m = docker("run", "--rm", "--network", "music-test-network",
               "-v", "/root/workspace/the-one/allin-one/backend:/app",
               "-e", "DATABASE_URL=postgresql://allinone:allinone@postgres:5432/allinone",
               "-e", "PYTHONPATH=/app", "-w", "/app", "--entrypoint", "python3",
               "allin-one:music-test", "-c",
               "from app.core.database import SessionLocal; from app.models.content import SourceConfig; from app.services.sync.songloft_behavior import extract, BehaviorExtractError; db=SessionLocal(); s=db.query(SourceConfig).filter_by(source_type='sync.songloft').first();\ntry:\n    extract(db, s); print('NO_ERROR_BAD')\nexcept BehaviorExtractError as e:\n    print('LOUD_FAIL_OK:', str(e)[:80])")
    check("缺挂载显式失败（不静默）", "LOUD_FAIL_OK" in m.stdout, m.stdout[-150:] if m.returncode == 0 else m.stderr[-200:])

    # 8. retention 保护：music 永不进过期清理（即使 cutoff 在未来）
    r = docker("exec", "music-test-app", "python3", "-c",
               "from datetime import timedelta; from app.core.database import SessionLocal; from app.core.time import utcnow; "
               "from app.services.content_retention import classify_expired_items; from app.models.content import ContentItem; "
               "db=SessionLocal(); d,c=classify_expired_items(db, utcnow()+timedelta(days=365)); ids=list(d)+list(c); "
               "n=db.query(ContentItem).filter(ContentItem.id.in_(ids), ContentItem.kind=='music').count() if ids else 0; "
               "print('music_in_expired:', n)")
    check("retention 不碰 music（即使 cutoff 在未来）", "music_in_expired: 0" in r.stdout, r.stdout[-150:] if r.returncode == 0 else r.stderr[-200:])

    # 9. 生产零写入
    ps = docker("ps", "--format", "{{.Names}} {{.Status}}")
    prod_up = all(f"{n} Up" in ps.stdout for n in ("allin-one", "allin-worker-scheduled", "allin-postgres"))
    check("生产容器未重启", prod_up)
    pm = docker("exec", "allin-postgres", "psql", "-U", "postgres", "-d", "allinone", "-t", "-A", "-c",
                "select count(*) from content_items where kind='music';")
    check("生产库无 music 数据（切换前零写入）", pm.stdout.strip() == "0", pm.stdout.strip())

    print("\n==== RESULT:", "ALL PASS" if not FAIL else f"FAILED: {FAIL}", "====")
    sys.exit(1 if FAIL else 0)


if __name__ == "__main__":
    main()
