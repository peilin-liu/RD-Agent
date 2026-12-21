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
`chips.price_adjustment` must be `qfq` (vendor latest-anchor front-adjusted
costs, default) or `none` (nominal cost expressions such as `$cost_50pct/$factor`,
converted via the same rules as `ohlcv_fields`). Reconcile vendor history after
corporate actions before mixing snapshots collected on different adjustment anchors.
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

`prediction_pools_dir` (optional): root directory containing prediction pool
subdirectories (default `/data/win_share/symbols_predictions` for `cn`, or env
`PREDICTION_POOLS_DIR`). Each subdirectory holding dated CSV files
(`predictions_YYYY-MM-DD.csv` or `YYYY-MM-DD.csv`) is exposed in Data Explorer
as a selectable stock pool (`pred:<dir_name>`) whose symbols and default order
come directly from the selected CSV file.
"""

import csv
import json
import math
import os
import re
from datetime import datetime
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
    prediction_pools_dir: str = ""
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
        default_pred_pools = (
            os.environ.get("PREDICTION_POOLS_DIR", "/data/win_share/symbols_predictions")
            if region == "cn"
            else ""
        )
        raw_pred_pools = ri.get("prediction_pools_dir", default_pred_pools)
        prediction_pools_dir = _resolve_path(str(raw_pred_pools)) if raw_pred_pools else ""
        price_adjustment = ri.get("price_adjustment", "qfq")
        if price_adjustment not in ("none", "qfq", "hfq"):
            raise ValueError(f"Invalid price_adjustment for {region}: {price_adjustment}")
        chips = ri.get("chips") or {}
        if chips and chips.get("price_adjustment", "qfq") not in ("qfq", "none"):
            raise ValueError(f"Unsupported chips.price_adjustment for {region}; expected qfq or none")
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
            prediction_pools_dir=prediction_pools_dir,
            price_adjustment=price_adjustment,
            chips=chips,
        )

    if region in _DEFAULT_REGIONS:
        ri = _DEFAULT_REGIONS[region]
        default_pred_pools = (
            os.environ.get("PREDICTION_POOLS_DIR", "/data/win_share/symbols_predictions")
            if region == "cn"
            else ""
        )
        return RegionInfo(
            qlib_data_path=_resolve_path(ri["qlib_data_path"]),
            market=ri["market"],
            benchmark=ri["benchmark"],
            symbols_path="/data/qlib_data/symbols",
            ohlcv_fields=dict(_DEFAULT_OHLCV),
            tech_fields=dict(_DEFAULT_TECH),
            prediction_pools_dir=_resolve_path(default_pred_pools) if default_pred_pools else "",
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


PREDICTION_POOL_PREFIX = "pred:"
_PREDICTION_POOL_FILE_RE = re.compile(
    r"^(?:predictions_)?(\d{4}-\d{2}-\d{2}|\d{8})\.csv$",
    re.IGNORECASE,
)


def is_prediction_pool(market: str) -> bool:
    return isinstance(market, str) and market.startswith(PREDICTION_POOL_PREFIX)


def prediction_pool_name(market: str) -> Optional[str]:
    """Extract and validate the subdirectory name from a `pred:<name>` market id."""
    if not is_prediction_pool(market):
        return None
    name = market[len(PREDICTION_POOL_PREFIX) :].strip()
    if not name or name in (".", "..") or "/" in name or "\\" in name or "\x00" in name:
        return None
    return name


def parse_prediction_file_date(filename: str) -> Optional[str]:
    """Extract normalized YYYY-MM-DD date from a prediction CSV filename."""
    match = _PREDICTION_POOL_FILE_RE.match(filename)
    if not match:
        return None
    raw = match.group(1)
    normalized = f"{raw[:4]}-{raw[4:6]}-{raw[6:8]}" if len(raw) == 8 else raw
    try:
        datetime.strptime(normalized, "%Y-%m-%d")
    except ValueError:
        return None
    return normalized


def _resolve_pool_subdir(pools_dir: str | Path, pool_name: str) -> Optional[Path]:
    if not pools_dir or not pool_name:
        return None
    root = Path(pools_dir).expanduser()
    if not root.is_dir():
        return None
    try:
        root_resolved = root.resolve()
        candidate = (root / pool_name).resolve()
        if candidate.parent != root_resolved or not candidate.is_dir():
            return None
    except OSError:
        return None
    return candidate


def list_prediction_pool_files(pools_dir: str | Path, pool_name: str) -> list[tuple[str, Path]]:
    """Return dated prediction CSV files in a pool directory, newest first."""
    subdir = _resolve_pool_subdir(pools_dir, pool_name)
    if subdir is None:
        return []
    by_date: dict[str, Path] = {}
    try:
        entries = list(subdir.iterdir())
    except OSError:
        return []
    for entry in sorted(entries, key=lambda p: p.name):
        if not entry.is_file():
            continue
        file_date = parse_prediction_file_date(entry.name)
        if not file_date:
            continue
        existing = by_date.get(file_date)
        # Prefer canonical `predictions_YYYY-MM-DD.csv` when multiple patterns share a date.
        if existing is None or (
            entry.name.lower().startswith("predictions_")
            and not existing.name.lower().startswith("predictions_")
        ):
            by_date[file_date] = entry
    return sorted(by_date.items(), key=lambda item: item[0], reverse=True)


def list_prediction_pools(pools_dir: str | Path) -> list[str]:
    """Scan direct subdirectories that contain at least one dated prediction CSV."""
    if not pools_dir:
        return []
    root = Path(pools_dir).expanduser()
    if not root.is_dir():
        return []
    pools: list[str] = []
    try:
        entries = sorted(root.iterdir(), key=lambda p: p.name)
    except OSError:
        return []
    for entry in entries:
        if entry.name.startswith(".") or not entry.is_dir():
            continue
        if list_prediction_pool_files(root, entry.name):
            pools.append(entry.name)
    return pools


def resolve_prediction_pool_file(
    pools_dir: str | Path,
    pool_name: str,
    pred_date: Optional[str] = None,
) -> tuple[str, Optional[Path], list[str]]:
    """Select the CSV file for a prediction pool and date.

    Returns (resolved_date, resolved_path, available_dates_desc).
    If `pred_date` is omitted, selects the latest file. If `pred_date` is
    specified, prefers an exact match, then the latest file <= `pred_date`,
    and finally falls back to the latest available file.
    """
    files = list_prediction_pool_files(pools_dir, pool_name)
    if not files:
        return "", None, []
    available = [d for d, _ in files]
    if pred_date:
        by_date = dict(files)
        if pred_date in by_date:
            return pred_date, by_date[pred_date], available
        for d, path in files:
            if d <= pred_date:
                return d, path, available
    latest_date, latest_path = files[0]
    return latest_date, latest_path, available


def _parse_optional_float(value) -> Optional[float]:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        number = float(text)
    except (TypeError, ValueError):
        return None
    return None if not math.isfinite(number) else number


def read_prediction_pool_csv(path: Path) -> list[dict]:
    """Read symbols from a prediction CSV preserving the exact row order."""
    if not path.is_file():
        return []
    rows: list[dict] = []
    seen: set[str] = set()
    with path.open(encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        if not reader.fieldnames:
            return []
        field_map = {name.strip().lower(): name for name in reader.fieldnames if name}
        symbol_col = next(
            (field_map[key] for key in ("code", "symbol", "instrument", "ts_code") if key in field_map),
            None,
        )
        if not symbol_col:
            return []
        name_col = field_map.get("name")
        industry_col = field_map.get("industry_code")
        rank_col = field_map.get("rank")
        score_col = field_map.get("score")
        action_col = field_map.get("action")
        for raw in reader:
            symbol = (raw.get(symbol_col) or "").strip().upper()
            if not symbol or symbol in seen:
                continue
            seen.add(symbol)
            order = len(rows) + 1
            rank_val = _parse_optional_float(raw.get(rank_col)) if rank_col else None
            if rank_val is not None and rank_val.is_integer():
                rank_out: Optional[int | float] = int(rank_val)
            else:
                rank_out = rank_val
            rows.append(
                {
                    "symbol": symbol,
                    "name": (raw.get(name_col) or "").strip() if name_col else "",
                    "industry_code": (raw.get(industry_col) or "").strip() if industry_col else "",
                    "pred_order": order,
                    "pred_rank": rank_out,
                    "pred_score": _parse_optional_float(raw.get(score_col)) if score_col else None,
                    "pred_action": (raw.get(action_col) or "").strip() if action_col else "",
                }
            )
    return rows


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
    pred_root = getattr(config, "prediction_pools_dir", "")
    if pred_root:
        for pool_name in list_prediction_pools(pred_root):
            market_id = f"{PREDICTION_POOL_PREFIX}{pool_name}"
            if market_id not in markets:
                markets.append(market_id)
            labels[market_id] = f"预测 · {pool_name}"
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
