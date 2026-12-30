"""Symbol mapping, factor & TDX share/valuation resolution, and equity/index Qlib bar construction."""

from __future__ import annotations

from collections.abc import Sequence
import math
from typing import Any

import numpy as np

from rdagent.log.server.realtime.models import (
    ConstituentRealtimeSample,
    EquityAdjustmentResult,
    RealtimeDataIntegrityError,
    SymbolDiskBaseline,
    TDXShareCapitalRecord,
)


def qlib_symbol_to_tdx(symbol: str) -> str | None:
    """Convert Qlib/Tushare symbol ``002241.SZ`` -> ``sz002241`` (SH/SZ/BJ only)."""
    parts = symbol.strip().upper().split(".")
    if len(parts) != 2:
        return None
    code, ext = parts
    if ext in ("SH", "SZ", "BJ") and len(code) == 6 and code.isdigit():
        return f"{ext.lower()}{code}"
    return None


def tdx_to_qlib_symbol(full_code: str) -> str | None:
    """Convert TDX full code ``sz002241`` -> ``002241.SZ``."""
    fc = full_code.strip().lower()
    if len(fc) == 8 and fc[:2] in ("sh", "sz", "bj") and fc[2:].isdigit():
        return f"{fc[2:]}.{fc[:2].upper()}"
    return None


def resolve_equity_adjustment_and_shares(
    *,
    close_nom: float,
    pre_nom: float,
    vol_shares: float,
    bl: SymbolDiskBaseline | None,
    tdx_shares: TDXShareCapitalRecord | None = None,
    symbol: str = "",
) -> EquityAdjustmentResult:
    """Resolve intraday XD/XR price factor, TDX live share capital (万股), turnover fractions, and CYQ ``scale_K``."""
    sym_label = symbol or (bl.symbol if bl is not None else "UNKNOWN")
    if bl is not None and math.isfinite(bl.last_factor) and bl.last_factor > 0.0:
        prev_nom_close = bl.last_close_qlib / bl.last_factor
        if pre_nom > 0.0 and prev_nom_close > 0.0 and abs(prev_nom_close - pre_nom) > 0.006:
            ex_ratio = prev_nom_close / pre_nom
        else:
            ex_ratio = 1.0
        factor_t = bl.last_factor * ex_ratio
        if math.isfinite(bl.last_adjclose) and bl.last_adjclose > 0.0 and pre_nom > 0.0:
            adjclose_t = bl.last_adjclose * (close_nom / pre_nom)
        else:
            adjclose_t = close_nom * factor_t
    else:
        ex_ratio = 1.0
        factor_t = 1.0
        adjclose_t = close_nom

    price_ratio = (close_nom / pre_nom) if pre_nom > 0.0 else 1.0
    is_ex_date = abs(ex_ratio - 1.0) > 1e-5

    if tdx_shares is not None:
        eff_total_sh = tdx_shares.total_share_wan
        eff_float_sh = tdx_shares.float_share_wan
        eff_free_sh = tdx_shares.free_share_wan
        if not (math.isfinite(eff_float_sh) and eff_float_sh > 0.0):
            raise RealtimeDataIntegrityError(
                f"通达信返回的标的 {sym_label} 流通股本无效 ({eff_float_sh})，拒绝自行推算股本。"
            )
        if not (math.isfinite(eff_free_sh) and eff_free_sh > 0.0):
            if is_ex_date or bl is not None:
                raise RealtimeDataIntegrityError(
                    f"通达信返回的标的 {sym_label} 自由流通股本缺失 ({eff_free_sh})，拒绝自行填充或推算。"
                )
            eff_free_sh = eff_float_sh
    else:
        if is_ex_date:
            raise RealtimeDataIntegrityError(
                f"标的 {sym_label} 当日发生除权除息 (ex_ratio={ex_ratio:.6f}) 但缺少通达信实时股本数据，禁止自行推算除权后股本。"
            )
        if bl is not None:
            eff_total_sh = bl.last_total_share
            eff_float_sh = bl.last_float_share
            eff_free_sh = bl.last_free_share
        else:
            raise RealtimeDataIntegrityError(
                f"新上市标的 {sym_label} 缺少通达信实时股本数据，无法计算实时换手率与筹码。"
            )

    turnover_total_frac = (
        vol_shares / (eff_float_sh * 1e4)
        if (math.isfinite(eff_float_sh) and eff_float_sh > 0.0)
        else float("nan")
    )
    turnover_free_frac = (
        vol_shares / (eff_free_sh * 1e4)
        if (math.isfinite(eff_free_sh) and eff_free_sh > 0.0)
        else turnover_total_frac
    )

    ckpt = bl.ckpt if bl is not None else None
    scale_K = (
        ckpt.scale_K
        if (ckpt is not None and math.isfinite(ckpt.scale_K) and ckpt.scale_K > 0.0)
        else (
            (bl.last_adjclose / bl.last_close_qlib)
            if (bl is not None and math.isfinite(bl.last_adjclose) and bl.last_adjclose > 0 and bl.last_close_qlib > 0)
            else 1.0
        )
    )

    return EquityAdjustmentResult(
        ex_ratio=ex_ratio,
        factor=factor_t,
        adjclose=adjclose_t,
        price_ratio=price_ratio,
        eff_total_share=eff_total_sh,
        eff_float_share=eff_float_sh,
        eff_free_share=eff_free_sh,
        turnover_total_frac=turnover_total_frac,
        turnover_free_frac=turnover_free_frac,
        scale_K=scale_K,
    )


