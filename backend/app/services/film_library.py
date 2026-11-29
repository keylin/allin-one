"""影视资料库服务（v2 模型）—— 影片 upsert、原件差异事件派生、海报 Asset 落地、观影事件读写与序列化

规则出处:
  - docs/design_film_library.md §1–§4
  - docs/design_data_model.md §4, §6, §8.3
  - the-one `_spec/决策记录.md` D5, D13–D15, D19, D22, D34
"""

from __future__ import annotations

import logging
import uuid
from datetime import date, datetime
from typing import Any
from urllib.parse import quote

import httpx
from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.core.time import utcnow
from app.models.content import (
    Asset,
    ContentItem,
    ItemEvent,
    ItemState,
    PipelineItemStatus,
    SourceConfig,
)
from app.models.credential import PlatformCredential
from app.models.kinds import ContentKind, FILM_WATCH_STATUSES
from app.models.source_types import SourceType
from app.models.system_setting import SystemSetting
from app.services.blob_store import create_landed_asset
from app.services.item_events import (
    EffectiveEvent,
    amend_event,
    append_event,
    retract_event,
    set_attitude,
    sorted_watched_events,
    update_observation,
)

logger = logging.getLogger(__name__)

WATCH_STATUSES = FILM_WATCH_STATUSES
FILM_SOURCE_TYPES = (SourceType.SYNC_EMBY.value, SourceType.USER_FILM.value)
IS_FILM = ContentItem.kind == ContentKind.FILM.value
KINDS = ("movie", "series")

TMDB_API_BASE = "https://api.themoviedb.org/3"
TMDB_IMAGE_BASE = "https://image.tmdb.org/t/p"


# ─── 身份键 ───────────────────────────────────────────────────────────────────

def tmdb_external_id(kind: str, tmdb_id: str | int) -> str:
    return f"tmdb:{kind}:{tmdb_id}"


def manual_external_id(title: str, year: int | None) -> str:
    key = f"{title.strip().lower()}|{year or ''}"
    return f"manual:{uuid.uuid5(uuid.NAMESPACE_URL, key).hex}"


def parse_external_id(external_id: str) -> dict:
    parts = (external_id or "").split(":")
    if len(parts) == 3 and parts[0] == "tmdb":
        return {"scheme": "tmdb", "kind": parts[1], "id": parts[2]}
    if len(parts) == 2:
        return {"scheme": parts[0], "kind": None, "id": parts[1]}
    return {"scheme": None, "kind": None, "id": external_id}


# ─── 源与凭证 ─────────────────────────────────────────────────────────────────

def get_or_create_film_source(db: Session, source_type: str) -> SourceConfig:
    if source_type not in FILM_SOURCE_TYPES:
        raise ValueError(f"不是影视源类型: {source_type}")
    source = db.query(SourceConfig).filter(SourceConfig.source_type == source_type).first()
    if source:
        return source
    name = "Emby" if source_type == SourceType.SYNC_EMBY.value else "手工影片"
    source = SourceConfig(
        id=uuid.uuid4().hex,
        name=name,
        source_type=source_type,
        schedule_enabled=False,
        schedule_mode="manual",
        is_active=True,
    )
    db.add(source)
    db.commit()
    return source


def get_emby_connection(db: Session) -> dict | None:
    from app.core.crypto import decrypt_credential

    source = (
        db.query(SourceConfig)
        .filter(SourceConfig.source_type == SourceType.SYNC_EMBY.value)
        .first()
    )
    if not source or not source.credential_id:
        return None
    cred = db.get(PlatformCredential, source.credential_id)
    if not cred:
        return None
    extra = cred.extra_info if isinstance(cred.extra_info, dict) else {}
    base_url = (extra.get("base_url") or "").rstrip("/")
    if not base_url:
        return None
    return {
        "base_url": base_url,
        "api_key": decrypt_credential(cred.credential_data),
        "user_id": extra.get("user_id"),
        "user_name": extra.get("user_name") or "emby",
        "server_id": extra.get("server_id"),
    }


def emby_item_url(conn: dict | None, item_id: str | None) -> str | None:
    if not conn or not item_id:
        return None
    url = f"{conn['base_url']}/web/index.html#!/item?id={item_id}"
    if conn.get("server_id"):
        url += f"&serverId={conn['server_id']}"
    return url


def get_tmdb_api_key(db: Session) -> str:
    from app.core.crypto import decrypt_credential

    row = db.get(SystemSetting, "tmdb_api_key")
    if not row or not row.value:
        return ""
    return decrypt_credential(row.value)


# ─── TMDb 与豆瓣 ──────────────────────────────────────────────────────────────

def _tmdb_get(api_key: str, path: str, params: dict | None = None) -> dict:
    query = {"api_key": api_key, "language": "zh-CN", **(params or {})}
    with httpx.Client(timeout=15) as client:
        resp = client.get(f"{TMDB_API_BASE}{path}", params=query)
        resp.raise_for_status()
        return resp.json()


