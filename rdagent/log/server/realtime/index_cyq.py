"""Benchmark index CYQ & turnover bridge delegating directly to ``tools.data.cyq.index_engine``."""

from __future__ import annotations

import math

from rdagent.log.server.realtime.models import (
    CYQ_SCALES,
    DEFAULT_LOG_STEP,
    ConstituentRealtimeSample,
    ScaleState,
    SymbolDiskBaseline,
    UnitRelativeProjection,
)
from tools.data.cyq.index_engine import (
    project_stock_scale_unit,
    synthesize_index_cyq_from_samples,
    synthesize_index_turnover_from_samples,
)


def synthesize_index_cyq_one_day(
    constituents: list[str],
    stock_states_by_sym: dict[str, dict[str, ScaleState]],
    stock_close_hfq_by_sym: dict[str, float],
    stock_free_mv_by_sym: dict[str, float],
    index_close_qlib: float,
    index_his_low_qlib: float,
    index_his_high_qlib: float,
    step: float = DEFAULT_LOG_STEP,
    preprojected: dict[tuple[str, str], UnitRelativeProjection] | None = None,
) -> dict[str, float]:
    """Compatibility wrapper converting per-symbol dicts into ``ConstituentRealtimeSample`` records."""
    samples: dict[str, ConstituentRealtimeSample] = {}
    for sym in constituents:
        su = sym.strip().upper()
        states = stock_states_by_sym.get(su)
        if not states:
            continue
        samples[su] = ConstituentRealtimeSample(
            symbol=su,
            traded=True,
            close_hfq=stock_close_hfq_by_sym.get(su, float("nan")),
            free_mv=stock_free_mv_by_sym.get(su, float("nan")),
            scale_states=states,
        )
    return synthesize_index_cyq_from_samples(
        constituents,
        samples,
        index_close_qlib=index_close_qlib,
        index_his_low_qlib=index_his_low_qlib,
        index_his_high_qlib=index_his_high_qlib,
        scales=CYQ_SCALES,
        step=step,
        preprojected=preprojected,
    )


def synthesize_index_turnover_one_day(
    constituents: list[str],
    raw_rows: dict[str, dict[str, float]],
    stock_float_sh_by_sym: dict[str, float],
    stock_free_sh_by_sym: dict[str, float],
    baselines: dict[str, SymbolDiskBaseline],
) -> dict[str, float]:
    """Compatibility wrapper converting per-symbol dicts into ``ConstituentRealtimeSample`` records."""
    samples: dict[str, ConstituentRealtimeSample] = {}
    for sym in constituents:
        su = sym.strip().upper()
        r = raw_rows.get(su)
        if r is not None:
            v_q = r.get("volume", float("nan"))
            fac = r.get("factor", float("nan"))
            if math.isfinite(v_q) and v_q > 0.0 and math.isfinite(fac) and fac > 0.0:
                samples[su] = ConstituentRealtimeSample(
                    symbol=su,
                    traded=True,
                    vol_shares=v_q * fac,
                    eff_float_share=stock_float_sh_by_sym.get(su, float("nan")),
                    eff_free_share=stock_free_sh_by_sym.get(su, float("nan")),
                )
                continue
        bl = baselines.get(su)
        if bl is not None:
            samples[su] = ConstituentRealtimeSample(
                symbol=su,
                traded=False,
                eff_float_share=bl.last_float_share,
                eff_free_share=bl.last_free_share,
            )
    return synthesize_index_turnover_from_samples(constituents, samples)


__all__ = [
    "project_stock_scale_unit",
    "synthesize_index_cyq_from_samples",
    "synthesize_index_turnover_from_samples",
    "synthesize_index_cyq_one_day",
    "synthesize_index_turnover_one_day",
]