def build_equity_qlib_row(
    *,
    open_nom: float,
    high_nom: float,
    low_nom: float,
    close_nom: float,
    pre_nom: float,
    vol_shares: float,
    amount_yuan: float,
    el_mins: float,
    adj: EquityAdjustmentResult,
    bl: SymbolDiskBaseline | None,
    tdx_shares: TDXShareCapitalRecord | None = None,
) -> dict[str, float]:
    """Build a Qlib-normalized daily bar row preferring direct Tongdaxin share capital, volume_ratio, PE, and PB."""
    factor_t = adj.factor
    amount_qlib = amount_yuan / 1000.0  # 千元
    pct_chg = ((close_nom / pre_nom) - 1.0) * 100.0 if pre_nom > 0.0 else 0.0
    vol_qlib = vol_shares / factor_t

    # 1. Volume ratio: directly from TDX 0x044e volume_ratio_base (手/分钟), falling back to disk 5d avg only in unit tests
    vol_ratio = float("nan")
    if el_mins > 0.0:
        if (
            tdx_shares is not None
            and math.isfinite(tdx_shares.vol_ratio_base_hand_per_min)
            and tdx_shares.vol_ratio_base_hand_per_min > 0.0
        ):
            vol_hands = vol_shares / 100.0
            vol_ratio = (vol_hands / el_mins) / tdx_shares.vol_ratio_base_hand_per_min
        elif bl is not None and math.isfinite(bl.mean_5d_vol_shares) and bl.mean_5d_vol_shares > 0.0:
            vol_ratio = (vol_shares / el_mins) / (bl.mean_5d_vol_shares / 240.0)

    # 2. Market cap (万元): directly from TDX live share capital (万股) * close_nom
    total_mv = (
        (adj.eff_total_share * close_nom)
        if (math.isfinite(adj.eff_total_share) and adj.eff_total_share > 0.0)
        else float("nan")
    )
    circ_mv = (
        (adj.eff_float_share * close_nom)
        if (math.isfinite(adj.eff_float_share) and adj.eff_float_share > 0.0)
        else float("nan")
    )

    # 3. PE_TTM & PB: directly from TDX zhb.zip pe_ttm & TDX 0x0010 mei_gu_jing_zi_chan (FINANCE(34) common-equity BPS; <= 0 -> NaN!)
    p_ratio = adj.price_ratio
    if tdx_shares is not None and math.isfinite(tdx_shares.pe_ttm_prev):
        pe_ttm = (tdx_shares.pe_ttm_prev * p_ratio) if tdx_shares.pe_ttm_prev > 0.0 else float("nan")
    elif bl is not None and math.isfinite(bl.last_pe_ttm) and bl.last_pe_ttm > 0.0:
        pe_ttm = bl.last_pe_ttm * p_ratio
    else:
        pe_ttm = float("nan")

    if tdx_shares is not None and math.isfinite(tdx_shares.bps_yuan):
        if tdx_shares.bps_yuan > 0.0 and close_nom > 0.0:
            pb = close_nom / tdx_shares.bps_yuan
        else:
            pb = float("nan")
    elif bl is not None and math.isfinite(bl.last_pb) and bl.last_pb > 0.0:
        pb = bl.last_pb * p_ratio
    else:
        pb = float("nan")

    row: dict[str, float] = {
        "open": open_nom * factor_t,
        "high": high_nom * factor_t,
        "low": low_nom * factor_t,
        "close": close_nom * factor_t,
        "pre_close": pre_nom,
        "factor": factor_t,
        "adjclose": adj.adjclose,
        "pct_chg": pct_chg,
        "change": pct_chg / 100.0,
        "volume": vol_qlib,
        "amount": amount_qlib,
        "volume_ratio": vol_ratio,
        "dividends": 0.0,
        "total_share": adj.eff_total_share,
        "float_share": adj.eff_float_share,
        "free_share": adj.eff_free_share,
        "total_mv": total_mv,
        "circ_mv": circ_mv,
        "pe_ttm": pe_ttm,
        "pb": pb,
        "turnover": adj.turnover_total_frac,
        "turnover_rate_f": (
            adj.turnover_free_frac * 100.0 if math.isfinite(adj.turnover_free_frac) else float("nan")
        ),
    }

    if bl is not None:
        row["ps_ttm"] = (
            (bl.last_ps_ttm * p_ratio) if (math.isfinite(bl.last_ps_ttm) and bl.last_ps_ttm > 0.0) else float("nan")
        )
        row["dv_ttm"] = (
            (bl.last_dv_ttm / p_ratio)
            if (math.isfinite(bl.last_dv_ttm) and bl.last_dv_ttm >= 0.0 and p_ratio > 0.0)
            else float("nan")
        )
        row["dv_ratio"] = (
            (bl.last_dv_ratio / p_ratio)
            if (math.isfinite(bl.last_dv_ratio) and bl.last_dv_ratio >= 0.0 and p_ratio > 0.0)
            else float("nan")
        )
    return row