def tmdb_search(api_key: str, q: str, year: int | None = None, limit: int = 10) -> list[dict]:
    data = _tmdb_get(api_key, "/search/multi", {"query": q, "include_adult": "false", "page": 1})
    results = []
    for item in data.get("results", []):
        media_type = item.get("media_type")
        if media_type not in ("movie", "tv"):
            continue
        kind = "movie" if media_type == "movie" else "series"
        rel = item.get("release_date") or item.get("first_air_date") or ""
        item_year = int(rel[:4]) if rel[:4].isdigit() else None
        if year and item_year and abs(item_year - year) > 1:
            continue
        results.append(
            {
                "tmdb_id": str(item.get("id")),
                "kind": kind,
                "title": item.get("title") or item.get("name") or "",
                "original_title": item.get("original_title") or item.get("original_name") or "",
                "year": item_year,
                "overview": (item.get("overview") or "")[:300],
                "poster_path": item.get("poster_path"),
                "vote_average": item.get("vote_average"),
            }
        )
        if len(results) >= limit:
            break
    return results


def tmdb_details(api_key: str, kind: str, tmdb_id: str | int) -> dict:
    path = f"/movie/{tmdb_id}" if kind == "movie" else f"/tv/{tmdb_id}"
    extra = "credits,external_ids" if kind == "movie" else "credits,aggregate_credits,external_ids"
    data = _tmdb_get(api_key, path, {"append_to_response": extra})
    credits = data.get("credits") or {}
    if kind == "movie":
        directors = [p["name"] for p in credits.get("crew", []) if p.get("job") == "Director"]
        release = data.get("release_date") or ""
        runtime = data.get("runtime")
        title = data.get("title") or ""
        original_title = data.get("original_title") or ""
        cast = [p["name"] for p in credits.get("cast", [])[:10] if p.get("name")]
    else:
        directors = [p["name"] for p in data.get("created_by", []) if p.get("name")]
        if not directors:
            agg = data.get("aggregate_credits") or {}
            seen: list[str] = []
            for p in agg.get("crew", []):
                if (
                    any((j.get("job") or "") == "Director" for j in p.get("jobs", []))
                    and p.get("name")
                    and p["name"] not in seen
                ):
                    seen.append(p["name"])
            directors = seen[:3]
        release = data.get("first_air_date") or ""
        runtimes = data.get("episode_run_time") or []
        runtime = runtimes[0] if runtimes else None
        title = data.get("name") or ""
        original_title = data.get("original_name") or ""
        agg_cast = (data.get("aggregate_credits") or {}).get("cast") or credits.get("cast", [])
        cast = [p["name"] for p in agg_cast[:10] if p.get("name")]

    countries = [c.get("iso_3166_1") for c in data.get("production_countries", []) if c.get("iso_3166_1")]
    if not countries and kind == "series":
        countries = data.get("origin_country") or []
    ext = data.get("external_ids") or {}
    return {
        "external_id": tmdb_external_id(kind, data["id"]),
        "kind": kind,
        "title": title,
        "original_title": original_title,
        "year": int(release[:4]) if release[:4].isdigit() else None,
        "release_date": release or None,
        "overview": data.get("overview") or "",
        "genres": [g["name"] for g in data.get("genres", []) if g.get("name")],
        "directors": directors,
        "cast": cast,
        "countries": countries,
        "runtime_min": runtime,
        "community_rating": data.get("vote_average"),
        "official_rating": None,
        "provider_ids": {
            "tmdb": str(data["id"]),
            "imdb": ext.get("imdb_id") or data.get("imdb_id"),
            "tvdb": str(ext["tvdb_id"]) if ext.get("tvdb_id") else None,
        },
        "poster": {"tmdb_path": data.get("poster_path")},
        "source": "tmdb",
    }


def enrichment_state(raw: dict, tmdb_configured: bool) -> str:
    if raw.get("enrich_failed"):
        return "failed"
    poster = raw.get("poster") or {}
    has_poster = bool(poster.get("emby_item_id") or poster.get("tmdb_path"))
    has_tmdb = bool((raw.get("provider_ids") or {}).get("tmdb"))
    if not has_poster or not has_tmdb:
        return "skeleton"
    sources = raw.get("sources") or []
    if "emby" in sources or "tmdb" in sources:
        return "full"
    return "partial"


def needs_enrichment(raw: dict, tmdb_configured: bool) -> bool:
    if not tmdb_configured:
        return False
    return enrichment_state(raw, tmdb_configured) in ("skeleton", "partial")


def find_unenriched(db: Session, limit: int = 50) -> list[ContentItem]:
    tmdb_configured = bool(get_tmdb_api_key(db))
    rows = db.query(ContentItem).filter(IS_FILM).order_by(ContentItem.created_at.asc()).all()
    out = []
    for c in rows:
        raw = c.raw_data if isinstance(c.raw_data, dict) else {}
        if needs_enrichment(raw, tmdb_configured):
            out.append(c)
            if len(out) >= limit:
                break
    return out


