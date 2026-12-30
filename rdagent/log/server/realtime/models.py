"""Data models, state containers, exceptions, and shared CYQ kernel bindings for real-time overlay."""

from __future__ import annotations

from dataclasses import dataclass, field
import math
import os
from pathlib import Path
import sys
from typing import Any

import numpy as np


class RealtimeDataError(RuntimeError):
    """Base error raised when real-time overlay encounters missing or inconsistent authoritative data."""


class RealtimeDataContinuityError(RealtimeDataError):
    """Raised when local Qlib disk calendar is missing intermediate trading days or today is not an active session."""


class RealtimeDataIntegrityError(RealtimeDataError):
    """Raised when required disk checkpoints, historical tails, quote clocks, snapshots, or live share data are invalid."""


def _ensure_qlib_tools_importable() -> None:
    """Ensure the sibling ``qlib`` repository is on ``sys.path`` so ``tools.data.cyq`` is importable."""
    try:
        import tools.data.cyq.engine  # noqa: F401
        return
    except ImportError:
        pass

    candidates: list[Path] = []
    env_root = os.environ.get("QLIB_REPO_ROOT", "").strip()
    if env_root:
        candidates.append(Path(env_root).expanduser())
    # Default workspace layout: /home/projects/RD-Agent -> /home/projects/qlib
    repo_parent = Path(__file__).resolve().parents[5]
    candidates.append(repo_parent / "qlib")

    for cand in candidates:
        if (cand / "tools" / "data" / "cyq" / "engine.py").is_file():
            cand_str = str(cand)
            if cand_str not in sys.path:
                sys.path.insert(0, cand_str)
            return

    raise ImportError(
        "Cannot import authoritative CYQ kernel 'tools.data.cyq'; set PYTHONPATH or QLIB_REPO_ROOT to the qlib repo."
    )


_ensure_qlib_tools_importable()

from tools.data.cfg.cyq_sources import (  # noqa: E402
    CYQScaleSpec as ScaleSpec,
    DEFAULT_CYQ_SCALES as CYQ_SCALES,
    DEFAULT_LOG_STEP,
    DEFAULT_TRI_WEIGHT,
)
from tools.data.cyq.engine import (  # noqa: E402
    CHECKPOINT_VERSION,
    CYQ_VALUE_COLUMNS as EQUITY_CYQ_COLUMNS,
    CYQMultiScaleState,
    CYQScaleState as ScaleState,
    INDEX_CYQ_CHIP_COLUMNS as INDEX_CYQ_COLUMNS,
    INDEX_CYQ_TURNOVER_COLUMNS as INDEX_TURNOVER_COLUMNS,
    config_for_region,
)
from tools.data.cyq.index_engine import (  # noqa: E402
    REL_MAX_IDX,
    REL_MIN_IDX,
    REL_N_BINS,
    REL_ZERO_POS,
    ConstituentRealtimeSample,
    UnitRelativeProjection,
)


def expected_cyq_config_hash(region: str = "cn") -> str:
    """Return authoritative ``config_hash`` expected for persisted CYQ checkpoints in ``region``."""
    return str(config_for_region(region.lower()).config_hash)


def cyq_scales_for_region(region: str = "cn") -> tuple[ScaleSpec, ...]:
    """Return authoritative multi-scale CYQ specs configured for ``region``."""
    return tuple(config_for_region(region.lower()).scales)


@dataclass(frozen=True)
class TDXShareCapitalRecord:
    """Live daily share capital, valuation, and 5d volume base fetched directly from Tongdaxin.

    Units:
      - ``total_share_wan``, ``float_share_wan``, ``free_share_wan``: ``万股``
      - ``pe_ttm_prev``: previous-close ``PE_TTM`` from TDX ``zhb.zip`` (``> 0`` profitable, ``<= 0`` loss-making)
      - ``bps_yuan``: common-equity book value per share (``FINANCE(34)`` / ``mei_gu_jing_zi_chan``) in ``元/股``
        from TDX ``0x0010`` finance snapshot (excludes perpetual bonds & preferred stock; ``<= 0`` -> ``NaN`` PB)
      - ``vol_ratio_base_hand_per_min``: official 5-day average volume in ``手/分钟`` from TDX ``0x044e`` code table
    """

    total_share_wan: float
    float_share_wan: float
    free_share_wan: float
    share_source: str = "tdx"
    pe_ttm_prev: float = float("nan")
    bps_yuan: float = float("nan")
    vol_ratio_base_hand_per_min: float = float("nan")

    @property
    def is_cacheable_valid(self) -> bool:
        """True strictly when all three share-capital fields are finite and positive."""
        return (
            math.isfinite(self.total_share_wan)
            and self.total_share_wan > 0.0
            and math.isfinite(self.float_share_wan)
            and self.float_share_wan > 0.0
            and math.isfinite(self.free_share_wan)
            and self.free_share_wan > 0.0
        )