def build_index_qlib_row(
    *,
    open_nom: float,
    high_nom: float,
    low_nom: float,
    close_nom: float,
    pre_nom: float,
    vol_shares: float,
    amount_yuan: float,
    el_mins: float,
    bl_idx: SymbolDiskBaseline | None,
) -> dict[str, float]:
    """Build a Qlib-normalized daily bar row for an index (indices have no XD/XR adjustment)."""
    factor_t = (
        bl_idx.last_factor
        if (bl_idx is not None and math.isfinite(bl_idx.last_factor) and bl_idx.last_factor > 0.0)
        else 1.0
    )
    eff_pre = pre_nom
    if eff_pre <= 0.0 and bl_idx is not None and factor_t > 0.0 and math.isfinite(bl_idx.last_close_qlib):
        eff_pre = bl_idx.last_close_qlib / factor_t
    pct_chg = ((close_nom / eff_pre) - 1.0) * 100.0 if eff_pre > 0.0 else 0.0
    open_q = open_nom * factor_t
    high_q = max(high_nom, open_nom, close_nom) * factor_t
    low_q = min(low_nom, open_nom, close_nom) * factor_t
    close_q = close_nom * factor_t
    vol_q = (vol_shares / factor_t) if vol_shares > 0.0 else float("nan")
    amt_q = (amount_yuan / 1000.0) if amount_yuan > 0.0 else float("nan")
    vol_ratio = float("nan")
    if (
        vol_shares > 0.0
        and el_mins > 0.0
        and bl_idx is not None
        and math.isfinite(bl_idx.mean_5d_vol_shares)
        and bl_idx.mean_5d_vol_shares > 0.0
    ):
        vol_ratio = (vol_shares / el_mins) / (bl_idx.mean_5d_vol_shares / 240.0)

    return {
        "open": open_q,
        "high": high_q,
        "low": low_q,
        "close": close_q,
        "pre_close": eff_pre if eff_pre > 0.0 else close_nom,
        "factor": factor_t,
        "adjclose": close_nom,
        "pct_chg": pct_chg,
        "change": pct_chg / 100.0,
        "volume": vol_q,
        "amount": amt_q,
        "volume_ratio": vol_ratio,
        "dividends": 0.0,
    }