def enrich_film(db: Session, content: ContentItem) -> tuple[bool, str]:
    raw = content.raw_data if isinstance(content.raw_data, dict) else {}
    kind = raw.get("kind") or "movie"
    year = raw.get("year")
    tmdb = (raw.get("provider_ids") or {}).get("tmdb")

    api_key = get_tmdb_api_key(db)
    if not api_key:
        return False, "未配置 TMDb API Key（系统设置 · 影视资料库）"
    film: dict | None = None
    try:
        if tmdb:
            film = tmdb_details(api_key, kind, tmdb)
        else:
            hits = tmdb_search(api_key, content.title, year, limit=1)
            if hits:
                film = tmdb_details(api_key, hits[0]["kind"], hits[0]["tmdb_id"])
    except httpx.HTTPError as e:
        return False, f"TMDb 请求失败: {e}"
    if film is None:
        return False, "TMDb 没有搜索结果"

    new_external_id = film.get("external_id")
    if new_external_id and new_external_id != content.external_id:
        other = _find_film(db, new_external_id)
        if other and other.id != content.id:
            return False, f"与已有记录重复: {other.title} ({other.id})"
        content.external_id = new_external_id
        db.flush()
    film["external_id"] = content.external_id
    if year:
        film["year"] = year
    film["title"] = content.title
    source = db.get(SourceConfig, content.source_id) if content.source_id else None
    if source is None:
        source = get_or_create_film_source(db, SourceType.USER_FILM.value)
    upsert_films(db, source, [film])
    return True, film.get("source") or "enriched"


_DOUBAN_SUGGEST = "https://movie.douban.com/j/subject_suggest"
_DOUBAN_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36",
    "Referer": "https://movie.douban.com/",
    "Accept": "application/json",
}


def douban_resolve(title: str, original_title: str | None, year: int | None) -> str | None:
    def _query(q: str) -> list[dict]:
        with httpx.Client(timeout=15, headers=_DOUBAN_HEADERS) as client:
            resp = client.get(_DOUBAN_SUGGEST, params={"q": q})
            resp.raise_for_status()
            data = resp.json()
            return data if isinstance(data, list) else []

    def _pick(results: list[dict], q: str) -> str | None:
        cands = []
        for r in results:
            if r.get("type") not in ("movie", "tv", None):
                continue
            ry = r.get("year")
            try:
                ry_int = int(ry) if ry else None
            except ValueError:
                ry_int = None
            if year and ry_int and abs(ry_int - int(year)) > 1:
                continue
            score = 0
            if (r.get("title") or "").strip() == q.strip() or (r.get("sub_title") or "").strip() == q.strip():
                score += 2
            if year and ry_int == int(year):
                score += 1
            cands.append((score, r))
        if not cands:
            return None
        cands.sort(key=lambda c: -c[0])
        best = cands[0][1]
        return str(best.get("id")) if best.get("id") else None

    for q in [t for t in (title, original_title) if t]:
        try:
            hit = _pick(_query(q), q)
        except (httpx.HTTPError, ValueError):
            return None
        if hit:
            return hit
    return None


def douban_url_for(raw: dict, title: str) -> str:
    pids = raw.get("provider_ids") or {}
    if pids.get("douban"):
        return f"https://movie.douban.com/subject/{pids['douban']}/"
    q = pids.get("imdb") or " ".join(str(x) for x in (title, raw.get("year")) if x)
    return f"https://www.douban.com/search?cat=1002&q={quote(q)}"


def douban_probe() -> bool:
    try:
        with httpx.Client(timeout=15, headers=_DOUBAN_HEADERS) as client:
            resp = client.get(_DOUBAN_SUGGEST, params={"q": "霸王别姬"})
            resp.raise_for_status()
            data = resp.json()
            return isinstance(data, list) and len(data) > 0
    except (httpx.HTTPError, ValueError):
        return False


# ─── 海报作为自有副本收编进 Assets（D5, D34） ─────────────────────────────────

def poster_source_url(poster: dict, conn: dict | None = None) -> str:
    if poster.get("emby_item_id"):
        return f"emby://poster/{poster['emby_item_id']}"
    if poster.get("tmdb_path"):
        return f"{TMDB_IMAGE_BASE}/w342{poster['tmdb_path']}"
    return ""


def fetch_poster_bytes(content_id: str, poster: dict, conn: dict | None) -> tuple[bytes, str] | None:
    emby_item = poster.get("emby_item_id")
    if emby_item and conn:
        try:
            with httpx.Client(timeout=15) as client:
                resp = client.get(
                    f"{conn['base_url']}/emby/Items/{emby_item}/Images/Primary",
                    params={"maxWidth": 400, "quality": 85},
                    headers={"X-Emby-Token": conn["api_key"]},
                )
            if resp.status_code == 200 and resp.content:
                return resp.content, resp.headers.get("content-type", "image/jpeg")
        except httpx.HTTPError as e:
            logger.warning(f"Emby poster fetch failed for {content_id}: {e}")

    tmdb_path = poster.get("tmdb_path")
    if tmdb_path:
        try:
            with httpx.Client(timeout=15, follow_redirects=True) as client:
                resp = client.get(f"{TMDB_IMAGE_BASE}/w342{tmdb_path}")
            if resp.status_code == 200 and resp.content:
                return resp.content, resp.headers.get("content-type", "image/jpeg")
        except httpx.HTTPError as e:
            logger.warning(f"TMDb poster fetch failed for {content_id}: {e}")
    return None