@dataclass
class StockCheckpoint:
    """Read-only per-symbol Markov CYQ checkpoint projection for real-time 1-day advancement."""

    symbol: str
    last_date: str
    scale_K: float
    last_free_share: float
    last_float_share: float
    last_total_share: float
    last_share_factor: float
    scales: dict[str, ScaleState]
    version: int = CHECKPOINT_VERSION
    config_hash: str = ""
    region: str = "cn"
    last_cal_pos: int = -1
    last_traded_pos: int = -1
    _arrays_verified: bool = field(default=False, repr=False, compare=False)

    @classmethod
    def from_cyq_state(cls, state: CYQMultiScaleState) -> StockCheckpoint:
        return cls(
            symbol=state.symbol,
            last_date=state.last_date,
            scale_K=state.scale_K,
            last_free_share=state.last_free_share,
            last_float_share=state.last_float_share,
            last_total_share=state.last_total_share,
            last_share_factor=state.last_share_factor,
            scales=state.scales,
            version=CHECKPOINT_VERSION,
            config_hash=state.config_hash,
            region=state.region,
            last_cal_pos=state.last_cal_pos,
            last_traded_pos=state.last_traded_pos,
        )


@dataclass
class SymbolDiskBaseline:
    """Read-only historical tail & valuation/share anchors loaded from disk Qlib bins."""

    symbol: str
    is_index: bool
    last_close_qlib: float
    last_factor: float
    last_adjclose: float
    last_free_share: float
    last_float_share: float
    last_total_share: float
    last_total_mv: float
    last_circ_mv: float
    last_pe_ttm: float
    last_pb: float
    last_ps_ttm: float
    last_dv_ttm: float
    last_dv_ratio: float
    last_his_low_qlib: float
    last_his_high_qlib: float
    mean_5d_vol_shares: float
    tails: dict[str, np.ndarray] = field(default_factory=dict)
    ckpt: StockCheckpoint | None = None
    last_traded_cal_pos: int = -1
    last_traded_date: str = ""
    loaded_tail_lens: dict[str, int] = field(default_factory=dict)
    ckpt_path: Path | None = None
    last_ps: float = float("nan")


@dataclass
class DiskBaselineSnapshot:
    """Immutable disk baseline cache invalidated when ``calendars/day.txt`` or ``state/cyq_daily`` changes."""

    disk_last_date: str
    cal_len: int
    day_txt_mtime_ns: int
    data_root: Path
    baselines: dict[str, SymbolDiskBaseline]
    index_pools: dict[str, list[str]]
    mkt_dir: Path | None = None
    ckpt_dir: Path | None = None
    ckpt_dir_mtime_ns: int = 0
    expected_config_hash: str = ""
    missing_symbols: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class EquityAdjustmentResult:
    """Resolved intraday adjustment factor, TDX live share capital, turnover fractions, and HFQ scale."""

    ex_ratio: float
    factor: float
    adjclose: float
    price_ratio: float
    eff_total_share: float
    eff_float_share: float
    eff_free_share: float
    turnover_total_frac: float
    turnover_free_frac: float
    scale_K: float


@dataclass(frozen=True)
class TDXBatchFetchResult:
    """Result of a rotated TDX snapshot + share-capital/valuation batch fetch for one intraday refresh."""

    trade_date: str
    quote_clock: str
    snaps_by_sym: dict[str, Any]
    selected_hosts: list[str]
    healthy_total: int
    up_to_date: bool = False
    shares_by_sym: dict[str, TDXShareCapitalRecord] = field(default_factory=dict)
    active_equity_syms: frozenset[str] = field(default_factory=frozenset)


def tdx_recoverable_errors() -> tuple[type[BaseException], ...]:
    """Specific transport/protocol exception tuple for Tongdaxin sockets & ``eltdx`` client calls.

    Note: ``RealtimeDataError`` inherits from ``RuntimeError``; callers catching
    ``tdx_recoverable_errors()`` must re-raise ``RealtimeDataError`` immediately
    so data continuity/integrity errors fail fast without server-slice retries.
    """
    base: tuple[type[BaseException], ...] = (OSError, TimeoutError, EOFError, ValueError, RuntimeError)
    try:
        from eltdx.exceptions import EltdxError

        return (*base, EltdxError)
    except ImportError:
        return base