def harmonize_szse_index_volume(
    *,
    idx_sym: str,
    pool_members: list[str],
    idx_row: dict[str, float],
    samples_by_sym: dict[str, ConstituentRealtimeSample],
    bl_idx: SymbolDiskBaseline | None,
    session_el_mins: float,
) -> None:
    """Harmonize SZSE constituent index volume/amount when TDX reports whole-board volume (e.g. 399006.SZ)."""
    if not idx_sym.endswith(".SZ"):
        return
    fac_sz = idx_row["factor"]
    tdx_vol_sh = idx_row["volume"] * fac_sz
    if (
        bl_idx is None
        or not math.isfinite(bl_idx.mean_5d_vol_shares)
        or bl_idx.mean_5d_vol_shares <= 0.0
        or tdx_vol_sh <= 2.5 * bl_idx.mean_5d_vol_shares
    ):
        return

    c_vol = 0.0
    c_amt = 0.0
    for member in pool_members:
        sample = samples_by_sym.get(member.upper())
        if sample is not None and sample.traded:
            c_vol += sample.vol_shares
            c_amt += sample.amount_yuan
    if c_vol > 0.0:
        idx_row["volume"] = c_vol / fac_sz
        idx_row["amount"] = c_amt / 1000.0
        idx_row["volume_ratio"] = (c_vol / session_el_mins) / (bl_idx.mean_5d_vol_shares / 240.0)


def _normalize_constituent_1m_points(raw_pts: Sequence[Any]) -> list[tuple[Any, float, float]]:
    out: list[tuple[Any, float, float]] = []
    for idx, item in enumerate(raw_pts):
        if isinstance(item, (tuple, list)):
            if len(item) >= 3:
                t_key, op_v, cl_v = item[0], float(item[1]), float(item[2])
            elif len(item) == 2:
                t_key, cl_v = item[0], float(item[1])
                op_v = cl_v
            else:
                continue
        else:
            t_key = idx
            cl_v = float(item)
            op_v = cl_v
        if math.isfinite(cl_v) and cl_v > 0.0:
            eff_op = op_v if (math.isfinite(op_v) and op_v > 0.0) else cl_v
            out.append((t_key, eff_op, cl_v))
    return out