def ensure_poster_asset(db: Session, content_id: str, poster: dict, conn: dict | None) -> Asset | None:
    """确保影片海报落地在 `assets(role='poster', state='landed')`；已有同源落地资源则直接复用"""
    src_url = poster_source_url(poster, conn)
    if not src_url:
        return None
    existing = (
        db.query(Asset)
        .filter(Asset.content_id == content_id, Asset.role == "poster")
        .first()
    )
    if existing and existing.state == "landed" and existing.source_url == src_url:
        return existing

    fetched = fetch_poster_bytes(content_id, poster, conn)
    if not fetched:
        return existing if (existing and existing.state == "landed") else None

    raw_bytes, mime = fetched
    if existing:
        existing.source_url = src_url
        from app.services.blob_store import land_asset_bytes
        return land_asset_bytes(
            db, existing, raw_bytes, mime=mime, filename=f"{content_id}-poster.jpg"
        )
    return create_landed_asset(
        db,
        content_id,
        role="poster",
        raw_bytes=raw_bytes,
        source_url=src_url,
        mime=mime,
        filename=f"{content_id}-poster.jpg",
    )


# ─── Upsert 与原件差异事件派生（D19, D22） ────────────────────────────────────

_META_FIELDS = (
    "kind",
    "year",
    "release_date",
    "original_title",
    "overview",
    "genres",
    "directors",
    "cast",
    "countries",
    "runtime_min",
    "community_rating",
    "official_rating",
)

_COUNTRY_NAME_TO_ISO = {
    "united states of america": "US", "united states": "US", "usa": "US",
    "united kingdom": "GB", "uk": "GB", "china": "CN", "hong kong": "HK", "taiwan": "TW",
    "macao": "MO", "japan": "JP", "south korea": "KR", "korea": "KR", "north korea": "KP",
    "india": "IN", "thailand": "TH", "singapore": "SG", "malaysia": "MY", "vietnam": "VN",
    "indonesia": "ID", "philippines": "PH", "iran": "IR", "israel": "IL", "turkey": "TR",
    "france": "FR", "germany": "DE", "italy": "IT", "spain": "ES", "portugal": "PT",
    "netherlands": "NL", "belgium": "BE", "switzerland": "CH", "austria": "AT", "ireland": "IE",
    "sweden": "SE", "norway": "NO", "denmark": "DK", "finland": "FI", "iceland": "IS",
    "poland": "PL", "czech republic": "CZ", "hungary": "HU", "greece": "GR", "romania": "RO",
    "russia": "RU", "soviet union": "SU", "ukraine": "UA",
    "canada": "CA", "mexico": "MX", "brazil": "BR", "argentina": "AR", "chile": "CL",
    "australia": "AU", "new zealand": "NZ", "south africa": "ZA",
}


def normalize_countries(values: list[str] | None) -> list[str]:
    out: list[str] = []
    for v in values or []:
        v = (v or "").strip()
        if not v:
            continue
        code = v.upper() if len(v) == 2 else _COUNTRY_NAME_TO_ISO.get(v.lower(), v)
        if code not in out:
            out.append(code)
    return out


def _find_film(db: Session, external_id: str, emby_item_ids: list[str] | None = None) -> ContentItem | None:
    base = db.query(ContentItem).filter(IS_FILM)
    content = base.filter(ContentItem.external_id == external_id).first()
    if content or not emby_item_ids:
        return content
    conds = [ContentItem.raw_data["emby"]["item_ids"].contains([iid]) for iid in emby_item_ids]
    return base.filter(or_(*conds)).first()


def _parse_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).replace(tzinfo=None)
    except ValueError:
        return None


def _ignoring_sync_stamp(raw: dict) -> dict:
    emby = raw.get("emby")
    if not isinstance(emby, dict) or "last_synced_at" not in emby:
        return raw
    return {**raw, "emby": {k: v for k, v in emby.items() if k != "last_synced_at"}}


