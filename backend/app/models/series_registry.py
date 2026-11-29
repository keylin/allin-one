"""时序序列注册表 —— 关于 `data_points.series` 的定义与校验

设计依据:
  - docs/design_data_model.md §4, §8.2
  - the-one `_spec/决策记录.md` D19（`data_points` 只放没有主语的序列：价格/宏观、身体、时空、环境）

本模块不依赖 SQLAlchemy ORM，任何地方可安全导入。
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class SeriesSpec:
    series: str
    label: str
    unit: str
    domain: str        # finance / health / location / env
    aggregation: str   # last / avg / sum / ohlc


# 基础内置序列与前缀约定（AkShare 源按 indicator [+ symbol] 派生确定性 series 键）
BUILTIN_SERIES: dict[str, SeriesSpec] = {
    s.series: s
    for s in [
        SeriesSpec("finance.macro_china_cpi", "中国 CPI 同比", "%", "finance", "last"),
        SeriesSpec("finance.macro_china_ppi", "中国 PPI 同比", "%", "finance", "last"),
        SeriesSpec("finance.macro_china_pmi", "中国制造业 PMI", "index", "finance", "last"),
        SeriesSpec("finance.macro_china_gdp", "中国 GDP 同比", "%", "finance", "last"),
        SeriesSpec("finance.macro_china_m2_yearly", "中国 M2 同比", "%", "finance", "last"),
        SeriesSpec("finance.macro_usa_cpi_monthly", "美国 CPI 环比", "%", "finance", "last"),
        SeriesSpec("finance.macro_usa_non_farm", "美国非农就业", "万人", "finance", "last"),
        SeriesSpec("finance.macro_usa_fed_interest_rate", "美联储利率决议", "%", "finance", "last"),
        SeriesSpec("health.weight", "体重", "kg", "health", "last"),
        SeriesSpec("health.heart_rate_resting", "静息心率", "bpm", "health", "avg"),
        SeriesSpec("health.sleep_hours", "睡眠时长", "h", "health", "sum"),
        SeriesSpec("health.steps", "步数", "steps", "health", "sum"),
    ]
}

_DYNAMIC_SERIES: dict[str, SeriesSpec] = {}


def build_akshare_series_key(indicator: str, params: dict | None = None) -> str:
    """根据 AkShare indicator 与关键参数生成唯一稳定的 series 名称"""
    base = f"finance.{indicator.strip()}"
    if not params:
        return base
    for key in ("symbol", "code", "index_code", "fund"):
        val = params.get(key)
        if val is not None and str(val).strip():
            return f"{base}.{str(val).strip()}"
    return base


def register_akshare_series(
    indicator: str,
    params: dict | None = None,
    *,
    label: str = "",
    category: str = "macro",
    unit: str = "",
) -> SeriesSpec:
    """为已配置的 AkShare 数据源确保其在内存注册表中有对应 SeriesSpec"""
    key = build_akshare_series_key(indicator, params)
    if key in BUILTIN_SERIES:
        return BUILTIN_SERIES[key]
    if key in _DYNAMIC_SERIES:
        return _DYNAMIC_SERIES[key]
    agg = "ohlc" if category == "stock" else "last"
    spec = SeriesSpec(
        series=key,
        label=label or key,
        unit=unit,
        domain="finance",
        aggregation=agg,
    )
    _DYNAMIC_SERIES[key] = spec
    return spec


def get_series_spec(series: str | None) -> SeriesSpec | None:
    if not series:
        return None
    if series in BUILTIN_SERIES:
        return BUILTIN_SERIES[series]
    if series in _DYNAMIC_SERIES:
        return _DYNAMIC_SERIES[series]
    # 已落库的 finance.<indicator>[.<symbol>] 序列在重启后尚未经采集器触发注册时仍视为合法金融序列
    if series.startswith("finance.") and len(series) > len("finance."):
        return SeriesSpec(series=series, label=series, unit="", domain="finance", aggregation="last")
    return None


def is_registered_series(series: str | None) -> bool:
    return get_series_spec(series) is not None


def list_registered_series() -> list[SeriesSpec]:
    merged = {**BUILTIN_SERIES, **_DYNAMIC_SERIES}
    return sorted(merged.values(), key=lambda s: s.series)
