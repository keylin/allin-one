"""Songloft 曲库同步 Fetcher（D43）—— 只读 REST，保存原始载荷至 captures 并按差异派生条目。

与 EmbyFetcher 同构：全量拉取 + upsert 无变化不写库 + 缺席置 in_library=false 不删除。
API 面（2026-12-19 实测）：
  POST /api/v1/auth/login {username,password} → {access_token}
  GET  /api/v1/songs?limit&offset            → {songs,total}（含 type=local/radio）
  GET  /api/v1/playlists?limit&offset        → {playlists,total}
  GET  /api/v1/playlists/{id}/songs?limit    → 歌单成员
  GET  /api/v1/play-history?context_type&context_key → {items:[{song,played_at,play_count}],total}
  GET  /api/v1/songs/{id}/cover?v=<hash>     → 封面字节

play_count 语义警示：miot 跳过不写 play_history；web 起始记、miot 完成记。
聚合事实只进 raw_data.songloft，不写 played 事件（逐次事件来自行为提取服务，D45）。
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlparse

import httpx
from sqlalchemy.orm import Session

from app.core.time import utcnow
from app.models.content import Asset, ContentItem, ItemEvent
from app.models.kinds import ContentKind, is_high_priority_origin
from app.services.blob_store import land_asset_bytes, record_capture, register_referenced_asset
from app.services.item_events import append_event, resolve_effective_events, retract_event
from app.services.music_library import mark_missing_music, upsert_music
from app.services.sync.base import BaseSyncFetcher, SyncProgress, SyncResult

logger = logging.getLogger(__name__)

_PAGE = 200
_CTX_CONCURRENCY = 8
ORIGIN = "sync:songloft"


def _to_naive_utc_iso(ts: str | None) -> str | None:
    """Songloft 返回 +08:00 ISO → naive UTC ISO（全项目时间戳约定）"""
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return None


class SongloftClient:
    def __init__(self, base_url: str, username: str, password: str):
        self.root = base_url.rstrip("/")
        self.base = self.root + "/api/v1"
        self.username = username
        self.password = password
        self.token: str | None = None
        self._client = httpx.AsyncClient(timeout=30)

    async def login(self):
        r = await self._client.post(f"{self.base}/auth/login",
                                    json={"username": self.username, "password": self.password})
        r.raise_for_status()
        self.token = r.json().get("access_token")
        if not self.token:
            raise RuntimeError("Songloft 登录未返回 access_token")

    async def get(self, path: str, params: dict | None = None) -> dict:
        r = await self._client.get(f"{self.base}{path}", params=params,
                                   headers={"Authorization": f"Bearer {self.token}"})
        r.raise_for_status()
        return r.json()

    async def get_bytes(self, path: str) -> bytes:
        # cover_url 等字段已含 /api/v1 前缀，是服务器根相对路径，用 root 拼接
        r = await self._client.get(f"{self.root}{path}",
                                   headers={"Authorization": f"Bearer {self.token}"})
        r.raise_for_status()
        return r.content

    async def close(self):
        await self._client.aclose()


class SongloftFetcher(BaseSyncFetcher):
    async def validate_credential(self, credential_data: str) -> tuple[bool, str]:
        try:
            cred = json.loads(credential_data)
        except (json.JSONDecodeError, TypeError):
            return False, "missing_fields"
        if not cred.get("username") or not cred.get("password"):
            return False, "missing_fields"
        return True, ""

    async def fetch_and_sync(self, db: Session, source, credential_data: str,
                             options: dict, on_progress=None) -> SyncResult:
        cred_obj = source.credential
        extra = cred_obj.extra_info if cred_obj and isinstance(cred_obj.extra_info, dict) else {}
        base_url = (extra.get("base_url") or "").rstrip("/")
        if not base_url:
            return SyncResult(success=False, error="凭证缺少 base_url，请在平台凭证里保存 Songloft 凭证（extra_info.base_url）")
        try:
            cred = json.loads(credential_data)
        except (json.JSONDecodeError, TypeError):
            return SyncResult(success=False, error="凭证格式错误：应为 {username, password} JSON")

        client = SongloftClient(base_url, cred["username"], cred["password"])
        try:
            if on_progress:
                await on_progress(SyncProgress(phase="fetching", message="正在连接 Songloft..."))
            await client.login()

            # 1. 全量曲目（过滤电台：流不是收藏，D43）
            songs, offset = [], 0
            while True:
                page = await client.get("/songs", {"limit": _PAGE, "offset": offset})
                batch = page.get("songs") or []
                songs.extend(batch)
                offset += len(batch)
                if not batch or offset >= (page.get("total") or 0):
                    break
            local = [s for s in songs if s.get("type") == "local"]

            # 2. 歌单（上下文枚举 + 收藏投影）
            playlists, offset = [], 0
            while True:
                page = await client.get("/playlists", {"limit": 500, "offset": offset})
                batch = page.get("playlists") or []
                playlists.extend(batch)
                offset += len(batch)
                if not batch or offset >= (page.get("total") or 0):
                    break

            if on_progress:
                await on_progress(SyncProgress(phase="fetching",
                                               message=f"拉取播放事实（{len(local)} 首 / {len(playlists)} 歌单）...",
                                               current=0, total=len(local)))

            # 3. play-history 按上下文遍历（歌单 + 艺人 + 专辑；已删上下文的历史无法枚举，已知边界）
            contexts: list[tuple[str, str, str | None]] = [
                ("playlist", str(p["id"]), p.get("name")) for p in playlists
            ]
            artists = sorted({s.get("artist") for s in local if s.get("artist")})
            albums = sorted({s.get("album") for s in local if s.get("album")})
            contexts += [("artist", a, None) for a in artists]
            contexts += [("album", a, None) for a in albums]

            sem = asyncio.Semaphore(_CTX_CONCURRENCY)
            history_raw: dict[str, list] = {}

            async def fetch_ctx(ctx_type: str, key: str, name: str | None):
                async with sem:
                    try:
                        d = await client.get("/play-history",
                                             {"context_type": ctx_type, "context_key": key})
                        items = d.get("items") or []
                        if items:
                            history_raw[f"{ctx_type}:{key}"] = items
                        return ctx_type, key, name, items
                    except httpx.HTTPError as e:
                        logger.warning(f"[songloft] play-history {ctx_type}:{key} 失败: {e}")
                        return ctx_type, key, name, []

            results = await asyncio.gather(*(fetch_ctx(*c) for c in contexts))

            # 按歌曲聚合上下文明细（跨上下文不 sum——会重复计数，D43）
            facts: dict[int, dict] = {}
            for ctx_type, key, name, items in results:
                for it in items:
                    sid = (it.get("song") or {}).get("id")
                    if sid is None:
                        continue
                    f = facts.setdefault(sid, {"contexts": [], "last_played_at": None})
                    played_at = _to_naive_utc_iso(it.get("played_at"))
                    f["contexts"].append({
                        "type": ctx_type, "key": key, "name": name,
                        "play_count": it.get("play_count") or 0, "played_at": played_at,
                    })
                    if played_at and (f["last_played_at"] is None or played_at > f["last_played_at"]):
                        f["last_played_at"] = played_at

            # 4. 原件进 captures（剔除动态时间戳保证内容未变时哈希恒定）
            synced_at = utcnow().isoformat()
            capture, _ = record_capture(db, source.id, {
                "songs": songs, "playlists": playlists, "play_history": history_raw,
            })
            db.commit()

            # 5. 归一化 + upsert
            tracks = [self._normalize(s, facts.get(s["id"]), synced_at) for s in local]
            if on_progress:
                await on_progress(SyncProgress(phase="syncing", message=f"写入曲目 ({len(tracks)})...",
                                               current=0, total=len(tracks)))
            stats = upsert_music(db, source, tracks, capture_id=capture.id)
            seen = {t["external_id"] for t in tracks}
            removed = mark_missing_music(db, source, seen)

            # 6. 封面落地（专辑级代表拉取 + 字节共享 blob，D43 §2.6）
            covers_landed = await self._land_covers(db, client, source, local, on_progress)

            # 7. 收藏歌单 → set:favorite 投影（manual 永不被覆盖，投影优先级现成）
            favs_synced = await self._sync_favorites(db, client, source, playlists)

            if on_progress:
                await on_progress(SyncProgress(phase="done", message="Songloft 同步完成",
                                               current=len(tracks), total=len(tracks)))
            return SyncResult(success=True, stats={
                **{k: stats[k] for k in ("new_tracks", "updated_tracks", "changed_tracks")},
                "removed_from_library": removed,
                "covers_landed": covers_landed,
                "favorites_synced": favs_synced,
                "contexts_queried": len(contexts),
            })
        except httpx.HTTPStatusError as e:
            if e.response.status_code in (401, 403):
                return SyncResult(success=False, error="Songloft 凭证无效或已失效（登录被拒）")
            return SyncResult(success=False, error=f"Songloft API 请求失败: {e}")
        except Exception as e:
            logger.exception("[songloft] 同步失败")
            return SyncResult(success=False, error=f"Songloft 同步失败: {e}")
        finally:
            await client.close()

    @staticmethod
    def _normalize(s: dict, facts: dict | None, synced_at: str) -> dict:
        sid = s["id"]
        return {
            "external_id": f"songloft:{sid}",
            "title": s.get("title") or f"song {sid}",
            "artist": s.get("artist"),
            "album": s.get("album"),
            "year": s.get("year") or None,
            "genre": s.get("genre"),
            "duration": s.get("duration"),
            "track": s.get("track"),
            "disc": s.get("disc"),
            "format": s.get("format"),
            "file_path": s.get("file_path"),
            "isrc": s.get("isrc"),
            "cover_url": s.get("cover_url"),
            "songloft": {
                "song_id": sid,
                "in_library": True,
                "contexts": (facts or {}).get("contexts") or [],
                "last_played_at": (facts or {}).get("last_played_at"),
                "last_synced_at": synced_at,
            },
        }

    @staticmethod
    def _cover_group_key(s: dict) -> tuple:
        """优先按 cover_url 的 ?v=<hash> 版本哈希归并（同封面只拉一次，避免无专辑单曲/多版本封面串图）。"""
        cu = s.get("cover_url") or ""
        v = parse_qs(urlparse(cu).query).get("v", [None])[0]
        if v:
            return ("v", v)
        if s.get("album"):
            return ("album", s.get("album"), s.get("artist"))
        return ("song", s.get("id"))

    async def _land_covers(self, db: Session, client: SongloftClient, source,
                           local: list[dict], on_progress) -> int:
        """按封面版本哈希（回退专辑+艺人/单曲）分组代表拉取；每曲目一行 assets(role=cover)，字节 force_blob 共享。"""
        items = (
            db.query(ContentItem)
            .filter(ContentItem.kind == ContentKind.MUSIC.value,
                    ContentItem.source_id == source.id)
            .all()
        )
        by_ext = {it.external_id: it for it in items}
        # 已有 cover asset 批量查询（避免逐条查）
        existing = {
            a.content_id: a
            for a in db.query(Asset).filter(
                Asset.content_id.in_([it.id for it in items]), Asset.role == "cover"
            ).all()
        } if items else {}

        groups: dict[tuple, list[dict]] = {}
        for s in local:
            if not s.get("cover_url"):
                continue
            groups.setdefault(self._cover_group_key(s), []).append(s)

        landed = 0
        for gkey, members in groups.items():
            # 组内全部已落地且 source_url 未变 → 跳过拉取
            need = []
            for s in members:
                it = by_ext.get(f"songloft:{s['id']}")
                if not it:
                    continue
                a = existing.get(it.id)
                if a and a.state == "landed" and a.source_url == s["cover_url"]:
                    continue
                need.append((s, it))
            if not need:
                continue
            rep = need[0][0]
            try:
                data = await client.get_bytes(rep["cover_url"])
            except httpx.HTTPError as e:
                logger.warning(f"[songloft] 封面拉取失败 {gkey}: {e}")
                continue
            for s, it in need:
                a = register_referenced_asset(db, it.id, role="cover", source_url=s["cover_url"],
                                              mime="image/jpeg")
                land_asset_bytes(db, a, data, mime="image/jpeg", force_blob=True)
                landed += 1
            db.commit()
        return landed

    async def _sync_favorites(self, db: Session, client: SongloftClient, source,
                              playlists: list[dict]) -> int:
        fav = next((p for p in playlists if p.get("name") == "收藏" and p.get("type") == "normal"), None)
        if not fav:
            return 0
        try:
            d = await client.get(f"/playlists/{fav['id']}/songs", {"limit": 1000, "offset": 0})
        except httpx.HTTPError as e:
            logger.warning(f"[songloft] 收藏歌单拉取失败: {e}")
            return 0
        songs = d.get("songs") or d.get("items") or []
        member_ext = {f"songloft:{s['id']}" for s in songs if s.get("id") is not None}

        items = (
            db.query(ContentItem)
            .filter(ContentItem.kind == ContentKind.MUSIC.value,
                    ContentItem.source_id == source.id)
            .all()
        )
        cids = [it.id for it in items]
        ev_by_cid: dict[str, list[ItemEvent]] = {}
        if cids:
            for ev in (
                db.query(ItemEvent)
                .filter(
                    ItemEvent.content_id.in_(cids),
                    ItemEvent.type.in_(["set:favorite", "amend", "retract"]),
                )
                .all()
            ):
                ev_by_cid.setdefault(ev.content_id, []).append(ev)

        n = 0
        for it in items:
            is_member = it.external_id in member_ext
            eff = [e for e in resolve_effective_events(ev_by_cid.get(it.id, [])) if e.type == "set:favorite"]
            sync_evs = [e for e in eff if e.origin == ORIGIN]
            prior_sync = bool(sync_evs[-1].meta.get("value")) if sync_evs else None

            if prior_sync is None and not is_member:
                continue
            if prior_sync is not None and prior_sync == is_member:
                continue

            append_event(
                db, it.id, "set:favorite", origin=ORIGIN,
                external_id=f"fav:{it.external_id}",
                meta={"value": True if is_member else None},
            )
            # 双向对齐：当 Songloft/音箱侧收藏成员相比上次同步基线确实发生了翻转，
            # 撤销本地旧反向 manual/avatar 收藏事件，使音箱/Songloft 侧的新动作能正常投影生效。
            if prior_sync is not None:
                for hev in eff:
                    if is_high_priority_origin(hev.origin) and bool(hev.meta.get("value")) != is_member:
                        retract_event(db, hev.id, origin=ORIGIN)
            n += 1
        db.commit()
        return n