def _derive_emby_events(
    db: Session,
    content: ContentItem,
    old_emby: dict | None,
    new_emby: dict,
    *,
    capture_id: str | None,
    has_prior_capture: bool,
) -> int:
    """按相邻原件快照差异派生 Emby 事件与观测（D19, D22）。返回是否触发了自动看过标记(0/1)"""
    autofilled = 0
    origin = "sync:emby"

    # 1. 相邻原件差异派生 played 事件（历史播放不回填，仅在已有前序快照后捕获增量变化）
    if has_prior_capture:
        old_count = int((old_emby or {}).get("play_count") or 0)
        new_count = int(new_emby.get("play_count") or 0)
        old_last = (old_emby or {}).get("last_played_at")
        new_last = new_emby.get("last_played_at")
        old_eps = set((old_emby or {}).get("played_episode_codes") or [])
        new_eps = set(new_emby.get("played_episode_codes") or [])
        newly_played_eps = sorted(new_eps - old_eps)

        played_dt = _parse_dt(new_last) or utcnow()
        if newly_played_eps:
            for ep_code in newly_played_eps:
                append_event(
                    db,
                    content.id,
                    "played",
                    origin=origin,
                    at=played_dt,
                    precision="exact",
                    location=ep_code,
                    external_id=f"emby:ep:{ep_code}:{new_last or new_count}",
                    capture_id=capture_id,
                )
        elif new_count > old_count or (new_last and new_last != old_last):
            append_event(
                db,
                content.id,
                "played",
                origin=origin,
                at=played_dt,
                precision="exact",
                external_id=f"emby:play:{new_last or new_count}",
                capture_id=capture_id,
            )

    # 2. played 变为 true -> set:status=watched（sync 级，不覆盖手动/分身表态；永不自动生成 watched 事件，D19）
    if new_emby.get("played"):
        ev = set_attitude(
            db,
            content,
            "status",
            "watched",
            origin=origin,
            capture_id=capture_id,
            at=_parse_dt(new_emby.get("last_played_at")) or utcnow(),
        )
        if ev is not None:
            autofilled = 1

    # 3. is_favorite 同步表态（sync 级，不触发晋升，D22）
    if "is_favorite" in new_emby:
        set_attitude(
            db,
            content,
            "favorite",
            bool(new_emby.get("is_favorite")),
            origin=origin,
            capture_id=capture_id,
        )

    # 4. 进度与集数写入观测字段
    prog = new_emby.get("progress")
    ep_total = new_emby.get("episodes_total")
    ep_played = new_emby.get("episodes_played")
    if prog or ep_total is not None or ep_played is not None:
        extra_patch = {}
        if ep_total is not None:
            extra_patch["episodes_total"] = ep_total
        if ep_played is not None:
            extra_patch["episodes_played"] = ep_played
        update_observation(
            db,
            content.id,
            progress=float(prog or 0.0),
            extra_patch=extra_patch or None,
        )

    return autofilled


def upsert_films(
    db: Session,
    source: SourceConfig,
    films: list[dict],
    *,
    capture_id: str | None = None,
    has_prior_capture: bool = False,
) -> dict:
    stats = {
        "new_films": 0,
        "updated_films": 0,
        "changed_films": 0,
        "autofilled": 0,
        "content_ids": [],
    }
    emby_conn = get_emby_connection(db)

    for film in films:
        external_id = film.get("external_id")
        if not external_id or not film.get("title"):
            continue
        emby_block = film.get("emby")
        emby_item_ids = (emby_block or {}).get("item_ids") or []

        content = _find_film(db, external_id, emby_item_ids)
        is_new = content is None
        if is_new:
            content = ContentItem(
                kind=ContentKind.FILM.value,
                id=uuid.uuid4().hex,
                source_id=source.id,
                capture_id=capture_id,
                external_id=external_id,
                title=film["title"],
                pipeline_status=PipelineItemStatus.READY.value,
                raw_data={},
            )
            db.add(content)
            stats["new_films"] += 1
        else:
            stats["updated_films"] += 1
            if content.external_id != external_id and external_id.startswith("tmdb:"):
                content.external_id = external_id
            content.title = film["title"] or content.title
            if capture_id:
                content.capture_id = capture_id

        old_raw = content.raw_data if isinstance(content.raw_data, dict) else {}
        old_emby = old_raw.get("emby") if isinstance(old_raw.get("emby"), dict) else None
        raw = dict(old_raw)

        for key in _META_FIELDS:
            value = film.get(key)
            if key == "countries":
                value = normalize_countries(value)
            if value is not None and value != [] and value != "":
                raw[key] = value

        if film.get("provider_ids"):
            merged = dict(raw.get("provider_ids") or {})
            merged.update({k: v for k, v in film["provider_ids"].items() if v})
            raw["provider_ids"] = merged

        poster_dict = dict(raw.get("poster") or {})
        if film.get("poster"):
            poster_dict.update({k: v for k, v in film["poster"].items() if v})
            raw["poster"] = poster_dict

        if emby_block is not None:
            raw["emby"] = emby_block

        src = film.get("source") or "manual"
        sources = list(raw.get("sources") or [])
        if src not in sources:
            sources.append(src)
        raw["sources"] = sources
        raw.setdefault("source", src)
        if src == "emby":
            raw["source"] = "emby"

        if is_new or _ignoring_sync_stamp(raw) != _ignoring_sync_stamp(old_raw) or db.is_modified(content):
            content.raw_data = raw
            content.updated_at = utcnow()
            if not is_new:
                stats["changed_films"] += 1

        directors = raw.get("directors") or []
        content.author = " / ".join(directors[:3]) if directors else content.author
        tmdb_id = (raw.get("provider_ids") or {}).get("tmdb")
        if tmdb_id:
            slug = "movie" if raw.get("kind") == "movie" else "tv"
            content.url = f"https://www.themoviedb.org/{slug}/{tmdb_id}"
        elif emby_item_ids:
            content.url = f"emby://item/{emby_item_ids[0]}"

        if raw.get("release_date"):
            content.published_at = _parse_dt(raw["release_date"])
        elif raw.get("year") and not content.published_at:
            content.published_at = datetime(int(raw["year"]), 1, 1)

        db.flush()

        # 落地海报进 assets
        if poster_dict:
            ensure_poster_asset(db, content.id, poster_dict, emby_conn)

        # Emby 原件差异派生事件与状态
        if emby_block is not None:
            stats["autofilled"] += _derive_emby_events(
                db,
                content,
                old_emby,
                emby_block,
                capture_id=capture_id,
                has_prior_capture=has_prior_capture,
            )

        stats["content_ids"].append(content.id)

    source.last_collected_at = utcnow()
    db.commit()
    return stats