def _compute_synchronous_intraday_extrema(
    *,
    weighted_samples: list[tuple[ConstituentRealtimeSample, float]],
    prev_idx_nom: float,
    den_pre: float,
    open_nom: float,
    close_nom: float,
    intraday_1m_by_sym: dict[str, Sequence[Any]] | None,
    require_intraday_1m: bool,
    index_symbol: str,
) -> tuple[float, float]:
    """Reconstruct synchronous free-float MV-weighted 1m index curve I(t) to preserve real intraday high/low wicks."""
    if not intraday_1m_by_sym:
        if require_intraday_1m:
            raise RealtimeDataIntegrityError(
                f"合成指数 {index_symbol} 缺少成分股日内 1 分钟分时数据，拒绝使用开收盘价最大最小值替代日内高低点。"
            )
        return max(open_nom, close_nom), min(open_nom, close_nom)

    parsed_by_sym: dict[str, list[tuple[Any, float, float]]] = {}
    all_time_keys_set: set[Any] = set()
    covered_pre_mv = 0.0

    for sample, w_sh in weighted_samples:
        raw_seq = intraday_1m_by_sym.get(sample.symbol)
        if not raw_seq:
            continue
        pts = _normalize_constituent_1m_points(raw_seq)
        if not pts:
            continue
        parsed_by_sym[sample.symbol] = pts
        covered_pre_mv += w_sh * sample.pre_close_nom
        for t_key, _, _ in pts:
            all_time_keys_set.add(t_key)

    if not all_time_keys_set or covered_pre_mv <= 0.0:
        if require_intraday_1m:
            raise RealtimeDataIntegrityError(
                f"合成指数 {index_symbol} 未获取到任何有效成分股日内分时点，无法还原真实日内振幅。"
            )
        return max(open_nom, close_nom), min(open_nom, close_nom)

    if require_intraday_1m and (covered_pre_mv / den_pre) < 0.80:
        raise RealtimeDataIntegrityError(
            f"合成指数 {index_symbol} 成分股日内分时市值覆盖率不足 ({covered_pre_mv / den_pre:.1%} < 80%)，拒绝输出失真高低点。"
        )

    sorted_times = sorted(all_time_keys_set)
    time_to_slot = {t: i for i, t in enumerate(sorted_times)}
    n_slots = len(sorted_times)
    n_samples = len(weighted_samples)

    weights = np.empty(n_samples, dtype=np.float64)
    anchors = np.empty((n_samples, 1), dtype=np.float64)
    op_mat = np.full((n_samples, n_slots), np.nan, dtype=np.float64)
    cl_mat = np.full((n_samples, n_slots), np.nan, dtype=np.float64)

    for row_i, (sample, w_sh) in enumerate(weighted_samples):
        weights[row_i] = float(w_sh)
        anchors[row_i, 0] = float(sample.open_nom)
        pts = parsed_by_sym.get(sample.symbol)
        if pts:
            for t_key, op_v, cl_v in pts:
                slot = time_to_slot.get(t_key)
                if slot is not None:
                    op_mat[row_i, slot] = op_v
                    cl_mat[row_i, slot] = cl_v

    cl_ext = np.concatenate([anchors, cl_mat], axis=1)
    valid_ext = np.isfinite(cl_ext)
    slot_idx = np.where(valid_ext, np.arange(n_slots + 1, dtype=np.int64)[None, :], 0)
    ffill_idx = np.maximum.accumulate(slot_idx, axis=1)
    cl_ffilled = np.take_along_axis(cl_ext, ffill_idx, axis=1)

    prev_last_p = cl_ffilled[:, :-1]
    cl_final = cl_ffilled[:, 1:]
    valid_cl = valid_ext[:, 1:]
    op_final = np.where(valid_cl & np.isfinite(op_mat), op_mat, prev_last_p)

    num_open_curve = weights @ op_final
    num_close_curve = weights @ cl_final

    curve_open = prev_idx_nom * (num_open_curve / den_pre)
    curve_close = prev_idx_nom * (num_close_curve / den_pre)
    hi_nom = max(open_nom, close_nom, float(np.max(curve_open)), float(np.max(curve_close)))
    lo_nom = min(open_nom, close_nom, float(np.min(curve_open)), float(np.min(curve_close)))
    return hi_nom, lo_nom


