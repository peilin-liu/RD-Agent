"""
Region configuration for multi-market Qlib data.

Reads from ~/.rd-agent/config.json, falls back to hardcoded defaults.
Format:

{
  "regions": {
    "cn": {
      "qlib_data_path": "/path/to/cn/",
      "market": "csi300",
      "benchmark": "SH000300",
      "price_adjustment": "qfq",
      "ohlcv_fields": {
        "open": "$open/$factor",
        "high": "$high/$factor",
        "low": "$low/$factor",
        "close": "$close/$factor"
      },
      "tech_fields": {
        "volume": "$volume",
        "amount": "$amount",
        "turnover": "$turnover",
        "change": "$change",
        "turnover_rate_f": "$turnover_rate_f",
        "volume_ratio": "$volume_ratio",
        "dividends": "$dividends",
        "total_mv": "$total_mv",
        "circ_mv": "$circ_mv"
      },
      "inject_pit_factors": false,
      "pit_factors": {
        "pe": "$pe_ttm",
        "pb": "$pb",
        "ps": "$ps_ttm",
        "dv_ttm": "$dv_ttm",
        "dv_ratio": "$dv_ratio",
        "earnings_yield": "1/($pe_ttm+1e-12)",
        "book_yield": "1/($pb+1e-12)",
        "pe_ma60": "Mean($pe_ttm, 60)",
        "pb_ma60": "Mean($pb, 60)",
        "pe_ma120": "Mean($pe_ttm, 120)",
        "pb_ma120": "Mean($pb, 120)"
      },
      "pit_overlay_fields": ["pe_ma60", "pb_ma60", "pe_ma120", "pb_ma120"],
      "predictions": {
        "csi1000": "/data/win_share/csi1000_valueback"
      }
    },
    "hk": {"qlib_data_path": "/path/to/hk/", "market": "hsi", "benchmark": "HSI"},
    "us": {"qlib_data_path": "/path/to/us/", "market": "sp500", "benchmark": "SPX"}
  },
  "default_region": "cn"
}

`ohlcv_fields` / `tech_fields` map a display name (key) to a Qlib expression
(value). The backend queries by value and returns columns renamed to the key,
so the frontend shows clean names. List form ["$open", ...] is still accepted
as legacy (key = expression without the leading "$").

`ohlcv_fields` must express unadjusted (nominal) OHLC prices. For normalized
Qlib data use `$open/$factor`, `$high/$factor`, `$low/$factor`, `$close/$factor`.
`price_adjustment` selects the K-line default: `qfq` (front adjusted, default),
`hfq` (back adjusted), or `none` (nominal). The API applies this conversion once
after querying the nominal fields. Front adjustment uses each instrument's
latest valid factor in the complete dataset, independent of the chart window.
Market snapshots always use the nominal fields.

`chips` optionally configures cost-distribution overlays: `price_fields` maps
cost aliases to Qlib expressions, `rate_fields` maps percentage aliases, and
`default_layers` lists initially enabled fields or `band_70` / `band_90`.
`chips.price_adjustment` must be `qfq`: vendor costs must share the latest
market-data front-adjustment anchor. Reconcile vendor history after corporate
actions before mixing snapshots collected on different adjustment anchors.
The API converts cost prices with the chart mode; percentage fields stay 0–100.

`pit_factors` (optional): map of factor name → Qlib expression. Despite the
legacy name, these need NOT use PIT financial data — they are regular Qlib
expressions over any field in `{qlib_data_path}/features/`. With a tushare
market-daily dump the valuation ratios come precomputed as daily fields
(`$pe_ttm`, `$pb`, `$ps_ttm`, `$dv_ttm`, ...), so just reference them directly:
`"pe": "$pe_ttm"`. If you DO have a PIT financial database under
`{qlib_data_path}/financial/`, use the `P($$field)` operator to collapse
point-in-time data (e.g. `P(Sum($$eps_single_q,4))` for TTM EPS). Set
`inject_pit_factors: true` only when expressions contain `P(...)`; otherwise
leave it `false`. When true, these factors are seeded into every factor
experiment's `base_features` so the runner uses them alongside market daily
data. Define PE/PB/PS etc. here — do NOT hardcode them in source.

`pit_overlay_fields` (optional): subset of `pit_factors` keys to overlay on
the K-line chart in the data-explorer UI (right-side secondary axis, e.g.
smoothed PE_MA60/PB_MA60). Factors NOT in this list render in the lower
indicator panel. Keys must exist in `pit_factors`.

`predictions` (optional): map of market name → directory (or single CSV file)
holding prediction-score files. The market-snapshot UI joins the prediction
file whose date (inferred from the filename `predictions_YYYY-MM-DD.csv`) is
the latest one <= the snapshot date being viewed, and can sort by rank. When a
market has no entry here, it falls back to the legacy convention
`<PREDICTION_ROOT>/<market>_valueback/` (PREDICTION_ROOT defaults to
/data/win_share).
"""