def mark_missing_from_emby(db: Session, seen_content_ids: list[str]) -> int:
    query = (
        db.query(ContentItem)
        .filter(IS_FILM)
        .filter(ContentItem.raw_data["emby"]["in_library"].astext == "true")
    )
    if seen_content_ids:
        query = query.filter(~ContentItem.id.in_(seen_content_ids))
    count = 0
    for content in query.all():
        raw = dict(content.raw_data)
        emby = dict(raw.get("emby") or {})
        emby["in_library"] = False
        raw["emby"] = emby
        content.raw_data = raw
        content.updated_at = utcnow()
        count += 1
    if count:
        db.commit()
    return count


def resolve_or_create_film(
    db: Session,
    *,
    tmdb_id: str | None = None,
    kind: str | None = None,
    content_id: str | None = None,
    title: str | None = None,
    year: int | None = None,
) -> tuple[ContentItem | None, str | None]:
    if content_id:
        content = db.get(ContentItem, content_id)
        return (content, None) if content else (None, f"content_id 不存在: {content_id}")

    api_key = get_tmdb_api_key(db)
    if tmdb_id:
        kind = kind if kind in KINDS else "movie"
        existing = _find_film(db, tmdb_external_id(kind, tmdb_id))
        if existing:
            return existing, None
        film: dict | None = None
        if api_key:
            try:
                film = tmdb_details(api_key, kind, tmdb_id)
            except Exception as e:
                logger.warning(f"TMDb details failed for {kind}/{tmdb_id}: {e}")
        if film is None:
            if not title:
                return None, "TMDb 不可用且未提供片名，无法创建"
            film = {
                "external_id": tmdb_external_id(kind, tmdb_id),
                "kind": kind,
                "title": title,
                "year": year,
                "provider_ids": {"tmdb": str(tmdb_id)},
                "source": "manual",
            }
        source = get_or_create_film_source(db, SourceType.USER_FILM.value)
        stats = upsert_films(db, source, [film])
        return db.get(ContentItem, stats["content_ids"][0]), None

    if title:
        q = db.query(ContentItem).filter(IS_FILM, ContentItem.title.ilike(title.strip()))
        if year:
            q = q.filter(ContentItem.raw_data["year"].astext == str(year))
        existing = q.first()
        if existing:
            return existing, None
        if api_key:
            try:
                hits = tmdb_search(api_key, title, year, limit=1)
                if hits:
                    return resolve_or_create_film(
                        db, tmdb_id=hits[0]["tmdb_id"], kind=hits[0]["kind"], title=title, year=year
                    )
            except Exception as e:
                logger.warning(f"TMDb search failed for {title!r}: {e}")
        kind = kind if kind in KINDS else "movie"
        film = {
            "external_id": manual_external_id(title, year),
            "kind": kind,
            "title": title.strip(),
            "year": year,
            "source": "manual",
        }
        source = get_or_create_film_source(db, SourceType.USER_FILM.value)
        stats = upsert_films(db, source, [film])
        return db.get(ContentItem, stats["content_ids"][0]), None

    return None, "需要 content_id、tmdb_id 或 title 之一"


# ─── 观影标记与观看记录（基于 item_events / item_states，FL §2.5, D15） ──────────

def release_watched_at(content: ContentItem | None) -> tuple[datetime, str] | None:
    if content is None:
        return None
    raw = content.raw_data if isinstance(content.raw_data, dict) else {}
    rel = raw.get("release_date")
    if rel:
        try:
            d = date.fromisoformat(str(rel)[:10])
            return datetime(d.year, d.month, d.day), "release"
        except ValueError:
            pass
    if raw.get("year"):
        return datetime(int(raw["year"]), 1, 1), "release"
    return None


