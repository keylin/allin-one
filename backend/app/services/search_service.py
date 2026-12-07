"""共享全文检索服务 —— REST、MCP 与外部查询共用（DM §8.6, D16, D25）

规则:
  - 各领域不得单独实现检索；检索字段完全由 `app/models/kinds.py` 的 `search_fields` 决定，
    并统一覆盖事件中我写的文字（`item_events.text`、`item_events.note`，排除已被 `retract` 撤销的事件）。
  - 引擎: PostgreSQL `ILIKE` + `pg_trgm`（索引为派生品，接口固定，后续可无感换引擎）。
  - 晋升隐藏规则（DM §6, D16）: 跨领域或搜文库时，默认隐藏已经晋升为 `doc` 的原 `post` 条目，
    除非调用方显式指定只查 `kind=['post']`。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import and_, exists, func, not_, or_, select, union
from sqlalchemy.orm import Query, Session, aliased, defer

from app.models.content import ContentItem, ItemEvent, ItemLink, ItemState, SourceConfig
from app.models.kinds import KINDS, ContentKind
from app.services.dedup import is_not_duplicate_clause


def escape_like(s: str) -> str:
    return s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def is_promoted_source_post_clause():
    """该条目为原 post 且已有 derived_from 指向它的 doc 条目"""
    doc_item = aliased(ContentItem)
    return and_(
        ContentItem.kind == ContentKind.POST.value,
        exists().where(
            and_(
                ItemLink.to_id == ContentItem.id,
                ItemLink.rel == "derived_from",
                doc_item.id == ItemLink.from_id,
                doc_item.kind == ContentKind.DOC.value,
            )
        ),
    )


def event_text_match_clause(like_pattern: str):
    """匹配该条目下未被 retract 的事件文字（观看感想、批注、想法、研判结论等）"""
    retract_ev = aliased(ItemEvent)
    not_retracted = ~exists().where(
        and_(
            retract_ev.target_id == ItemEvent.id,
            retract_ev.type == "retract",
        )
    )
    return exists().where(
        and_(
            ItemEvent.content_id == ContentItem.id,
            ItemEvent.type != "retract",
            not_retracted,
            or_(
                ItemEvent.text.ilike(like_pattern),
                ItemEvent.note.ilike(like_pattern),
            ),
        )
    )


def _field_clause(field: str, like_pattern: str):
    if field == "title":
        return ContentItem.title.ilike(like_pattern)
    if field == "body":
        return ContentItem.body.ilike(like_pattern)
    if field == "author":
        return ContentItem.author.ilike(like_pattern)
    if field == "url":
        return ContentItem.url.ilike(like_pattern)
    if field.startswith("raw."):
        subkey = field[4:]
        return ContentItem.raw_data[subkey].astext.ilike(like_pattern)
    return None


def build_keyword_clause(keyword: str, kinds: list[str] | None = None):
    """根据目标 kind 集合在 `kinds.py` 中声明的 `search_fields` + 事件/状态文字构造 ID 半连接条件。

    采用多分支 `UNION` 半连接（而非顶层跨表 `OR EXISTS` + 全表 JSONB 展开）：
      1. `content_items` 常规文本列分支可直接命中 `gin_trgm_ops` `BitmapOr` 索引；
      2. `raw.*` JSONB 字段严格限定在声明它的 `kind`（如 `film`）内，避免对 `post/doc` 的大体积 `raw_data` 做 TOAST 解压；
      3. `item_states.note` 与 `item_events.text/note` 各自独立命中 `gin_trgm_ops` 索引。
    """
    kw = (keyword or "").strip()
    if not kw:
        return None
    like_pattern = f"%{escape_like(kw)}%"

    target_specs = (
        [KINDS[k] for k in kinds if k in KINDS]
        if kinds
        else list(KINDS.values())
    )
    target_kinds = sorted({spec.kind.value for spec in target_specs})

    field_to_kinds: dict[str, set[str]] = {}
    for spec in target_specs:
        for f in spec.search_fields:
            field_to_kinds.setdefault(f, set()).add(spec.kind.value)

    direct_clauses = []
    raw_by_kinds: dict[tuple[str, ...], list] = {}
    for f in sorted(field_to_kinds):
        c = _field_clause(f, like_pattern)
        if c is None:
            continue
        if f.startswith("raw."):
            k_key = tuple(sorted(field_to_kinds[f]))
            raw_by_kinds.setdefault(k_key, []).append(c)
        else:
            direct_clauses.append(c)

    branches = []
    if direct_clauses:
        stmt = select(ContentItem.id.label("cid")).where(or_(*direct_clauses))
        if kinds and target_kinds:
            stmt = stmt.where(ContentItem.kind.in_(target_kinds))
        branches.append(stmt)

    for k_tuple, r_clauses in raw_by_kinds.items():
        branches.append(
            select(ContentItem.id.label("cid")).where(
                and_(
                    ContentItem.kind.in_(list(k_tuple)),
                    or_(*r_clauses),
                )
            )
        )

    # 所有领域统一覆盖我的笔记状态与未被 retract 的事件文字（D25）
    branches.append(
        select(ItemState.content_id.label("cid")).where(
            ItemState.note.ilike(like_pattern)
        )
    )

    retract_ev = aliased(ItemEvent)
    branches.append(
        select(ItemEvent.content_id.label("cid")).where(
            and_(
                ItemEvent.type != "retract",
                ~exists().where(
                    and_(
                        retract_ev.target_id == ItemEvent.id,
                        retract_ev.type == "retract",
                    )
                ),
                or_(
                    ItemEvent.text.ilike(like_pattern),
                    ItemEvent.note.ilike(like_pattern),
                ),
            )
        )
    )

    matched_ids = union(*branches).subquery()
    return ContentItem.id.in_(select(matched_ids.c.cid))


def apply_search_filter(
    query: Query,
    keyword: str | None,
    *,
    kinds: list[str] | None = None,
    hide_promoted_post: bool = True,
) -> Query:
    """在既有 ContentItem 查询上挂载共享检索条件与晋升去重规则"""
    if not keyword or not keyword.strip():
        return query
    clause = build_keyword_clause(keyword, kinds=kinds)
    if clause is not None:
        query = query.filter(clause)
    if hide_promoted_post and kinds != [ContentKind.POST.value]:
        query = query.filter(not_(is_promoted_source_post_clause()))
    return query


def _snippet(text: str | None, kw: str, radius: int = 80) -> str | None:
    if not text:
        return None
    low = text.lower()
    idx = low.find(kw.lower())
    if idx < 0:
        return text[: radius * 2].strip()
    start = max(0, idx - radius)
    end = min(len(text), idx + len(kw) + radius)
    prefix = "…" if start > 0 else ""
    suffix = "…" if end < len(text) else ""
    return f"{prefix}{text[start:end].strip()}{suffix}"


def search_items(
    db: Session,
    q: str,
    *,
    kinds: list[str] | None = None,
    source_id: str | None = None,
    date_from: datetime | None = None,
    date_to: datetime | None = None,
    favorites_only: bool = False,
    leads_only: bool = False,
    hide_duplicates: bool = True,
    limit: int = 20,
    offset: int = 0,
) -> dict[str, Any]:
    """统一全文检索入口（供 REST `/api/content/search` 与 MCP `search_items` 直接调用）"""
    kw = (q or "").strip()
    if not kw:
        return {"items": [], "total": 0, "limit": limit, "offset": offset}

    valid_kinds = [k for k in (kinds or []) if k in KINDS]
    query = db.query(ContentItem)
    if valid_kinds:
        query = query.filter(ContentItem.kind.in_(valid_kinds))
    if source_id:
        query = query.filter(ContentItem.source_id == source_id)
    if date_from:
        query = query.filter(ContentItem.collected_at >= date_from)
    if date_to:
        query = query.filter(ContentItem.collected_at <= date_to)
    if hide_duplicates:
        query = query.filter(is_not_duplicate_clause())
    if favorites_only:
        query = query.filter(
            exists().where(
                and_(
                    ItemState.content_id == ContentItem.id,
                    ItemState.favorited_at.isnot(None),
                )
            )
        )
    if leads_only:
        query = query.filter(
            exists().where(
                and_(
                    ItemState.content_id == ContentItem.id,
                    ItemState.lead_at.isnot(None),
                )
            )
        )

    query = apply_search_filter(
        query,
        kw,
        kinds=valid_kinds or None,
        hide_promoted_post=(valid_kinds != [ContentKind.POST.value]),
    )

    ranked_rows = (
        query.options(defer(ContentItem.raw_data), defer(ContentItem.analysis_result))
        .add_columns(func.count(ContentItem.id).over().label("_total"))
        .order_by(ContentItem.collected_at.desc(), ContentItem.id.desc())
        .offset(offset)
        .limit(limit)
        .all()
    )
    if ranked_rows:
        total = int(ranked_rows[0][1] or 0)
        rows = [r[0] for r in ranked_rows]
    elif offset == 0:
        total = 0
        rows = []
    else:
        total = int(query.with_entities(func.count(ContentItem.id)).scalar() or 0)
        rows = []

    item_ids = [r.id for r in rows]
    source_ids = list({r.source_id for r in rows if r.source_id})
    source_map = (
        dict(
            db.query(SourceConfig.id, SourceConfig.name)
            .filter(SourceConfig.id.in_(source_ids))
            .all()
        )
        if source_ids
        else {}
    )
    state_map = (
        {
            s.content_id: s
            for s in db.query(ItemState).filter(ItemState.content_id.in_(item_ids)).all()
        }
        if item_ids
        else {}
    )

    # 提取命中的事件摘要，方便调用方看清是正文命中还是批注/感想命中
    like_pat = f"%{escape_like(kw)}%"
    matched_events_map: dict[str, list[dict]] = {iid: [] for iid in item_ids}
    if item_ids:
        retract_ev = aliased(ItemEvent)
        ev_rows = (
            db.query(ItemEvent)
            .filter(
                ItemEvent.content_id.in_(item_ids),
                ItemEvent.type != "retract",
                ~exists().where(
                    and_(
                        retract_ev.target_id == ItemEvent.id,
                        retract_ev.type == "retract",
                    )
                ),
                or_(
                    ItemEvent.text.ilike(like_pat),
                    ItemEvent.note.ilike(like_pat),
                ),
            )
            .order_by(ItemEvent.created_at.desc())
            .all()
        )
        for ev in ev_rows:
            if len(matched_events_map[ev.content_id]) < 3:
                matched_events_map[ev.content_id].append(
                    {
                        "id": ev.id,
                        "type": ev.type,
                        "snippet": _snippet(ev.note or ev.text, kw),
                        "at": (ev.at or ev.created_at).isoformat() if (ev.at or ev.created_at) else None,
                    }
                )

    empty_body_ids = [r.id for r in rows if not r.body]
    raw_map = (
        dict(
            db.query(ContentItem.id, ContentItem.raw_data)
            .filter(ContentItem.id.in_(empty_body_ids))
            .all()
        )
        if empty_body_ids
        else {}
    )

    items_out = []
    for item in rows:
        st = state_map.get(item.id)
        if item.body:
            body_snippet = _snippet(item.body, kw)
        else:
            raw = raw_map.get(item.id)
            raw_dict = raw if isinstance(raw, dict) else {}
            body_snippet = _snippet(raw_dict.get("overview") or raw_dict.get("summary"), kw)
        items_out.append(
            {
                "id": item.id,
                "kind": item.kind,
                "title": item.title,
                "author": item.author,
                "url": item.url,
                "source_id": item.source_id,
                "source_name": source_map.get(item.source_id),
                "published_at": item.published_at.isoformat() if item.published_at else None,
                "collected_at": item.collected_at.isoformat() if item.collected_at else None,
                "status": st.status if st else None,
                "is_favorited": bool(st and st.favorited_at is not None),
                "is_lead": bool(st and st.lead_at is not None),
                "snippet": body_snippet,
                "matched_events": matched_events_map.get(item.id, []),
            }
        )

    return {
        "items": items_out,
        "total": total,
        "limit": limit,
        "offset": offset,
    }
