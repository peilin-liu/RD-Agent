"""Modular in-memory Tongdaxin (TDX) real-time market data & unified CYQ overlay package."""

from __future__ import annotations

from rdagent.log.server.realtime.adjustment import (
    build_equity_qlib_row,
    build_index_qlib_row,
    build_index_qlib_row as _build_index_qlib_row,
    harmonize_szse_index_volume,
    qlib_symbol_to_tdx,
    resolve_equity_adjustment_and_shares,
    synthesize_index_bar_from_constituents,
    synthesize_index_bar_from_samples,
    tdx_to_qlib_symbol,
)
from rdagent.log.server.realtime.baseline import (
    ensure_baseline_rolling_tails,
    load_disk_baseline_snapshot,
    load_stock_checkpoint_readonly,
    read_bin_tail,
    require_valid_stock_checkpoint,
    validate_stock_checkpoint,
    verify_all_equity_checkpoints,
)
from rdagent.log.server.realtime.calendar import (
    SHANGHAI_TZ,
    detect_tdx_trade_date,
    elapsed_trading_minutes,
    parse_quote_clock,
    resolve_dominant_session_quote_time,
    verify_trading_day_continuity,
)
from rdagent.log.server.realtime.equity_cyq import (
    advance_scale_one_day,
    advance_stock_multiscale_one_day,
)
from rdagent.log.server.realtime.expressions import (
    evaluate_expression_for_today,
    evaluate_expression_frame,
    extract_rolling_requirements,
)
from rdagent.log.server.realtime.index_cyq import (
    project_stock_scale_unit,
    synthesize_index_cyq_from_samples,
    synthesize_index_cyq_one_day,
    synthesize_index_turnover_from_samples,
    synthesize_index_turnover_one_day,
)
from rdagent.log.server.realtime.models import (
    CHECKPOINT_VERSION,
    CYQ_SCALES,
    DEFAULT_LOG_STEP,
    DEFAULT_TRI_WEIGHT,
    EQUITY_CYQ_COLUMNS,
    INDEX_CYQ_COLUMNS,
    INDEX_TURNOVER_COLUMNS,
    REL_MAX_IDX,
    REL_MIN_IDX,
    REL_N_BINS,
    REL_ZERO_POS,
    ConstituentRealtimeSample,
    DiskBaselineSnapshot,
    EquityAdjustmentResult,
    RealtimeDataContinuityError,
    RealtimeDataError,
    RealtimeDataIntegrityError,
    ScaleSpec,
    ScaleState,
    StockCheckpoint,
    SymbolDiskBaseline,
    TDXBatchFetchResult,
    TDXShareCapitalRecord,
    UnitRelativeProjection,
    expected_cyq_config_hash,
)
from rdagent.log.server.realtime.overlay import (
    PriceAnchorStore,
    RealtimeMemoryOverlay,
    RealtimePublishedView,
    build_published_view,
)
from rdagent.log.server.realtime.hk_service import build_hk_realtime_overlay
from rdagent.log.server.realtime.service import build_cn_realtime_overlay


def build_realtime_overlay(**kwargs):
    """Unified multi-market entry point dispatching CN (7709) and HK (7727) realtime overlays."""
    reg = str(kwargs.get("region", "")).strip().lower()
    if reg == "cn":
        return build_cn_realtime_overlay(**kwargs)
    if reg == "hk":
        return build_hk_realtime_overlay(**kwargs)
    raise ValueError(f"通达信实时行情与自算筹码当前仅支持 CN/HK 市场 (当前: {kwargs.get('region')})")
from rdagent.log.server.realtime.tdx_provider import (
    DEFAULT_TDX_SERVERS_CACHE_PATH,
    GLOBAL_TDX_ROTATOR,
    TDXServerRotator,
    fetch_csindex_realtime_quote,
    fetch_tdx_intraday_1m_bars,
    fetch_tdx_snapshots_with_failover,
    parse_tdx_connect_cfg,
    parse_tdx_connect_cfg_entries,
)

__all__ = [
    "CHECKPOINT_VERSION",
    "CYQ_SCALES",
    "DEFAULT_LOG_STEP",
    "DEFAULT_TDX_SERVERS_CACHE_PATH",
    "DEFAULT_TRI_WEIGHT",
    "EQUITY_CYQ_COLUMNS",
    "GLOBAL_TDX_ROTATOR",
    "INDEX_CYQ_COLUMNS",
    "INDEX_TURNOVER_COLUMNS",
    "PriceAnchorStore",
    "REL_MAX_IDX",
    "REL_MIN_IDX",
    "REL_N_BINS",
    "REL_ZERO_POS",
    "RealtimeDataContinuityError",
    "RealtimeDataError",
    "RealtimeDataIntegrityError",
    "RealtimeMemoryOverlay",
    "RealtimePublishedView",
    "SHANGHAI_TZ",
    "ScaleSpec",
    "ScaleState",
    "StockCheckpoint",
    "SymbolDiskBaseline",
    "DiskBaselineSnapshot",
    "ConstituentRealtimeSample",
    "EquityAdjustmentResult",
    "TDXBatchFetchResult",
    "TDXShareCapitalRecord",
    "TDXServerRotator",
    "UnitRelativeProjection",
    "_build_index_qlib_row",
    "advance_scale_one_day",
    "advance_stock_multiscale_one_day",
    "build_cn_realtime_overlay",
    "build_hk_realtime_overlay",
    "build_realtime_overlay",
    "build_equity_qlib_row",
    "build_index_qlib_row",
    "build_published_view",
    "detect_tdx_trade_date",
    "elapsed_trading_minutes",
    "ensure_baseline_rolling_tails",
    "evaluate_expression_for_today",
    "evaluate_expression_frame",
    "expected_cyq_config_hash",
    "extract_rolling_requirements",
    "fetch_csindex_realtime_quote",
    "fetch_tdx_intraday_1m_bars",
    "fetch_tdx_snapshots_with_failover",
    "harmonize_szse_index_volume",
    "load_disk_baseline_snapshot",
    "load_stock_checkpoint_readonly",
    "parse_quote_clock",
    "parse_tdx_connect_cfg",
    "parse_tdx_connect_cfg_entries",
    "project_stock_scale_unit",
    "qlib_symbol_to_tdx",
    "read_bin_tail",
    "require_valid_stock_checkpoint",
    "resolve_dominant_session_quote_time",
    "resolve_equity_adjustment_and_shares",
    "synthesize_index_bar_from_constituents",
    "synthesize_index_bar_from_samples",
    "synthesize_index_cyq_from_samples",
    "synthesize_index_cyq_one_day",
    "synthesize_index_turnover_from_samples",
    "synthesize_index_turnover_one_day",
    "tdx_to_qlib_symbol",
    "validate_stock_checkpoint",
    "verify_all_equity_checkpoints",
    "verify_trading_day_continuity",
]
