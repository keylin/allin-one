"""AkShare 时序采集器 —— 归一化写入通用 `data_points` 表（DM §8.2, D19）"""

import asyncio
import logging
from datetime import datetime

import pandas as pd
from sqlalchemy.orm import Session

from app.models.content import ContentItem, DataPoint, SourceConfig
from app.models.series_registry import register_akshare_series
from app.services.collectors.akshare_presets import get_category_for_indicator
from app.services.collectors.base import BaseCollector
from app.services.collectors.utils import coerce_config

logger = logging.getLogger(__name__)

_DATE_FORMATS = (
    "%Y-%m-%d",
    "%Y%m%d",
    "%Y-%m",
    "%Y/%m/%d",
    "%Y年%m月份",
    "%Y年%m月",
)


def _parse_date(val) -> str | None:
    if val is None or str(val).strip() in ("", "nan", "NaT"):
        return None
    if isinstance(val, pd.Timestamp):
        return val.strftime("%Y-%m-%d")
    s = str(val).strip()
    for fmt in _DATE_FORMATS:
        try:
            dt = datetime.strptime(s, fmt)
            if fmt in ("%Y-%m", "%Y年%m月份", "%Y年%m月"):
                return dt.strftime("%Y-%m")
            return dt.strftime("%Y-%m-%d")
        except ValueError:
            continue
    return s


def _parse_datetime(date_str: str | None) -> datetime | None:
    if not date_str:
        return None
    for fmt in ("%Y-%m-%d", "%Y-%m"):
        try:
            return datetime.strptime(date_str, fmt)
        except ValueError:
            continue
    # 季度格式如 2024Q3 -> 2024-07-01
    if len(date_str) == 6 and date_str[:4].isdigit() and date_str[4].upper() == "Q" and date_str[5] in "1234":
        month = (int(date_str[5]) - 1) * 3 + 1
        return datetime(int(date_str[:4]), month, 1)
    return None


def _safe_float(val) -> float | None:
    if val is None:
        return None
    try:
        f = float(val)
        return f if pd.notna(f) else None
    except (ValueError, TypeError):
        return None


def _check_alerts(alerts: list[dict], values: dict) -> dict | None:
    for alert in alerts:
        field = alert.get("field", "value")
        operator = alert.get("operator", ">")
        threshold = alert.get("threshold")
        if threshold is None:
            continue
        val = values.get(field)
        if val is None:
            continue
        try:
            val_f = float(val)
            thr_f = float(threshold)
        except (ValueError, TypeError):
            continue
        matched = (
            (operator == ">" and val_f > thr_f)
            or (operator == ">=" and val_f >= thr_f)
            or (operator == "<" and val_f < thr_f)
            or (operator == "<=" and val_f <= thr_f)
            or (operator == "==" and val_f == thr_f)
        )
        if matched:
            return {
                "label": alert.get("label", ""),
                "value": val_f,
                "threshold": thr_f,
                "operator": operator,
            }
    return None


class AkShareCollector(BaseCollector):
    """AkShare 金融时序采集器 —— 登记序列后幂等写入 `data_points`（无变化不写）"""

    async def collect(self, source: SourceConfig, db: Session) -> list[ContentItem]:
        try:
            import akshare as ak
        except ImportError:
            raise ValueError("akshare library not installed")

        config = coerce_config(source.config_json)
        indicator = config.get("indicator")
        if not indicator:
            raise ValueError(f"No indicator in config for source '{source.name}'")

        params = config.get("params", {})
        date_field = config.get("date_field", "")
        value_field = config.get("value_field", "")
        ohlcv_fields = config.get("ohlcv_fields", {})
        nav_fields = config.get("nav_fields", {})
        max_history = config.get("max_history", 120)
        alerts = config.get("alerts", [])
        category = config.get("category") or get_category_for_indicator(indicator) or "macro"

        clean_params = {k: v for k, v in params.items() if v != ""}
        series_spec = register_akshare_series(
            indicator, clean_params, label=source.name, category=category
        )

        func = getattr(ak, indicator, None)
        if not func:
            raise ValueError(f"Unknown akshare indicator: {indicator}")

        df = await asyncio.to_thread(func, **clean_params)
        if df is None or df.empty:
            return []

        if source.last_collected_at is None and len(df) > max_history:
            df = df.tail(max_history)

        existing_map = {
            row.ts: row
            for row in db.query(DataPoint).filter(DataPoint.series == series_spec.series).all()
        }

        changed = 0
        for _, row in df.iterrows():
            row_dict = {
                k: (
                    v.strftime("%Y-%m-%d")
                    if isinstance(v, pd.Timestamp)
                    else (str(v) if pd.notna(v) else None)
                )
                for k, v in row.to_dict().items()
            }
            date_key = _parse_date(row_dict.get(date_field)) if date_field else None
            ts = _parse_datetime(date_key)
            if not date_key or not ts:
                continue

            meta: dict = {"category": category, "date_key": date_key}
            primary_value: float | None = None

            if ohlcv_fields:
                o = _safe_float(row_dict.get(ohlcv_fields.get("open")))
                h = _safe_float(row_dict.get(ohlcv_fields.get("high")))
                low = _safe_float(row_dict.get(ohlcv_fields.get("low")))
                c = _safe_float(row_dict.get(ohlcv_fields.get("close")))
                vol = _safe_float(row_dict.get(ohlcv_fields.get("volume")))
                meta.update({"open": o, "high": h, "low": low, "close": c, "volume": vol})
                primary_value = c
            elif nav_fields:
                unit_nav = _safe_float(row_dict.get(nav_fields.get("unit_nav")))
                cum_nav = _safe_float(row_dict.get(nav_fields.get("cumulative_nav")))
                meta.update({"unit_nav": unit_nav, "cumulative_nav": cum_nav})
                primary_value = unit_nav
            elif value_field:
                primary_value = _safe_float(row_dict.get(value_field))

            if alerts:
                check_vals = {"value": primary_value, **meta}
                alert_hit = _check_alerts(alerts, check_vals)
                if alert_hit:
                    meta["alert"] = alert_hit

            existing = existing_map.get(ts)
            if existing is None:
                dp = DataPoint(
                    series=series_spec.series,
                    source_id=source.id,
                    ts=ts,
                    value=primary_value,
                    meta=meta,
                )
                db.add(dp)
                existing_map[ts] = dp
                changed += 1
            elif existing.value != primary_value or existing.meta != meta or existing.source_id != source.id:
                existing.value = primary_value
                existing.meta = meta
                existing.source_id = source.id
                changed += 1

        if changed:
            db.commit()
        logger.info(f"[AkShareCollector] {source.name}: {changed} upserted / {len(df)} rows")
        return []