def parse_watched_at(value: str) -> tuple[datetime, str] | None:
    v = value.strip()
    try:
        if len(v) == 4 and v.isdigit():
            return datetime(int(v), 1, 1), "year"
        if len(v) == 7 and v[4] == "-":
            return datetime(int(v[:4]), int(v[5:7]), 1), "month"
        d = date.fromisoformat(v[:10])
        return datetime(d.year, d.month, d.day), "day"
    except ValueError:
        return None


def _date_label(at: datetime | None, precision: str | None) -> str:
    if not at:
        return "时间不详"
    p = precision or "day"
    if p == "release":
        return f"≈{at.year}（上映）"
    if p == "year":
        return str(at.year)
    if p == "month":
        return at.strftime("%Y-%m")
    return at.date().isoformat()


def parse_watch_event_fields(
    data: dict,
    content: ContentItem,
    *,
    existing: EffectiveEvent | None = None,
) -> tuple[dict, list[str]]:
    errors: list[str] = []
    at = existing.at if existing else None
    precision = existing.precision if existing else None
    note = existing.note if existing else None
    meta = dict(existing.meta) if existing else {}

    if "my_rating" in data or "rating" in data:
        raw_rating = data.get("my_rating") if "my_rating" in data else data.get("rating")
        if raw_rating is not None and not (1 <= int(raw_rating) <= 10):
            errors.append("my_rating 需在 1~10")
        else:
            meta["rating"] = int(raw_rating) if raw_rating is not None else None

    if "watched_at" in data:
        val = data["watched_at"]
        if val == "release":
            approx = release_watched_at(content)
            at, precision = approx if approx else (None, None)
        elif val in (None, ""):
            at, precision = None, None
        else:
            parsed = parse_watched_at(str(val))
            if not parsed:
                errors.append(f"watched_at 格式错误: {val}（支持 YYYY / YYYY-MM / YYYY-MM-DD / release）")
            else:
                at, precision = parsed

    if "comment" in data or "note" in data:
        raw_note = data.get("note") if "note" in data else data.get("comment")
        note = (str(raw_note).strip() or None) if raw_note is not None else None

    return {"at": at, "precision": precision, "note": note, "meta": meta}, errors


def apply_film_mark(
    db: Session,
    content: ContentItem,
    data: dict,
    *,
    origin: str = "manual",
) -> list[str]:
    """统一写入影片表态（status/tags）与观看事件（watched），返回错误列表"""
    errors: list[str] = []
    status_val = data.get("status")
    if status_val is not None:
        if status_val not in WATCH_STATUSES:
            return [f"status 非法: {status_val}，可选 {list(WATCH_STATUSES)}"]

    log_keys = ("my_rating", "rating", "watched_at", "comment", "note")
    has_log_fields = any(k in data for k in log_keys) or bool(data.get("rewatch"))

    events = db.query(ItemEvent).filter(ItemEvent.content_id == content.id).all()
    watched_list = sorted_watched_events(events)

    if has_log_fields:
        if data.get("rewatch") or not watched_list:
            # 主动再记一次默认当天（day）；首次点打分/无日期默认时间不详
            default_data = dict(data)
            if data.get("rewatch") and "watched_at" not in default_data:
                default_data["watched_at"] = utcnow().date().isoformat()
            parsed_fields, log_errors = parse_watch_event_fields(default_data, content)
            if log_errors:
                return log_errors
            append_event(
                db,
                content.id,
                "watched",
                origin=origin,
                at=parsed_fields["at"],
                precision=parsed_fields["precision"],
                note=parsed_fields["note"],
                meta=parsed_fields["meta"],
            )
            watched_list = sorted_watched_events(
                db.query(ItemEvent).filter(ItemEvent.content_id == content.id).all()
            )
        else:
            latest = watched_list[0]
            parsed_fields, log_errors = parse_watch_event_fields(data, content, existing=latest)
            if log_errors:
                return log_errors
            amend_event(
                db,
                latest.id,
                origin=origin,
                at=parsed_fields["at"],
                precision=parsed_fields["precision"],
                note=parsed_fields["note"],
                meta={
                    **parsed_fields["meta"],
                    "at": parsed_fields["at"].isoformat() if parsed_fields["at"] else None,
                    "precision": parsed_fields["precision"],
                    "note": parsed_fields["note"],
                },
            )

    if status_val is not None:
        set_attitude(db, content, "status", status_val, origin=origin)
    elif (data.get("my_rating") is not None or data.get("rating") is not None):
        # FL §2.5: 给非看过状态的片打分蕴含看过
        state = db.get(ItemState, content.id)
        if not state or state.status != "watched":
            set_attitude(db, content, "status", "watched", origin=origin)
            status_val = "watched"

    if "tags" in data and data["tags"] is not None:
        clean_tags = [str(t).strip() for t in data["tags"] if str(t).strip()]
        set_attitude(db, content, "tags", clean_tags, origin=origin)

    # FL §2.5: 手动标「看过」必有至少一条 watched 事件（时间不详）
    state = db.get(ItemState, content.id)
    if (status_val == "watched" or (state and state.status == "watched")) and origin == "manual":
        cur_watched = sorted_watched_events(
            db.query(ItemEvent).filter(ItemEvent.content_id == content.id).all()
        )
        if not cur_watched:
            append_event(db, content.id, "watched", origin=origin, meta={})

    return errors


