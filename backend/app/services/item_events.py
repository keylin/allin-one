"""事件追加、补偿更正与状态投影服务（DM §2, §4.1; D13–D15, D17, D34）

核心不变量:
  1. `item_events` 真正只追加：不原地改写、不物理删除单条事件。
     修改 = 追加 `amend`（`target_id` 指向原事件，`meta` 带新字段/新值）；
     撤销 = 追加 `retract`（`target_id` 指向原事件）。
  2. `item_states` 分两类字段：
     - 表态 (`status`, `rating`, `favorited_at`, `lead_at`, `note`, `tags`, `marked_at`):
       完全由 `set:<field>` 事件投影生成，每次追加事件时在同一事务内重算该条目的投影，也可全库 `rebuild_all_states()` 重建。
     - 观测 (`progress`, `extra`):
       直接记录最新观测值，重建投影时不动观测列。
  3. 投影优先级:
     - 每字段先取未被 `retract` 的最新高优先级事件 (`manual` 或 `avatar:*`)；
     - 两者皆无时才取最新的 `sync:*` 事件（"同步永不覆盖手动"对全部表态字段自动生效）。
     - `rating` 只投影 `manual` / `avatar:*`；`lead` 只允许 `manual` / `avatar:*`。
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

from sqlalchemy.orm import Session

from app.core.time import utcnow
from app.models.content import ContentItem, ItemEvent, ItemState
from app.models.kinds import (
    ALL_EVENT_TYPES,
    ATTITUDE_FIELDS,
    is_high_priority_origin,
    is_valid_origin,
    is_valid_status,
)


@dataclass
class EffectiveEvent:
    """应用过 retract / amend 之后的有效事件视图"""

    id: str
    content_id: str
    type: str
    at: datetime | None
    precision: str | None
    text: str | None
    note: str | None
    location: str | None
    external_id: str | None
    origin: str
    capture_id: str | None
    meta: dict[str, Any]
    created_at: datetime
    updated_at: datetime


def resolve_effective_events(events: list[ItemEvent]) -> list[EffectiveEvent]:
    """按创建时间顺序折叠 `retract` 与 `amend`，返回当前有效的非控制类事件列表"""
    ordered = sorted(events, key=lambda e: (e.created_at or datetime.min, e.id))
    retracted_ids: set[str] = set()
    amends_by_target: dict[str, list[ItemEvent]] = {}

    for ev in ordered:
        if ev.type == "retract" and ev.target_id:
            retracted_ids.add(ev.target_id)
        elif ev.type == "amend" and ev.target_id:
            amends_by_target.setdefault(ev.target_id, []).append(ev)

    effective: list[EffectiveEvent] = []
    for ev in ordered:
        if ev.type in ("amend", "retract"):
            continue
        if ev.id in retracted_ids:
            continue

        at = ev.at
        precision = ev.precision
        text_val = ev.text
        note_val = ev.note
        location = ev.location
        meta = dict(ev.meta) if isinstance(ev.meta, dict) else {}
        updated_at = ev.created_at or utcnow()

        for am in amends_by_target.get(ev.id, []):
            if am.id in retracted_ids:
                continue
            am_meta = am.meta if isinstance(am.meta, dict) else {}
            if am.at is not None or "at" in am_meta:
                at = am.at
            if am.precision is not None or "precision" in am_meta:
                precision = am.precision
            if am.text is not None or "text" in am_meta:
                text_val = am.text
            if am.note is not None or "note" in am_meta:
                note_val = am.note
            if am.location is not None or "location" in am_meta:
                location = am.location
            # 合并新 meta（如 amend watched 的 rating，或 amend set:* 的 value）
            for k, v in am_meta.items():
                if k not in ("at", "precision", "text", "note", "location"):
                    meta[k] = v
            if am.created_at:
                updated_at = am.created_at

        effective.append(
            EffectiveEvent(
                id=ev.id,
                content_id=ev.content_id,
                type=ev.type,
                at=at,
                precision=precision,
                text=text_val,
                note=note_val,
                location=location,
                external_id=ev.external_id,
                origin=ev.origin,
                capture_id=ev.capture_id,
                meta=meta,
                created_at=ev.created_at or utcnow(),
                updated_at=updated_at,
            )
        )
    return effective


def compute_projected_attitude(events: list[ItemEvent]) -> dict[str, Any]:
    """从该条目的全部事件计算表态投影字段字典"""
    eff = resolve_effective_events(events)

    by_field: dict[str, list[EffectiveEvent]] = {f: [] for f in ATTITUDE_FIELDS}
    for ev in eff:
        if ev.type.startswith("set:"):
            field = ev.type[4:]
            if field in by_field:
                by_field[field].append(ev)

    def _pick(field: str, *, allow_sync: bool = True) -> EffectiveEvent | None:
        cands = by_field.get(field, [])
        if not cands:
            return None
        high = [e for e in cands if is_high_priority_origin(e.origin)]
        if high:
            return high[-1]
        if allow_sync:
            low = [e for e in cands if not is_high_priority_origin(e.origin)]
            if low:
                return low[-1]
        return None

    status_ev = _pick("status", allow_sync=True)
    rating_ev = _pick("rating", allow_sync=False)  # D13: state.rating 只存手动/分身评分
    fav_ev = _pick("favorite", allow_sync=True)    # D22: 同步收藏可投影，但不触发晋升
    lead_ev = _pick("lead", allow_sync=False)      # D22: 线索仅限 manual / avatar:*
    note_ev = _pick("note", allow_sync=True)
    tags_ev = _pick("tags", allow_sync=True)

    status_val = None
    if status_ev:
        raw_status = status_ev.meta.get("value")
        status_val = str(raw_status) if raw_status not in (None, "", "unmarked") else (
            "unmarked" if raw_status == "unmarked" else None
        )

    rating_val = None
    if rating_ev and rating_ev.meta.get("value") is not None:
        try:
            rating_val = int(rating_ev.meta["value"])
        except (TypeError, ValueError):
            rating_val = None
    elif rating_ev is None:
        # 影视等将评分挂在单次 watched 事件上的领域，自动投影最近一次有效手动/分身观看的评分
        watched_rated = [
            e
            for e in sorted_watched_events_from_effective(eff)
            if is_high_priority_origin(e.origin) and e.meta.get("rating") is not None
        ]
        if watched_rated:
            try:
                rating_val = int(watched_rated[0].meta["rating"])
            except (TypeError, ValueError):
                rating_val = None

    fav_at = None
    if fav_ev and bool(fav_ev.meta.get("value")):
        fav_at = fav_ev.at or fav_ev.updated_at

    lead_at = None
    if lead_ev and bool(lead_ev.meta.get("value")):
        lead_at = lead_ev.at or lead_ev.updated_at

    note_val = None
    if note_ev:
        v = note_ev.meta.get("value")
        if v is None and note_ev.note:
            v = note_ev.note
        note_val = str(v).strip() or None if v else None

    tags_val: list[str] = []
    if tags_ev and isinstance(tags_ev.meta.get("value"), list):
        tags_val = [str(t).strip() for t in tags_ev.meta["value"] if str(t).strip()]

    chosen = [e for e in (status_ev, rating_ev, fav_ev, lead_ev, note_ev, tags_ev) if e is not None]
    marked_at = max((e.updated_at for e in chosen), default=None)

    return {
        "status": status_val,
        "rating": rating_val,
        "favorited_at": fav_at,
        "lead_at": lead_at,
        "note": note_val,
        "tags": tags_val,
        "marked_at": marked_at,
    }


def project_item_state(db: Session, content_id: str) -> ItemState | None:
    """重算单个条目的表态投影并写入 `item_states`（保留既有观测值；若全空且无观测值则删除空状态行）"""
    events = (
        db.query(ItemEvent)
        .filter(ItemEvent.content_id == content_id)
        .order_by(ItemEvent.created_at.asc(), ItemEvent.id.asc())
        .all()
    )
    proj = compute_projected_attitude(events)
    state = db.get(ItemState, content_id)

    has_attitude = any(
        [
            proj["status"] is not None,
            proj["rating"] is not None,
            proj["favorited_at"] is not None,
            proj["lead_at"] is not None,
            proj["note"] is not None,
            bool(proj["tags"]),
        ]
    )
    has_observation = bool(
        state and (state.progress is not None or (isinstance(state.extra, dict) and state.extra))
    )

    if not has_attitude and not has_observation:
        if state is not None:
            db.delete(state)
            db.flush()
        return None

    if state is None:
        state = ItemState(content_id=content_id, tags=[])
        db.add(state)

    state.status = proj["status"]
    state.rating = proj["rating"]
    state.favorited_at = proj["favorited_at"]
    state.lead_at = proj["lead_at"]
    state.note = proj["note"]
    state.tags = proj["tags"]
    state.marked_at = proj["marked_at"]
    state.updated_at = utcnow()
    db.flush()
    return state


def rebuild_all_states(db: Session) -> dict[str, int]:
    """从 `item_events` 全量重建所有条目的表态投影（D14）"""
    event_cids = {
        cid for (cid,) in db.query(ItemEvent.content_id).distinct().all()
    }
    state_cids = {
        cid for (cid,) in db.query(ItemState.content_id).all()
    }
    all_cids = sorted(event_cids | state_cids)
    updated = 0
    for cid in all_cids:
        project_item_state(db, cid)
        updated += 1
    db.commit()
    return {"rebuilt_items": updated}


# ============ 事件写入原语 ============

def append_event(
    db: Session,
    content_id: str,
    event_type: str,
    *,
    origin: str,
    at: datetime | None = None,
    precision: str | None = None,
    text: str | None = None,
    note: str | None = None,
    location: str | None = None,
    external_id: str | None = None,
    capture_id: str | None = None,
    target_id: str | None = None,
    meta: dict[str, Any] | None = None,
    created_at: datetime | None = None,
) -> ItemEvent:
    """追加一条事件，若涉及表态或更正，同一事务自动刷新 `item_states` 投影"""
    if event_type not in ALL_EVENT_TYPES:
        raise ValueError(f"未知事件类型: {event_type}")
    if not is_valid_origin(origin):
        raise ValueError(f"非法事件 origin: {origin}")

    # 同步事件若带 external_id，执行幂等写入：无变化直接返回原事件，有变化以 amend 追加（D34）
    if external_id and event_type not in ("amend", "retract"):
        existing = (
            db.query(ItemEvent)
            .filter(
                ItemEvent.content_id == content_id,
                ItemEvent.origin == origin,
                ItemEvent.external_id == external_id,
            )
            .first()
        )
        if existing is not None:
            eff_list = resolve_effective_events(
                db.query(ItemEvent).filter(ItemEvent.content_id == content_id).all()
            )
            cur = next((e for e in eff_list if e.id == existing.id), None)
            new_meta = meta or {}
            if (
                cur is not None
                and cur.text == text
                and cur.note == note
                and cur.location == location
                and cur.meta == new_meta
            ):
                return existing
            return amend_event(
                db,
                existing.id,
                origin=origin,
                at=at,
                precision=precision,
                text=text,
                note=note,
                location=location,
                capture_id=capture_id,
                meta=new_meta,
            )

    ev = ItemEvent(
        id=uuid.uuid4().hex,
        content_id=content_id,
        type=event_type,
        at=at,
        precision=precision,
        text=text,
        note=note,
        location=location,
        external_id=external_id,
        origin=origin,
        capture_id=capture_id,
        target_id=target_id,
        meta=meta,
        created_at=created_at or utcnow(),
    )
    db.add(ev)
    db.flush()

    if event_type.startswith("set:") or event_type in ("amend", "retract", "watched"):
        project_item_state(db, content_id)
    return ev


def set_attitude(
    db: Session,
    item: ContentItem,
    field: str,
    value: Any,
    *,
    origin: str = "manual",
    capture_id: str | None = None,
    at: datetime | None = None,
    extra_meta: dict[str, Any] | None = None,
) -> ItemEvent | None:
    """设置表态字段 (`status` / `rating` / `favorite` / `lead` / `note` / `tags`)。

    若在该优先级层当前有效值已经等于目标 `value`，不产生冗余重复事件，返回 None。
    """
    if field not in ATTITUDE_FIELDS:
        raise ValueError(f"非法表态字段: {field}")
    if field == "status" and value is not None and not is_valid_status(item.kind, str(value)):
        raise ValueError(f"kind={item.kind} 不允许状态值: {value}")
    if field in ("lead", "rating") and not is_high_priority_origin(origin):
        raise ValueError(f"{field} 仅允许 manual 或 avatar:* 设置")

    # 检查同优先级层最新事件是否已经是相同值，避免定时同步每 30 分钟刷重复事件
    events = (
        db.query(ItemEvent)
        .filter(ItemEvent.content_id == item.id)
        .order_by(ItemEvent.created_at.asc(), ItemEvent.id.asc())
        .all()
    )
    eff = resolve_effective_events(events)
    same_tier = [
        e
        for e in eff
        if e.type == f"set:{field}"
        and is_high_priority_origin(e.origin) == is_high_priority_origin(origin)
    ]
    if same_tier and same_tier[-1].meta.get("value") == value:
        return None
    if not same_tier and value in (None, False, [], ""):
        return None

    meta = {"value": value, **(extra_meta or {})}
    return append_event(
        db,
        item.id,
        f"set:{field}",
        origin=origin,
        at=at or utcnow(),
        capture_id=capture_id,
        meta=meta,
    )


def amend_event(
    db: Session,
    target_event_id: str,
    *,
    origin: str = "manual",
    at: datetime | None = None,
    precision: str | None = None,
    text: str | None = None,
    note: str | None = None,
    location: str | None = None,
    capture_id: str | None = None,
    meta: dict[str, Any] | None = None,
) -> ItemEvent:
    target = db.get(ItemEvent, target_event_id)
    if not target:
        raise ValueError(f"目标事件不存在: {target_event_id}")
    return append_event(
        db,
        target.content_id,
        "amend",
        origin=origin,
        at=at,
        precision=precision,
        text=text,
        note=note,
        location=location,
        capture_id=capture_id,
        target_id=target.id,
        meta=meta,
    )


def retract_event(
    db: Session,
    target_event_id: str,
    *,
    origin: str = "manual",
    capture_id: str | None = None,
) -> ItemEvent:
    target = db.get(ItemEvent, target_event_id)
    if not target:
        raise ValueError(f"目标事件不存在: {target_event_id}")
    return append_event(
        db,
        target.content_id,
        "retract",
        origin=origin,
        capture_id=capture_id,
        target_id=target.id,
    )


def update_observation(
    db: Session,
    content_id: str,
    *,
    progress: float | None = None,
    position: Any = None,
    extra_patch: dict[str, Any] | None = None,
) -> ItemState:
    """直接写入观测值（`progress`、`extra.position`），不写事件（D34）"""
    state = db.get(ItemState, content_id)
    if state is None:
        state = ItemState(content_id=content_id, tags=[])
        db.add(state)

    if progress is not None:
        state.progress = float(progress)
    extra = dict(state.extra) if isinstance(state.extra, dict) else {}
    if position is not None:
        extra["position"] = position
    if extra_patch:
        extra.update(extra_patch)
    if extra:
        state.extra = extra
    state.updated_at = utcnow()
    db.flush()
    return state


# ============ 观看事件排序辅助（供影视库与通用详情复用，FL §2.5 / D15） ============

def effective_watched_date(ev: EffectiveEvent) -> date:
    today = utcnow().date()
    if not ev.at:
        return ev.created_at.date()
    d = ev.at.date()
    p = ev.precision
    if p == "year":
        d = date(d.year, 12, 31)
    elif p == "month":
        d = date(d.year + (d.month == 12), d.month % 12 + 1, 1) - timedelta(days=1)
    return min(d, today)


def sorted_watched_events_from_effective(eff_events: list[EffectiveEvent]) -> list[EffectiveEvent]:
    watched = [e for e in eff_events if e.type == "watched"]
    watched.sort(key=lambda e: (effective_watched_date(e), e.created_at, e.id), reverse=True)
    return watched


def sorted_watched_events(events: list[ItemEvent]) -> list[EffectiveEvent]:
    """返回某条目有效的 `watched` 事件列表（最近一次在前）"""
    return sorted_watched_events_from_effective(resolve_effective_events(events))
