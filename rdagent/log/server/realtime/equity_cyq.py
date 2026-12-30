"""Equity single-session CYQ bridge delegating directly to ``tools.data.cyq.engine``."""

from __future__ import annotations

from rdagent.log.server.realtime.models import (
    CYQ_SCALES,
    DEFAULT_LOG_STEP,
    DEFAULT_TRI_WEIGHT,
    ScaleSpec,
    ScaleState,
    StockCheckpoint,
)
from tools.data.cyq.engine import (
    advance_cyq_multiscale_one_day,
    advance_scale_one_day as _engine_advance_scale_one_day,
)


def advance_scale_one_day(
    st: ScaleState | None,
    spec: ScaleSpec,
    lo: float,
    hi: float,
    cl: float,
    vw: float,
    turnover_frac: float,
    step: float = DEFAULT_LOG_STEP,
    tri_weight: float = DEFAULT_TRI_WEIGHT,
) -> tuple[ScaleState, tuple[float, float, float, float, float, float, float]]:
    """Advance one CYQ decay scale by 1 session via the authoritative ``tools.data.cyq.engine`` kernel."""
    return _engine_advance_scale_one_day(
        st,
        spec,
        lo,
        hi,
        cl,
        vw,
        turnover_frac,
        step=step,
        tri_weight=tri_weight,
    )


def advance_stock_multiscale_one_day(
    ckpt: StockCheckpoint | None,
    low_qlib: float,
    high_qlib: float,
    close_qlib: float,
    vwap_qlib: float,
    turnover_frac: float,
    scale_K: float,
    *,
    scales: tuple[ScaleSpec, ...] | None = None,
) -> tuple[dict[str, float], dict[str, ScaleState]]:
    """Advance all configured CYQ scales by 1 session via ``tools.data.cyq.engine.advance_cyq_multiscale_one_day``."""
    return advance_cyq_multiscale_one_day(
        scale_states=ckpt.scales if ckpt is not None else None,
        low_qlib=low_qlib,
        high_qlib=high_qlib,
        close_qlib=close_qlib,
        vwap_qlib=vwap_qlib,
        turnover_frac=turnover_frac,
        scale_K=scale_K,
        scales=scales if scales is not None else CYQ_SCALES,
        step=DEFAULT_LOG_STEP,
        tri_weight=DEFAULT_TRI_WEIGHT,
    )