def serialize_watched_event(ev: EffectiveEvent) -> dict:
    rating = ev.meta.get("rating")
    return {
        "id": ev.id,
        "watched_at": ev.at.date().isoformat() if ev.at else None,
        "watched_precision": ev.precision,
        "watched_label": _date_label(ev.at, ev.precision),
        "my_rating": int(rating) if rating is not None else None,
        "note": ev.note,
        "origin": ev.origin,
        "created_at": ev.created_at.isoformat() if ev.created_at else None,
        "updated_at": ev.updated_at.isoformat() if ev.updated_at else None,
    }


def serialize_film(
    content: ContentItem,
    *,
    state: ItemState | None = None,
    events: list[ItemEvent] | None = None,
    poster_asset_id: str | None = None,
    brief: bool = False,
    emby_conn: dict | None = None,
) -> dict:
    raw = content.raw_data if isinstance(content.raw_data, dict) else {}
    emby = raw.get("emby") or None
    parsed = parse_external_id(content.external_id)
    watched_events = sorted_watched_events(events or [])
    latest = watched_events[0] if watched_events else None
    rated_ev = next((e for e in watched_events if e.meta.get("rating") is not None), None)
    my_rating = int(rated_ev.meta["rating"]) if rated_ev else None

    eff_status = (state.status if state and state.status else None) or "unmarked"
    watched_lbl = _date_label(latest.at, latest.precision) if eff_status == "watched" and latest else (
        "时间不详" if eff_status == "watched" else None
    )

    data: dict[str, Any] = {
        "id": content.id,
        "content_id": content.id,
        "external_id": content.external_id,
        "tmdb_id": (raw.get("provider_ids") or {}).get("tmdb")
        or (parsed["id"] if parsed["scheme"] == "tmdb" else None),
        "title": content.title,
        "original_title": raw.get("original_title"),
        "kind": raw.get("kind") or parsed.get("kind") or "movie",
        "item_kind": content.kind,
        "year": raw.get("year"),
        "genres": raw.get("genres") or [],
        "directors": raw.get("directors") or [],
        "countries": raw.get("countries") or [],
        "runtime_min": raw.get("runtime_min"),
        "community_rating": raw.get("community_rating"),
        "poster_url": f"/api/assets/{poster_asset_id}" if poster_asset_id else None,
        "douban_url": douban_url_for(raw, content.title),
        "douban_id": (raw.get("provider_ids") or {}).get("douban"),
        "sources": raw.get("sources") or ([raw["source"]] if raw.get("source") else []),
        "in_emby": bool(emby and emby.get("in_library")),
        "emby_url": emby_item_url(emby_conn, (emby.get("item_ids") or [None])[0])
        if emby and emby.get("in_library")
        else None,
        "emby": None
        if emby is None
        else {
            "in_library": bool(emby.get("in_library")),
            "played": bool(emby.get("played")),
            "play_count": emby.get("play_count") or 0,
            "progress": state.progress if (state and state.progress is not None) else (emby.get("progress") or 0),
            "last_played_at": emby.get("last_played_at"),
            "is_favorite": bool(emby.get("is_favorite")),
            "episodes_total": emby.get("episodes_total"),
            "episodes_played": emby.get("episodes_played"),
            "date_created": emby.get("date_created"),
            "last_synced_at": emby.get("last_synced_at"),
        },
        "record": {
            "status": eff_status,
            "my_rating": my_rating,
            "watched_at": latest.at.date().isoformat() if (latest and latest.at) else None,
            "watched_precision": latest.precision if latest else None,
            "watched_label": watched_lbl,
            "tags": list(state.tags or []) if state else [],
            "comment": latest.note if latest else None,
            "log_count": len(watched_events),
            "updated_at": state.marked_at.isoformat()
            if (state and state.marked_at)
            else (content.updated_at.isoformat() if content.updated_at else None),
        },
        "is_favorited": bool(state and state.favorited_at is not None),
        "favorited_at": state.favorited_at.isoformat() if (state and state.favorited_at) else None,
        "metadata_state": enrichment_state(raw, False),
        "created_at": content.created_at.isoformat() if content.created_at else None,
        "updated_at": content.updated_at.isoformat() if content.updated_at else None,
    }
    if not brief:
        data.update(
            {
                "overview": raw.get("overview"),
                "cast": raw.get("cast") or [],
                "release_date": raw.get("release_date"),
                "official_rating": raw.get("official_rating"),
                "provider_ids": raw.get("provider_ids") or {},
                "url": content.url,
            }
        )
        data["record"]["logs"] = [serialize_watched_event(e) for e in watched_events]
    return data