import csv
import json
from pathlib import Path
from dataclasses import dataclass, field
from threading import Lock
from typing import Optional

DEFAULT_CONFIG_PATH = Path.home() / ".rd-agent" / "config.json"

_DEFAULT_REGIONS = {
    "cn": {
        "qlib_data_path": "~/.qlib/qlib_data/cn_data",
        "market": "csi300",
        "benchmark": "SH000300",
    },
}

_DEFAULT_REGION = "cn"

_DEFAULT_OHLCV = {key: f"${key}/$factor" for key in ("open", "high", "low", "close")}
_DEFAULT_TECH = {"volume": "$volume"}


def _normalize_fields(v) -> dict:
    """Accept dict {display: expr} or legacy list of exprs; return dict {display: expr}."""
    if isinstance(v, dict):
        return {str(k): str(val) for k, val in v.items()}
    if isinstance(v, list):
        out: dict = {}
        for expr in v:
            expr = str(expr)
            key = expr[1:] if expr.startswith("$") else expr
            out[key] = expr
        return out
    return {}


@dataclass
class RegionInfo:
    qlib_data_path: str
    market: str
    benchmark: str
    symbols_path: str = "/data/qlib_data/symbols"
    industry_csv_path: str = ""  # e.g. /data/qlib_data/standard_csv/industry_reference/cn/symbol_industry.csv
    ohlcv_fields: dict = field(default_factory=lambda: dict(_DEFAULT_OHLCV))
    tech_fields: dict = field(default_factory=lambda: dict(_DEFAULT_TECH))
    inject_pit_factors: bool = False
    pit_factors: dict = field(default_factory=dict)
    pit_overlay_fields: list = field(default_factory=list)
    # market -> prediction scores dir/file. The market-snapshot UI joins the
    # latest predictions_*.csv from the configured path into the index view.
    predictions: dict = field(default_factory=dict)
    price_adjustment: str = "qfq"
    chips: dict = field(default_factory=dict)


def _load_config() -> dict:
    if DEFAULT_CONFIG_PATH.exists():
        with open(DEFAULT_CONFIG_PATH, encoding="utf-8") as f:
            return json.load(f)
    return {}


def _resolve_path(path: str) -> str:
    return str(Path(path).expanduser().resolve())


def get_available_regions() -> list[str]:
    cfg = _load_config()
    regions = cfg.get("regions", {})
    if regions:
        return list(regions.keys())
    return list(_DEFAULT_REGIONS.keys())


def get_default_region() -> str:
    cfg = _load_config()
    return cfg.get("default_region", _DEFAULT_REGION)


