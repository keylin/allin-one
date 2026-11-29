"""Finance & Series API — 基于通用 `data_points` 表与 `series_registry`（DM §4, §8.2, D19）"""

import logging
from datetime import datetime
from fastapi import APIRouter, Depends, Query
from sqlalchemy import desc, func
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.models.content import DataPoint, SourceConfig
from app.models.series_registry import get_series_spec, list_registered_series
from app.services.collectors.akshare_presets import FINANCE_PRESETS

logger = logging.getLogger(__name__)
router = APIRouter()


def _point_date(pt: DataPoint) -> str:
    meta = pt.meta if isinstance(pt.meta, dict) else {}
    if meta.get("date_key"):
        return str(meta["date_key"])
    return pt.ts.strftime("%Y-%m-%d") if pt.ts else ""


def _point_primary_value(pt: DataPoint) -> float | None:
    if pt.value is not None:
        return pt.value
    meta = pt.meta if isinstance(pt.meta, dict) else {}
    for k in ("close", "unit_nav"):
        if meta.get(k) is not None:
            return float(meta[k])
    return None


@router.get("/presets")
def get_presets():
    """返回金融指标预设库"""
    return {"code": 0, "data": FINANCE_PRESETS, "message": "ok"}


@router.get("/series")
def list_series(
    domain: str | None = Query(None, description="按领域过滤: finance / health / location / env"),
    db: Session = Depends(get_db),
):
    """返回已登记及库内已存在的时序序列及最新统计"""
    agg_rows = (
        db.query(
            DataPoint.series,
            func.count(DataPoint.id).label("cnt"),
            func.max(DataPoint.ts).label("latest_ts"),
        )
        .group_by(DataPoint.series)
        .all()
    )
    counts_map = {r.series: (r.cnt, r.latest_ts) for r in agg_rows}

    specs_by_key = {s.series: s for s in list_registered_series()}
    for series_key in counts_map:
        if series_key not in specs_by_key:
            spec = get_series_spec(series_key)
            if spec:
                specs_by_key[series_key] = spec

    out = []
    for key in sorted(specs_by_key):
        spec = specs_by_key[key]
        if domain and spec.domain != domain:
            continue
        cnt, latest_ts = counts_map.get(key, (0, None))
        out.append(
            {
                "series": spec.series,
                "label": spec.label,
                "unit": spec.unit,
                "domain": spec.domain,
                "aggregation": spec.aggregation,
                "count": cnt,
                "latest_ts": latest_ts.isoformat() if latest_ts else None,
            }
        )
    return {"code": 0, "data": out, "message": "ok"}


@router.get("/sources")
def list_finance_sources(db: Session = Depends(get_db)):
    """列出所有 AkShare 数据源，附带分类、最新值、数据点计数"""
    sources = (
        db.query(SourceConfig)
        .filter(SourceConfig.source_type == "api.akshare")
        .order_by(SourceConfig.created_at.desc())
        .all()
    )

    result = []
    for src in sources:
        config = src.config_json if isinstance(src.config_json, dict) else {}
        category = config.get("category", "unknown")

        content_count = (
            db.query(func.count(DataPoint.id))
            .filter(DataPoint.source_id == src.id)
            .scalar()
            or 0
        )
        latest = (
            db.query(DataPoint)
            .filter(DataPoint.source_id == src.id)
            .order_by(desc(DataPoint.ts))
            .first()
        )

        latest_value = _point_primary_value(latest) if latest else None
        latest_date = _point_date(latest) if latest else None
        effective_interval = src.calculated_interval or src.schedule_interval_override or 3600

        result.append(
            {
                "id": src.id,
                "name": src.name,
                "indicator": config.get("indicator"),
                "category": category,
                "is_active": src.is_active,
                "schedule_interval": effective_interval,
                "content_count": content_count,
                "latest_value": latest_value,
                "latest_date": latest_date,
                "last_collected_at": src.last_collected_at.isoformat() if src.last_collected_at else None,
            }
        )

    return {"code": 0, "data": result, "message": "ok"}


@router.get("/summary")
def get_finance_summary(db: Session = Depends(get_db)):
    """所有活跃金融源的最新值概览"""
    sources = (
        db.query(SourceConfig)
        .filter(SourceConfig.source_type == "api.akshare", SourceConfig.is_active == True)  # noqa: E712
        .all()
    )

    summaries = []
    for src in sources:
        config = src.config_json if isinstance(src.config_json, dict) else {}
        category = config.get("category", "unknown")

        recent = (
            db.query(DataPoint)
            .filter(DataPoint.source_id == src.id)
            .order_by(desc(DataPoint.ts))
            .limit(2)
            .all()
        )
        if not recent:
            continue

        current_val = _point_primary_value(recent[0])
        current_date = _point_date(recent[0])
        prev_val = _point_primary_value(recent[1]) if len(recent) > 1 else None

        change = None
        if current_val is not None and prev_val is not None and prev_val != 0:
            change = round(current_val - prev_val, 4)

        summaries.append(
            {
                "source_id": src.id,
                "name": src.name,
                "category": category,
                "indicator": config.get("indicator"),
                "value": current_val,
                "date": current_date,
                "change": change,
            }
        )

    return {"code": 0, "data": summaries, "message": "ok"}


@router.get("/timeseries/{source_id}")
def get_timeseries(
    source_id: str,
    start_date: str | None = Query(None),
    end_date: str | None = Query(None),
    limit: int = Query(500, ge=1, le=5000),
    db: Session = Depends(get_db),
):
    """提取时间序列数据供图表渲染（支持 source_id 或 series 名）"""
    source = db.get(SourceConfig, source_id)
    if source:
        config = source.config_json if isinstance(source.config_json, dict) else {}
        category = config.get("category", "unknown")
        indicator = config.get("indicator")
        source_name = source.name
        query = db.query(DataPoint).filter(DataPoint.source_id == source_id)
    else:
        spec = get_series_spec(source_id)
        if not spec:
            return {"code": 404, "data": None, "message": "Source or series not found"}
        category = spec.domain
        indicator = spec.series
        source_name = spec.label
        query = db.query(DataPoint).filter(DataPoint.series == source_id)

    if start_date:
        try:
            query = query.filter(DataPoint.ts >= datetime.fromisoformat(start_date).replace(tzinfo=None))
        except ValueError:
            pass
    if end_date:
        try:
            query = query.filter(
                DataPoint.ts
                <= datetime.fromisoformat(end_date).replace(hour=23, minute=59, second=59, tzinfo=None)
            )
        except ValueError:
            pass

    points = query.order_by(DataPoint.ts.asc()).limit(limit).all()

    series = []
    for pt in points:
        dkey = _point_date(pt)
        if not dkey:
            continue
        meta = pt.meta if isinstance(pt.meta, dict) else {}
        point: dict = {"date": dkey}

        if meta.get("open") is not None or meta.get("close") is not None:
            point["open"] = meta.get("open")
            point["high"] = meta.get("high")
            point["low"] = meta.get("low")
            point["close"] = meta.get("close") if meta.get("close") is not None else pt.value
            point["volume"] = meta.get("volume")
        elif meta.get("unit_nav") is not None:
            point["unit_nav"] = meta.get("unit_nav")
            point["cumulative_nav"] = meta.get("cumulative_nav")
        else:
            point["value"] = pt.value

        if isinstance(meta.get("alert"), dict):
            point["alert"] = meta["alert"]

        series.append(point)

    return {
        "code": 0,
        "data": {
            "source_name": source_name,
            "category": category,
            "indicator": indicator,
            "series": series,
        },
        "message": "ok",
    }
