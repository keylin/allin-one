"""Songloft 行为证据提取服务（D45/D47）—— worker periodic 任务调用，服务层直写不经 HTTP push。

双源（只读挂载，路径 settings.SONGLOFT_LOGS_DIR / SONGLOFT_STATS_DIR）：
  源 A  stats 插件事件文件 play_history：逐次 finish 事件（songId/timestamp 毫秒/duration/source）
  源 B  每日日志文件 songloft-YYYY-MM-DD.log：格式与 docker logs 一致，保留仅 8 天

写入：
  原始日文件（日完结后）/ stats 快照 / 原子事件日 jsonl → captures（原件原则 D18/D19）
  会话 → item_events played（origin=sync:songloft，external_id=会话键哈希，append_event 幂等）
  checkpoint → SystemSetting kv；原子事件工作文件 → data/songloft-behavior/

失败语义（基建契约 D47）：缺挂载 / 格式漂移超阈值 / 读取异常 → raise，任务 failed，禁止静默 skip。
解析/因果排序/保守重建逻辑移植自 the-one 宿主原型 behavior-extract.py（2026-12-19 实测验证：
access log 时间戳是请求完成时刻须按 request_start 排序、dur_ms 科学计数法、暂停长连接墙钟封顶、
证据链不闭合归 unknown 不臆造）。

已知口径：miot 跳过不写 Songloft play_history，本服务是跳过证据唯一来源；电台播放无曲库条目，
不产生 played 事件（原子事件仍归档）；web 预览播放是独立上下文，只归档原子事件不重建会话。
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.time import utcnow
from app.models.content import ContentItem
from app.models.system_setting import SystemSetting
from app.services.blob_store import record_capture
from app.services.item_events import append_event

logger = logging.getLogger(__name__)

CHECKPOINT_KEY = "songloft_behavior_checkpoint"
ORIGIN = "sync:songloft"
OVERLAP_S = 5
UNPARSED_FAIL_THRESHOLD = 50  # 打算解析却失败的行数超过此值 → 格式漂移，任务失败
SESSION_EMIT_WINDOW_DAYS = 3  # 增量运行时只重放近 N 天会话（幂等兜底重叠）；首跑全量

# ---- 日志解析（与宿主原型一致，格式守卫只盯打算解析的行）----

TS_RE = re.compile(r"^time=(\S+) level=(\w+) msg=(.*)$")
PLAYEVENT_RE = re.compile(r"\[PlayEvent\] type=(\w+) source=(\S+) songId=(\d+) (.*)$")
URLBUILDER_RE = re.compile(r"\[URLBuilder\] speaker play .*songId=(\d+)")
PLAYING_RE = re.compile(
    r"\[PlaylistManager\] Playing song index=(\d+) title=(.*?) artist=(.*?) "
    r"duration=(\d+) seek=(\d+) speed=(\S+) targets=(\d+)"
)
PLAYLIST_STARTED_RE = re.compile(r"\[PlaylistManager\] Playlist started id=(\d+)")
ACCESS_RE = re.compile(
    r"^access method=(\w+) path=(\S+) status=(\d+) bytes=(\d+) "
    r"dur_ms=([\d.eE+]+) remote=(\S+)"
)
STREAM_RE = re.compile(r"^/api/v1/songs/(\d+)/play$")
ACTION_RE = re.compile(r"^/api/v1/jsplugin/miot/api/player/(next|toggle|seek|song/remove)$")
PLAYED_POST_RE = re.compile(r"^/api/v1/songs/(\d+)/played$")
STATE_RE = re.compile(
    r"\[PlaylistManager\] (Song finished.*|Playback stopped.*|External stop confirmed.*)$"
)
VOICE_RE = re.compile(r'\[VoiceMemoryV2\] (?:miss|hit) query="([^"]*)"')
RELEVANT_RE = re.compile(
    r"\[PlayEvent\]|\[URLBuilder\]|Playing song|player/(next|toggle|seek|song/remove)"
    r"|songs/\d+/(play|played)"
)


class BehaviorExtractError(Exception):
    """前置条件不满足或格式漂移——任务必须 failed（D47 契约）"""


def _utc(ts: str) -> str:
    return datetime.fromisoformat(ts).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _utc_ms(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _ms_utc(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _h(*parts) -> str:
    return hashlib.sha256("|".join(str(p) for p in parts).encode()).hexdigest()[:32]


def _parse_dt(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def parse_log_line(line: str) -> dict | None:
    """一行日志 → 原子事件 dict；不认识 → None。"""
    m = TS_RE.match(line)
    if not m:
        return None
    ts_raw, _level, msg = m.groups()
    try:
        at = _utc(ts_raw)
        sort_ts = _utc_ms(datetime.fromisoformat(ts_raw))
    except ValueError:
        return None
    base = {"at": at, "ts_raw": ts_raw, "sort_ts": sort_ts, "src": "log"}

    pe = PLAYEVENT_RE.search(msg)
    if pe:
        typ, source, sid, rest = pe.groups()
        artist, _, title = rest.partition(" - ")
        return {**base, "kind": typ, "song_id": int(sid), "source": source,
                "title": title or rest, "artist": artist, "hash": _h("logevent", ts_raw, msg)}

    ub = URLBUILDER_RE.search(msg)
    if ub:
        return {**base, "kind": "speaker_play", "song_id": int(ub.group(1)),
                "hash": _h("urlbuilder", ts_raw, msg)}

    ps = PLAYLIST_STARTED_RE.search(msg)
    if ps:
        return {**base, "kind": "playlist_started", "playlist_id": int(ps.group(1)),
                "hash": _h("playlist_started", ts_raw, msg)}

    pl = PLAYING_RE.search(msg)
    if pl:
        idx, title, artist, dur, seek, _speed, targets = pl.groups()
        return {**base, "kind": "playing", "index": int(idx), "title": title, "artist": artist,
                "duration": int(dur), "seek": int(seek), "targets": int(targets),
                "hash": _h("playing", ts_raw, msg)}

    st = STATE_RE.search(msg)
    if st:
        text = st.group(1)
        state = ("finished" if text.startswith("Song finished")
                 else "stopped" if text.startswith("Playback stopped") else "external_stop")
        return {**base, "kind": "plugin_state", "state": state, "detail": text,
                "hash": _h("state", ts_raw, msg)}

    vo = VOICE_RE.search(msg)
    if vo:
        return {**base, "kind": "voice", "query": vo.group(1), "hash": _h("voice", ts_raw, msg)}

    ac = ACCESS_RE.match(msg)
    if ac:
        method, path, status, nbytes, dur_ms, remote = ac.groups()
        stream = STREAM_RE.match(path)
        action = ACTION_RE.match(path)
        if stream and method == "GET":
            dur = float(dur_ms)
            return {**base, "kind": "stream_end", "song_id": int(stream.group(1)),
                    "listened_s": round(dur / 1000, 1), "bytes": int(nbytes),
                    "remote": remote.rsplit(":", 1)[0], "status": int(status),
                    "request_start": _utc_ms(datetime.fromisoformat(ts_raw) - timedelta(milliseconds=dur)),
                    "hash": _h("stream", ts_raw, path, dur_ms)}
        if action and method == "POST":
            dur = float(dur_ms)
            req_start = _utc_ms(datetime.fromisoformat(ts_raw) - timedelta(milliseconds=dur))
            return {**base, "kind": "action", "action": action.group(1).replace("/", "_"),
                    "remote": remote.rsplit(":", 1)[0], "status": int(status),
                    "request_start": req_start,
                    "sort_ts": req_start,  # 因果排序：按下时刻早于日志完成时刻
                    "hash": _h("action", ts_raw, path, dur_ms)}
        pp = PLAYED_POST_RE.match(path)
        if pp and method == "POST":
            return {**base, "kind": "played_post", "song_id": int(pp.group(1)),
                    "status": int(status), "hash": _h("played_post", ts_raw, path)}

    if "[JS][plugin]" in msg:
        return {**base, "kind": "plugin_log", "detail": msg[:300],
                "hash": _h("plugin_log", ts_raw, msg)}
    return None


# ---- 会话重建（保守：证据链不闭合归 unknown）----

def rebuild_sessions(events: list[dict]) -> list[dict]:
    events = sorted(events, key=lambda e: (e.get("sort_ts") or e["at"], e.get("ts_raw", "")))
    sessions: list[dict] = []
    cur: dict | None = None
    cur_playlist: int | None = None

    def close(s, outcome, ended_at, listened=None):
        s["outcome"] = outcome
        s["ended_at"] = ended_at
        if listened is not None:
            s["listened_s"] = listened
        if outcome == "completed":
            # 完成=播完全曲；拉流时长受预取缓冲影响偏短，不是实听时长
            if s.get("duration"):
                s["listened_s"] = s["duration"]
            elif s["listened_s"] is None and ended_at:
                s["listened_s"] = round((_parse_dt(ended_at) - _parse_dt(s["started_at"])).total_seconds(), 1)
        sessions.append(s)

    for e in events:
        k = e["kind"]
        ets = e.get("sort_ts") or e["at"]
        if k == "playlist_started":
            cur_playlist = e.get("playlist_id")
        elif k == "speaker_play":
            if cur and cur.get("song_id"):
                close(cur, "unknown", ets)
            cur = {"song_id": e["song_id"], "title": None, "artist": None, "duration": None,
                   "started_at": ets, "source": "miot", "device": "speaker", "listened_s": None,
                   "playlist_id": cur_playlist}
        elif k == "playing" and cur and cur.get("title") is None:
            cur.update(title=e.get("title"), artist=e.get("artist"), duration=e.get("duration"))
        elif k == "stream_end" and cur and e.get("song_id") == cur.get("song_id"):
            ls = e.get("listened_s")
            if ls is not None and (cur["listened_s"] is None or ls > cur["listened_s"]):
                cur["listened_s"] = ls  # targets=2 多音箱取最长
            cur["device"] = e.get("remote") or cur["device"]
        elif k == "finish" and cur and e.get("song_id") == cur.get("song_id"):
            close(cur, "completed", ets)
            cur = None
        elif k == "plugin_state" and e["state"] == "finished" and cur:
            close(cur, "completed", ets)
            cur = None
        elif k == "action" and e["action"] == "next" and cur and cur.get("song_id"):
            listened = cur["listened_s"]
            if listened is None:
                listened = round((_parse_dt(e["request_start"]) - _parse_dt(cur["started_at"])).total_seconds(), 1)
            close(cur, "skipped", e["request_start"], listened)
            cur = None
        elif k == "plugin_state" and e["state"] in ("stopped", "external_stop") and cur:
            close(cur, "stopped", ets)
            cur = None
    if cur and cur.get("song_id"):
        close(cur, "unknown", None)  # 窗口末尾未闭合（可能仍在播）

    # 事后精化：拉流记录回填实听秒数；completed 不回填（预取缓冲）；
    # 音箱暂停保持拉流连接（dur_ms 可达数十分钟），非完成会话用墙钟封顶
    streams = [e for e in events if e["kind"] == "stream_end"]
    for s in sessions:
        if s["outcome"] == "completed":
            continue
        t0 = _parse_dt(s["started_at"])
        best = None
        for st in streams:
            if st.get("song_id") != s["song_id"]:
                continue
            if abs((_parse_dt(st["request_start"]) - t0).total_seconds()) <= 10:
                if best is None or st["listened_s"] > best:
                    best = st["listened_s"]
        if best is not None:
            if s.get("ended_at"):
                wall = (_parse_dt(s["ended_at"]) - t0).total_seconds()
                best = min(best, round(wall + 2, 1))
            s["listened_s"] = best
            s["listened_exact"] = True
    return sessions


# ---- checkpoint 与工作文件 ----

def _work_dir() -> Path:
    d = Path(settings.DATA_DIR) / "songloft-behavior"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _load_checkpoint(db: Session) -> dict:
    row = db.get(SystemSetting, CHECKPOINT_KEY)
    if row and row.value:
        try:
            return json.loads(row.value)
        except json.JSONDecodeError:
            logger.warning("[songloft_behavior] checkpoint 损坏，按首跑处理")
    return {}


def _save_checkpoint(db: Session, cp: dict):
    row = db.get(SystemSetting, CHECKPOINT_KEY)
    if not row:
        row = SystemSetting(key=CHECKPOINT_KEY, description="Songloft 行为提取 checkpoint（D45）")
        db.add(row)
    row.value = json.dumps(cp, ensure_ascii=False)
    db.commit()


def _load_working_events(days: int | None = None, *, since_day: str | None = None) -> list[dict]:
    """读工作 jsonl（全部、近 N 天或自 since_day YYYY-MM-DD 起）。
    原子事件是不可再生原料的本地副本，固化后仍在 captures。"""
    files = sorted(_work_dir().glob("events-*.jsonl"))
    cutoff = since_day
    if cutoff is None and days is not None:
        cutoff = (utcnow() - timedelta(days=days)).strftime("%Y-%m-%d")
    if cutoff is not None:
        files = [f for f in files if f.stem >= f"events-{cutoff}"]
    events = []
    for f in files:
        with f.open() as fh:
            for line in fh:
                try:
                    events.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
    return events


def _append_working_events(events: list[dict]):
    by_day: dict[str, list[dict]] = {}
    for e in events:
        day = e["at"][:10]
        by_day.setdefault(day, []).append(e)
    for day, evs in by_day.items():
        with (_work_dir() / f"events-{day}.jsonl").open("a") as fh:
            for e in evs:
                fh.write(json.dumps(e, ensure_ascii=False) + "\n")


# ---- 主流程 ----

def extract(db: Session, source, on_progress=None) -> dict:
    """执行一次提取。前置条件不满足 raise BehaviorExtractError（任务 failed，D47 契约）。"""
    logs_dir = Path(settings.SONGLOFT_LOGS_DIR)
    stats_dir = Path(settings.SONGLOFT_STATS_DIR)
    if not logs_dir.is_dir():
        raise BehaviorExtractError(f"日志挂载缺失: {logs_dir}（compose 须注入 Songloft logs 只读挂载）")
    if not stats_dir.is_dir():
        raise BehaviorExtractError(f"stats 挂载缺失: {stats_dir}（compose 须注入 Songloft stats 只读挂载）")
    stats_file = stats_dir / "play_history"
    if not stats_file.exists():
        raise BehaviorExtractError(f"stats 事件文件不存在: {stats_file}")

    run_start = utcnow()
    cp = _load_checkpoint(db)
    first_run = not cp.get("last_log_ts")
    last_log_ts = cp.get("last_log_ts")
    last_stats_ts = cp.get("last_stats_ts") or 0
    captured_log_days = set(cp.get("captured_log_days") or [])
    captured_event_days = set(cp.get("captured_event_days") or [])

    # 重建与去重窗口下界：首跑读全量；增量跑取 min(常规 4 天窗口, checkpoint 前一天)
    # 防止回填距今 >4 天或 worker 停机数日恢复时，日志虽已解析却在会话重建阶段被 4 天窗口截断漏写
    if first_run:
        emit_since_day = None
    else:
        default_since = (utcnow() - timedelta(days=SESSION_EMIT_WINDOW_DAYS + 1)).strftime("%Y-%m-%d")
        cp_since = (_parse_dt(last_log_ts) - timedelta(days=1)).strftime("%Y-%m-%d")
        emit_since_day = min(default_since, cp_since)

    new_events: list[dict] = []
    seen = {e["hash"] for e in _load_working_events(since_day=emit_since_day)}
    unparsed = 0
    captures_new = 0

    # 源 A：stats 快照 + 增量 finish 事件
    raw_stats = stats_file.read_bytes()
    try:
        stats_events = json.loads(raw_stats)
    except json.JSONDecodeError as e:
        raise BehaviorExtractError(f"stats 文件格式漂移（无法解析）: {e}") from e
    today = utcnow().strftime("%Y-%m-%d")
    if cp.get("stats_snapshot_day") != today:
        _, created = record_capture(db, source.id, raw_stats, mime="application/json")
        captures_new += int(created)
        cp["stats_snapshot_day"] = today
    max_stats_ts = last_stats_ts
    for e in stats_events:
        ts = e.get("timestamp") or 0
        if ts <= last_stats_ts:
            continue
        key = _h("stats", e.get("songId"), ts, e.get("source"))
        max_stats_ts = max(max_stats_ts, ts)
        if key in seen:
            continue
        seen.add(key)
        new_events.append({
            "kind": "finish", "src": "stats-file", "song_id": e.get("songId"),
            "title": e.get("title"), "artist": e.get("artist"), "album": e.get("album"),
            "source": e.get("source"), "song_type": e.get("type"), "duration": e.get("duration"),
            "at": _ms_utc(ts), "sort_ts": _utc_ms(datetime.fromtimestamp(ts / 1000, timezone.utc)),
            "hash": key,
        })

    # 源 B：每日日志文件（checkpoint 续接 + 重叠去重）
    overlap_ts = None
    if last_log_ts:
        overlap_ts = _utc_ms(_parse_dt(last_log_ts) - timedelta(seconds=OVERLAP_S))
    log_files = sorted(logs_dir.glob("songloft-*.log"))
    max_log_ts = last_log_ts
    cutoff_day = ((_parse_dt(last_log_ts) - timedelta(days=1)).strftime("%Y-%m-%d")
                  if last_log_ts else None)
    for lf in log_files:
        day = lf.stem.replace("songloft-", "")
        if cutoff_day and day < cutoff_day:
            continue  # 整天早于 checkpoint 前一天；跨日边界由 overlap_ts 事件级过滤兜住
        try:
            text = lf.read_text(errors="replace")
        except OSError as e:
            raise BehaviorExtractError(f"日志文件读取失败 {lf.name}: {e}") from e
        for line in text.splitlines():
            if not line.startswith("time="):
                continue
            ev = parse_log_line(line)
            if ev is None:
                if RELEVANT_RE.search(line):
                    unparsed += 1
                continue
            if overlap_ts and ev.get("sort_ts", ev["at"]) < overlap_ts:
                continue
            if max_log_ts is None or ev["at"] > max_log_ts:
                max_log_ts = ev["at"]
            if ev["hash"] in seen:
                continue
            seen.add(ev["hash"])
            new_events.append(ev)
        # 日完结的原始文件固化进 captures（一次性，checkpoint 记录防重）
        if day < today and day not in captured_log_days:
            _, created = record_capture(db, source.id, lf.read_bytes(), mime="text/plain")
            captures_new += int(created)
            captured_log_days.add(day)

    if unparsed > UNPARSED_FAIL_THRESHOLD:
        raise BehaviorExtractError(
            f"格式漂移：{unparsed} 行相关日志无法解析（Songloft 升级可能改了格式），需人工核查"
        )

    _append_working_events(new_events)
    db.commit()

    # 会话重建 + played 事件（幂等）。覆盖 emit_since_day 以来全部工作事件（含跨多日回填/恢复缺口）
    work_events = _load_working_events(since_day=emit_since_day)
    sessions = rebuild_sessions(work_events)
    items = {
        it.external_id: it.id
        for it in db.query(ContentItem.external_id, ContentItem.id).filter(
            ContentItem.kind == "music", ContentItem.source_id == source.id
        ).all()
    }
    sessions_new = 0
    unmatched = 0
    by_outcome: dict[str, int] = {}
    for s in sessions:
        if not s.get("song_id"):
            continue
        cid = items.get(f"songloft:{s['song_id']}")
        if not cid:
            unmatched += 1  # 电台/已删曲目：无条目不产事件，原子事件已归档
            continue
        key = _h("session", s["song_id"], s["started_at"])
        outcome = s["outcome"]
        by_outcome[outcome] = by_outcome.get(outcome, 0) + 1
        listened = s.get("listened_s")
        meta = {
            "duration": listened,
            "position": listened,
            "outcome": outcome,
            "device": s.get("device") or "unknown",
            "context": ({"type": "playlist", "key": str(s["playlist_id"])}
                        if s.get("playlist_id") else None),
            # 幂等重放要求 meta 键集稳定：amend 是合并语义，缺键会让回填的 migrated=true
            # 永远残留、每次重放都判"有变化"而无限 amend。显式声明来源，键集与回填对齐。
            "migrated": False,
        }
        ev = append_event(
            db, cid, "played", origin=ORIGIN,
            at=_parse_dt(s["started_at"]).replace(tzinfo=None),
            external_id=key, meta=meta,
        )
        if ev.created_at >= run_start:
            sessions_new += 1  # 本次新写入（含 amend）；幂等命中返回原事件不计
    db.commit()

    # 原子事件日 jsonl 固化（日完结后一次性）；固化后清理 10 天前的本地工作文件
    # （captures 才是归档真相；重建窗口只用近 4 天，seen 去重只用近 3 天。
    #  不清理的话 stats 回溯事件会让工作文件跨数十天，checkpoint 列表裁剪后重复固化）
    keep_cutoff = (utcnow() - timedelta(days=10)).strftime("%Y-%m-%d")
    for f in sorted(_work_dir().glob("events-*.jsonl")):
        day = f.stem.replace("events-", "")
        if day < today and day not in captured_event_days:
            _, created = record_capture(db, source.id, f.read_bytes(), mime="application/x-ndjson")
            captures_new += int(created)
            captured_event_days.add(day)
        if day < keep_cutoff:
            f.unlink(missing_ok=True)

    cp.update({
        "last_log_ts": max_log_ts,
        "last_stats_ts": max_stats_ts,
        "captured_log_days": sorted(captured_log_days)[-16:],
        "captured_event_days": sorted(captured_event_days)[-16:],
    })
    _save_checkpoint(db, cp)

    stats = {
        "events_new": len(new_events),
        "sessions_emitted": len(sessions),
        "sessions_new": sessions_new,
        "by_outcome": by_outcome,
        "unmatched": unmatched,
        "unparsed": unparsed,
        "captures_new": captures_new,
        "first_run": first_run,
    }
    logger.info(f"[songloft_behavior] {stats}")
    return stats