def get_region_config(region: Optional[str] = None) -> RegionInfo:
    if region is None:
        region = get_default_region()

    cfg = _load_config()
    regions = cfg.get("regions", {})

    if region in regions:
        ri = regions[region]
        legacy_fields = ri.get("fields")
        ohlcv = _normalize_fields(ri.get("ohlcv_fields", legacy_fields if legacy_fields is not None else None))
        if not ohlcv:
            ohlcv = dict(_DEFAULT_OHLCV)
        tech = _normalize_fields(ri.get("tech_fields"))
        if not tech:
            tech = dict(_DEFAULT_TECH)
        pit_factors = _normalize_fields(ri.get("pit_factors"))
        inject_pit = bool(ri.get("inject_pit_factors", False))
        pit_overlay = [str(k) for k in ri.get("pit_overlay_fields", []) if str(k) in pit_factors]
        predictions = {str(k): _resolve_path(str(v)) for k, v in (ri.get("predictions") or {}).items()}
        price_adjustment = ri.get("price_adjustment", "qfq")
        if price_adjustment not in ("none", "qfq", "hfq"):
            raise ValueError(f"Invalid price_adjustment for {region}: {price_adjustment}")
        chips = ri.get("chips") or {}
        if chips and chips.get("price_adjustment", "qfq") != "qfq":
            raise ValueError(f"Unsupported chips.price_adjustment for {region}; expected qfq")
        chips = {
            **chips,
            "price_fields": _normalize_fields(chips.get("price_fields")),
            "rate_fields": _normalize_fields(chips.get("rate_fields")),
        } if chips else {}
        if set(chips.get("price_fields", {})) & set(chips.get("rate_fields", {})):
            raise ValueError(f"Overlapping chip price/rate aliases for {region}")
        return RegionInfo(
            qlib_data_path=_resolve_path(ri["qlib_data_path"]),
            market=ri["market"],
            benchmark=ri["benchmark"],
            symbols_path=_resolve_path(ri.get("symbols_path", "/data/qlib_data/symbols")),
            industry_csv_path=_resolve_path(ri.get("industry_csv_path", "")) if ri.get("industry_csv_path") else "",
            ohlcv_fields=ohlcv,
            tech_fields=tech,
            inject_pit_factors=inject_pit,
            pit_factors=pit_factors,
            pit_overlay_fields=pit_overlay,
            predictions=predictions,
            price_adjustment=price_adjustment,
            chips=chips,
        )

    if region in _DEFAULT_REGIONS:
        ri = _DEFAULT_REGIONS[region]
        return RegionInfo(
            qlib_data_path=_resolve_path(ri["qlib_data_path"]),
            market=ri["market"],
            benchmark=ri["benchmark"],
            symbols_path="/data/qlib_data/symbols",
            ohlcv_fields=dict(_DEFAULT_OHLCV),
            tech_fields=dict(_DEFAULT_TECH),
        )

    raise KeyError(f"Unknown region: {region}. Available: {get_available_regions()}")


