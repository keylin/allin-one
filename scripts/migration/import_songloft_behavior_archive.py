"""一次性回填：the-one 宿主原型归档 → allin-one（D45/D46）。

宿主原型 behavior-extract.py 在 2026-12-19/20 提取了 docker logs 28 天窗口（11-21 起）
与 stats 插件全量快照（11-06 起）。worker 集成版只读文件日志（8 天保留），更早的历史
只存在于这份归档——本脚本把它导入为 captures 原件 + played 事件，并设置服务 checkpoint
使集成版从归档末端续接，不重复提取。

用法（一次性容器，必须挂载部署目录 data 卷以持久化 captures 原件，另挂仓库 backend 与归档目录；
先确保 sync.songloft 源已初始化且曲库已同步）：
  docker run --rm --network <allin网络> \
    -v <deploy_dir>/data:/app/data \
    -v <repo>/backend:/app \
    -v <repo>/scripts/migration/import_songloft_behavior_archive.py:/import.py:ro \
    -v <the-one>/project/家庭网络/scripts/music-lib/behavior-archive:/archive:ro \
    -e DATABASE_URL=... -e PYTHONPATH=/app -w /app --entrypoint python3 allin-one:home-server \
    /import.py /archive

顺序：回填先于集成版首跑（checkpoint 推进到归档末端，集成版从那里续接）。
幂等性：played 事件按会话键 external_id 幂等（append_event）；captures 按 sha256 对源去重。
重跑安全。电台/无条目会话跳过（原子事件仍归档）。
"""
from __future__ import annotations

import json
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

from app.core.database import SessionLocal
from app.core.time import utcnow
from app.models.content import Asset, Capture, ContentItem, ItemEvent, SourceConfig
from app.models.system_setting import SystemSetting
from app.services.blob_store import blob_file_path, put_blob_bytes, record_capture
from app.services.item_events import append_event
from app.services.sync.songloft_behavior import CHECKPOINT_KEY, ORIGIN, _h, _parse_dt, _work_dir