def synthesize_index_bar_from_samples(
    *,
    constituents: list[str],
    samples_by_sym: dict[str, ConstituentRealtimeSample],
    bl_idx: SymbolDiskBaseline | None,
    intraday_1m_by_sym: dict[str, Sequence[Any]] | None = None,
    require_intraday_1m: bool = False,
) -> dict[str, float] | None:
    """Synthesize real-time index OHLCV from constituent free-float MV-weighted returns + synchronous 1m trajectory."""
    if (
        bl_idx is None
        or not math.isfinite(bl_idx.last_close_qlib)
        or bl_idx.last_close_qlib <= 0.0
        or not math.isfinite(bl_idx.last_factor)
        or bl_idx.last_factor <= 0.0
    ):
        return None
    prev_idx_nom = bl_idx.last_close_qlib / bl_idx.last_factor

    den_pre = 0.0
    num_open = 0.0
    num_close = 0.0
    vol_shares_sum = 0.0
    amount_yuan_sum = 0.0
    weighted_samples: list[tuple[ConstituentRealtimeSample, float]] = []

    for sym in constituents:
        sample = samples_by_sym.get(sym.upper())
        if sample is None or not sample.traded:
            continue
        if not (
            math.isfinite(sample.pre_close_nom)
            and sample.pre_close_nom > 0.0
            and math.isfinite(sample.open_nom)
            and sample.open_nom > 0.0
            and math.isfinite(sample.close_nom)
            and sample.close_nom > 0.0
        ):
            continue

        if math.isfinite(sample.vol_shares) and sample.vol_shares > 0.0:
            vol_shares_sum += sample.vol_shares
        if math.isfinite(sample.amount_yuan) and sample.amount_yuan > 0.0:
            amount_yuan_sum += sample.amount_yuan

        w_sh = sample.return_weight_shares
        if math.isfinite(w_sh) and w_sh > 0.0:
            den_pre += w_sh * sample.pre_close_nom
            num_open += w_sh * sample.open_nom
            num_close += w_sh * sample.close_nom
            weighted_samples.append((sample, w_sh))

    if not weighted_samples or den_pre <= 0.0:
        return None

    open_nom = prev_idx_nom * (num_open / den_pre)
    close_nom = prev_idx_nom * (num_close / den_pre)
    high_nom, low_nom = _compute_synchronous_intraday_extrema(
        weighted_samples=weighted_samples,
        prev_idx_nom=prev_idx_nom,
        den_pre=den_pre,
        open_nom=open_nom,
        close_nom=close_nom,
        intraday_1m_by_sym=intraday_1m_by_sym,
        require_intraday_1m=require_intraday_1m,
        index_symbol=bl_idx.symbol,
    )
    return {
        "open": open_nom,
        "high": high_nom,
        "low": low_nom,
        "close": close_nom,
        "pre_close": prev_idx_nom,
        "vol_shares": vol_shares_sum,
        "amount_yuan": amount_yuan_sum,
    }


def synthesize_index_bar_from_constituents(
    *,
    constituents: list[str],
    raw_rows: dict[str, dict[str, float]],
    stock_free_sh_by_sym: dict[str, float],
    bl_idx: SymbolDiskBaseline | None,
    intraday_1m_by_sym: dict[str, Sequence[Any]] | None = None,
    require_intraday_1m: bool = False,
) -> dict[str, float] | None:
    """Compatibility adapter converting raw dict rows into ``ConstituentRealtimeSample`` records."""
    samples: dict[str, ConstituentRealtimeSample] = {}
    for sym in constituents:
        su = sym.upper()
        r = raw_rows.get(su)
        if r is None:
            continue
        fac = r.get("factor", 0.0)
        if not (math.isfinite(fac) and fac > 0.0):
            continue
        v_q = r.get("volume", 0.0)
        a_q = r.get("amount", 0.0)
        samples[su] = ConstituentRealtimeSample(
            symbol=su,
            traded=True,
            open_nom=r["open"] / fac,
            close_nom=r["close"] / fac,
            pre_close_nom=r.get("pre_close", 0.0),
            vol_shares=(v_q * fac) if (math.isfinite(v_q) and v_q > 0.0) else 0.0,
            amount_yuan=(a_q * 1000.0) if (math.isfinite(a_q) and a_q > 0.0) else 0.0,
            eff_free_share=stock_free_sh_by_sym.get(su, float("nan")),
        )
    return synthesize_index_bar_from_samples(
        constituents=constituents,
        samples_by_sym=samples,
        bl_idx=bl_idx,
        intraday_1m_by_sym=intraday_1m_by_sym,
        require_intraday_1m=require_intraday_1m,
    )