def save_config(regions: dict, default_region: str) -> None:
    DEFAULT_CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    with open(DEFAULT_CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump({"regions": regions, "default_region": default_region}, f, indent=2, ensure_ascii=False)


def set_default_region(region: str) -> None:
    cfg = _load_config()
    cfg["default_region"] = region
    DEFAULT_CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    with open(DEFAULT_CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2, ensure_ascii=False)


def _market_pool_names(provider_uri: str) -> list[str]:
    instruments = Path(provider_uri) / "instruments"
    return sorted(path.stem for path in instruments.glob("*.txt") if path.is_file())


class MarketCache:
    """进程内单例缓存：扫描每个 region 的 instruments 目录得到可用 market 列表。

    启动时调 scan_all_regions() 初始化；运行中通过 get_cached_markets(region) 读缓存，
    不再扫盘。运行时新增 market 需重启进程生效。
    """

    _instance: Optional["MarketCache"] = None
    _lock = Lock()

    def __init__(self) -> None:
        self._cache: dict[str, list[str]] = {}

    @classmethod
    def instance(cls) -> "MarketCache":
        if cls._instance is None:
            with cls._lock:
                if cls._instance is None:
                    cls._instance = cls()
        return cls._instance

    def scan_region(self, region: str) -> list[str]:
        """扫描该 region 的 qlib_data_path/instruments/*.txt，文件名去 .txt 得 market 列表。"""
        try:
            ri = get_region_config(region)
        except KeyError:
            return []
        return _market_pool_names(ri.qlib_data_path)

    def scan_all_regions(self) -> dict[str, list[str]]:
        """遍历所有已配置 region，扫描各自的 instruments 目录并缓存结果。"""
        cache: dict[str, list[str]] = {}
        for region in get_available_regions():
            cache[region] = self.scan_region(region)
        self._cache = cache
        return cache

    def get_cached_markets(self, region: str) -> list[str]:
        """读缓存返回 market 列表（不扫盘）。缓存未初始化或 region 未知时返回空列表。"""
        return list(self._cache.get(region, []))


def get_cached_markets(region: str) -> list[str]:
    """便捷包装：读进程内 MarketCache 单例返回 region 的 market 列表。"""
    return MarketCache.instance().get_cached_markets(region)


def scan_all_regions() -> dict[str, list[str]]:
    """便捷包装：扫描所有 region 并初始化/刷新进程内 MarketCache。"""
    return MarketCache.instance().scan_all_regions()


def benchmark_catalog_path(symbols_path: str, region: str) -> Path:
    path = Path(symbols_path)
    directory = path.parent if path.is_file() else path
    return directory / f"{region}_benchmarks.csv"


def _benchmark_catalog(path: Path) -> list[dict[str, str]]:
    """Read the first entry per benchmark, preserving order and the optional pool association."""
    if not path.is_file():
        return []
    members = {}
    with path.open(encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            symbol = (row.get("symbol") or "").strip()
            if symbol and symbol not in members:
                members[symbol] = {
                    "symbol": symbol,
                    "name": (row.get("name") or "").strip(),
                    "listing_date": (row.get("listing_date") or "").strip(),
                    "pool": (row.get("pool") or "").strip(),
                }
    return list(members.values())


def read_benchmark_instruments(path: Path) -> list[dict[str, str]]:
    return [
        {"symbol": row["symbol"], "name": row["name"], "listing_date": row["listing_date"],
         "industry_code": "", "industry_name": ""}
        for row in _benchmark_catalog(path)
    ]


def get_explorer_markets(region: str) -> tuple[list[str], dict[str, str]]:
    """Discover today's installed pools and label benchmark pools from the same catalog as the index list."""
    try:
        config = get_region_config(region)
    except KeyError:
        return [], {}
    markets = _market_pool_names(config.qlib_data_path)
    catalog = _benchmark_catalog(benchmark_catalog_path(config.symbols_path, region))
    labels = {row["pool"]: row["name"] for row in catalog if row["pool"] in markets and row["name"]}
    if catalog and "indices" not in markets:
        markets.insert(1, "indices")
    return markets, labels


class BenchmarkCache:
    """进程内单例缓存：读 `<symbols_path>/<region>_benchmarks.csv` 作为可用 benchmark 列表。

    CSV 是权威来源，直接读 symbol 列返回，不扫 features/、不做后缀解析、不做股票过滤。
    运行时改 CSV 需重启进程生效。
    """

    _instance: Optional["BenchmarkCache"] = None
    _lock = Lock()

    def __init__(self) -> None:
        self._cache: dict[str, list[str]] = {}

    @classmethod
    def instance(cls) -> "BenchmarkCache":
        if cls._instance is None:
            with cls._lock:
                if cls._instance is None:
                    cls._instance = cls()
        return cls._instance

    def scan_region(self, region: str) -> list[str]:
        """读 `<symbols_path>/<region>_benchmarks.csv`，返回 symbol 列。"""
        try:
            ri = get_region_config(region)
        except KeyError:
            return []
        catalog = benchmark_catalog_path(ri.symbols_path, region)
        return [row["symbol"] for row in _benchmark_catalog(catalog)]

    def scan_all_benchmarks(self) -> dict[str, list[str]]:
        """遍历所有已配置 region，读各自的 benchmarks CSV 并缓存结果。"""
        cache: dict[str, list[str]] = {}
        for region in get_available_regions():
            cache[region] = self.scan_region(region)
        self._cache = cache
        return cache

    def get_cached_benchmarks(self, region: str) -> list[str]:
        """读缓存返回 benchmark 列表（不扫盘）。缓存未初始化或 region 未知时返回空列表。"""
        return list(self._cache.get(region, []))


def get_cached_benchmarks(region: str) -> list[str]:
    """便捷包装：读进程内 BenchmarkCache 单例返回 region 的 benchmark 列表。"""
    return BenchmarkCache.instance().get_cached_benchmarks(region)


def scan_all_benchmarks() -> dict[str, list[str]]:
    """便捷包装：扫描所有 region 并初始化/刷新进程内 BenchmarkCache。"""
    return BenchmarkCache.instance().scan_all_benchmarks()