def main():
    if len(sys.argv) < 2:
        print("usage: import_songloft_behavior_archive.py <archive-dir>")
        sys.exit(2)
    archive = Path(sys.argv[1])
    events_file = archive / "events.jsonl"
    sessions_file = archive / "sessions.jsonl"
    snaps_dir = archive / "stats-snapshots"
    if not events_file.exists():
        print(f"归档不存在: {events_file}")
        sys.exit(1)
    run_start = utcnow()

    with SessionLocal() as db:
        source = db.query(SourceConfig).filter(SourceConfig.source_type == "sync.songloft").first()
        if not source:
            print("sync.songloft 源未初始化，先建源并同步曲库")
            sys.exit(1)
        items = {
            it.external_id: it.id
            for it in db.query(ContentItem).filter(
                ContentItem.kind == "music", ContentItem.source_id == source.id
            ).all()
        }
        if not items:
            print("曲库为空，先运行 Songloft 同步")
            sys.exit(1)

        # 挂载守卫：曲库同步已在真实 data/blobs 落地封面 Asset（或最新同步 Capture）；
        # 若当前容器看不到对应文件，说明漏挂了 -v <deploy_dir>/data:/app/data，继续写会让回填原件随临时容器销毁而悬空。
        probe_sha = (
            db.query(Asset.path)
            .filter(Asset.path.isnot(None), Asset.state == "landed")
            .limit(1)
            .scalar()
            or db.query(Capture.sha256)
            .filter(Capture.source_id == source.id)
            .order_by(Capture.captured_at.desc())
            .limit(1)
            .scalar()
        )
        if probe_sha and not blob_file_path(probe_sha).is_file():
            print(
                f"DATA_DIR 未挂载：库内已有 blob ({probe_sha[:12]}...) 在当前容器不可见，"
                "请挂载 -v <deploy_dir>/data:/app/data 后重试"
            )
            sys.exit(1)

        existing_shas = {
            r[0] for r in db.query(Capture.sha256).filter(Capture.source_id == source.id).all()
        }

        def capture_once(payload: bytes, mime: str) -> bool:
            import hashlib
            sha = hashlib.sha256(payload).hexdigest()
            if sha in existing_shas:
                # 自愈：若历史曾因未挂载 data 卷留下悬空 Capture 行，补写磁盘 blob
                if not blob_file_path(sha).is_file():
                    put_blob_bytes(payload)
                return False
            _, created = record_capture(db, source.id, payload, mime=mime)
            existing_shas.add(sha)
            return created

        # 1. 原子事件按日分组 → captures
        days: dict[str, list[str]] = {}
        max_log_ts = None
        n_events = 0
        with events_file.open() as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    continue
                n_events += 1
                day = ev.get("at", "")[:10]
                days.setdefault(day, []).append(line)
                if ev.get("at") and (max_log_ts is None or ev["at"] > max_log_ts):
                    max_log_ts = ev["at"]
        caps = 0
        for day, lines in sorted(days.items()):
            if capture_once(("\n".join(lines) + "\n").encode(), "application/x-ndjson"):
                caps += 1
        # 将归档末尾 2 天的原子事件预置到工作目录（按 hash 去重），供 worker 首跑跨边界闭合尾曲 unknown 会话
        work_dir = _work_dir()
        for day in sorted(days)[-2:]:
            wf = work_dir / f"events-{day}.jsonl"
            existing_hashes = set()
            if wf.is_file():
                for ln in wf.read_text().splitlines():
                    try:
                        existing_hashes.add(json.loads(ln).get("hash"))
                    except json.JSONDecodeError:
                        pass
            to_add = []
            for ln in days[day]:
                h = json.loads(ln).get("hash")
                if h and h not in existing_hashes:
                    existing_hashes.add(h)
                    to_add.append(ln)
            if to_add:
                with wf.open("a") as fh:
                    fh.write("\n".join(to_add) + "\n")
        print(f"原子事件: {n_events} 条 / {len(days)} 天 → captures 新增 {caps}")

        # 2. stats 快照 → captures
        snap_caps = 0
        max_stats_ts = 0
        if snaps_dir.is_dir():
            for snap in sorted(snaps_dir.glob("*.json")):
                raw = snap.read_bytes()
                if capture_once(raw, "application/json"):
                    snap_caps += 1
                try:
                    for e in json.loads(raw):
                        max_stats_ts = max(max_stats_ts, e.get("timestamp") or 0)
                except json.JSONDecodeError:
                    pass
        print(f"stats 快照: captures 新增 {snap_caps}, max_ts={max_stats_ts}")

        # 3. 会话 → played 事件（insert-only：已有该会话键的事件一律跳过，绝不 amend——
        #    回填是历史导入，集成版可能已用更晚的证据把 unknown 解析成 completed，
        #    重跑回填不得用陈旧 outcome 覆盖新数据）
        outcomes: Counter = Counter()
        matched = unmatched = written = skipped_existing = 0
        existing_keys = {
            r[0] for r in db.query(ItemEvent.external_id).filter(
                ItemEvent.type == "played", ItemEvent.origin == ORIGIN,
                ItemEvent.external_id.isnot(None),
            ).all()
        }
        if sessions_file.exists():
            with sessions_file.open() as f:
                for line in f:
                    try:
                        s = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not s.get("song_id"):
                        continue
                    cid = items.get(f"songloft:{s['song_id']}")
                    if not cid:
                        unmatched += 1
                        continue
                    matched += 1
                    outcomes[s.get("outcome") or "unknown"] += 1
                    key = s.get("key") or _h("session", s["song_id"], s["started_at"])
                    if key in existing_keys:
                        skipped_existing += 1
                        continue
                    listened = s.get("listened_s")
                    meta = {
                        "duration": listened,
                        "position": listened,
                        "outcome": s.get("outcome") or "unknown",
                        "device": s.get("device") or "unknown",
                        "context": ({"type": "playlist", "key": str(s["playlist_id"])}
                                    if s.get("playlist_id") else None),
                        "migrated": True,
                    }
                    ev = append_event(
                        db, cid, "played", origin=ORIGIN,
                        at=_parse_dt(s["started_at"]).replace(tzinfo=None),
                        external_id=key, meta=meta,
                    )
                    if ev.created_at >= run_start:
                        written += 1
            db.commit()
        print(f"会话: 匹配 {matched} / 无条目 {unmatched} / 跳过已有 {skipped_existing}, 本次新写 {written}, outcomes={dict(outcomes)}")

        # 4. checkpoint：集成版从归档末端续接
        row = db.get(SystemSetting, CHECKPOINT_KEY)
        if not row:
            row = SystemSetting(key=CHECKPOINT_KEY, description="Songloft 行为提取 checkpoint（D45）")
            db.add(row)
        cp = {}
        try:
            cp = json.loads(row.value) if row.value else {}
        except json.JSONDecodeError:
            pass
        if max_log_ts and (not cp.get("last_log_ts") or max_log_ts > cp["last_log_ts"]):
            cp["last_log_ts"] = max_log_ts
        if max_stats_ts and max_stats_ts > (cp.get("last_stats_ts") or 0):
            cp["last_stats_ts"] = max_stats_ts
        captured_ev_days = set(cp.get("captured_event_days") or [])
        today_utc = utcnow().strftime("%Y-%m-%d")
        for day in days:
            if day < today_utc:
                captured_ev_days.add(day)
        cp["captured_event_days"] = sorted(captured_ev_days)[-16:]
        row.value = json.dumps(cp, ensure_ascii=False)
        db.commit()
        print(f"checkpoint: {cp}")
        print("回填完成")


if __name__ == "__main__":
    main()
