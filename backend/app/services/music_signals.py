"""音乐信号计算（D43 §5）—— 读时投影，首期不物化（双向门：规模拉动再做）。

信号 = item_events played 有效事件（含 amend/retract 更正）+ raw_data.songloft 聚合事实。
口径警示（D45）：聚合 play_count = miot 完成 + web 起始，不含被跳过的播放；
逐次 played 事件是跳过/实听时长的唯一来源。skip_rate 分母只取 completed+skipped
（stopped/unknown 不是偏好信号）。时段直方图按 CST（+8）折算——收听时段模式用于场景推荐。
"""

from __future__ import annotations

from datetime import timedelta, timezone

from sqlalchemy.orm import Session

from app.core.time import utcnow
from app.models.content import ContentItem, ItemEvent, ItemState
from app.models.kinds import ContentKind
from app.services.item_events import resolve_effective_events

_CST = timezone(timedelta(hours=8))
_PREFERENCE_OUTCOMES = ("completed", "skipped")


def compute_music_signals(
    db: Session,
    window_days: int = 30,
    content_id: str | None = None,
    in_library_only: bool = False,
) -> dict:
    window_start = utcnow() - timedelta(days=window_days)
    q = db.query(ContentItem).filter(ContentItem.kind == ContentKind.MUSIC.value)
    if content_id:
        q = q.filter(ContentItem.id == content_id)
    if in_library_only:
        q = q.filter(ContentItem.raw_data["songloft"]["in_library"].astext == "true")
    items = q.all()
    ids = [it.id for it in items]

    ev_map: dict[str, list[ItemEvent]] = {i: [] for i in ids}
    if ids:
        for ev in (
            db.query(ItemEvent)
            .filter(ItemEvent.content_id.in_(ids), ItemEvent.type == "played",
                    ItemEvent.at >= window_start)
            .all()
        ):
            ev_map.setdefault(ev.content_id, []).append(ev)

    states = {
        s.content_id: s
        for s in db.query(ItemState).filter(ItemState.content_id.in_(ids)).all()
    } if ids else {}

    tracks = []
    outcome_totals: dict[str, int] = {}
    artist_plays: dict[str, int] = {}
    for it in items:
        eff = [e for e in resolve_effective_events(ev_map.get(it.id, [])) if e.type == "played"]
        outcomes: dict[str, int] = {}
        listened: list[float] = []
        hours = [0] * 24
        last_played = None
        for e in eff:
            meta = e.meta if isinstance(e.meta, dict) else {}
            o = meta.get("outcome") or "unknown"
            outcomes[o] = outcomes.get(o, 0) + 1
            outcome_totals[o] = outcome_totals.get(o, 0) + 1
            d = meta.get("duration")
            if isinstance(d, (int, float)) and o in _PREFERENCE_OUTCOMES:
                listened.append(float(d))
            if e.at:
                hours[e.at.replace(tzinfo=timezone.utc).astimezone(_CST).hour] += 1
                if last_played is None or e.at > last_played:
                    last_played = e.at
        completed = outcomes.get("completed", 0)
        skipped = outcomes.get("skipped", 0)
        denom = completed + skipped
        raw = it.raw_data if isinstance(it.raw_data, dict) else {}
        sl = raw.get("songloft") or {}
        agg_count = sum(c.get("play_count", 0) for c in sl.get("contexts") or [])
        agg_last = sl.get("last_played_at")
        artist = it.author or "未知"
        artist_plays[artist] = artist_plays.get(artist, 0) + len(eff)
        st = states.get(it.id)
        tracks.append({
            "content_id": it.id,
            "songloft_id": sl.get("song_id"),
            "title": it.title,
            "artist": it.author,
            "album": raw.get("album"),
            "genre": raw.get("genre"),
            "year": raw.get("year"),
            "duration": raw.get("duration"),
            "in_library": sl.get("in_library", True),
            "source": raw.get("source") or "songloft",
            "plays_window": len(eff),
            "outcomes": outcomes,
            "skip_rate": round(skipped / denom, 3) if denom else None,
            "avg_listened_s": round(sum(listened) / len(listened), 1) if listened else None,
            "last_played_at": (last_played.isoformat() if last_played else None) or agg_last,
            "hour_histogram_cst": hours,
            "play_count_agg": agg_count,  # 聚合口径：miot 完成 + web 起始，不含跳过
            "favorited": bool(st and st.favorited_at),
            "rating": st.rating if st else None,
            "tags": list(st.tags) if st and st.tags else [],
            "note": st.note if st else None,
        })

    tracks.sort(key=lambda t: (t["plays_window"], t["play_count_agg"]), reverse=True)
    top_artists = sorted(artist_plays.items(), key=lambda kv: kv[1], reverse=True)[:10]
    return {
        "window_days": window_days,
        "tracks_total": len(items),
        "tracks_with_events": sum(1 for t in tracks if t["plays_window"] > 0),
        "outcome_totals": outcome_totals,
        "top_artists_by_plays": [{"artist": a, "plays": n} for a, n in top_artists if n > 0],
        "tracks": tracks,
    }
