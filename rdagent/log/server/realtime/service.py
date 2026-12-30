"""Top-level orchestration service building an in-memory CN real-time market & CYQ overlay."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, time as dt_time
import math
from pathlib import Path
import time
from typing import Any

import numpy as np
import pandas as pd

from rdagent.log.server.realtime.adjustment import (
    build_equity_qlib_row,
    build_index_qlib_row,
    harmonize_szse_index_volume,
    qlib_symbol_to_tdx,
    resolve_equity_adjustment_and_shares,
    synthesize_index_bar_from_samples,
)
from rdagent.log.server.realtime.baseline import (
    ensure_baseline_rolling_tails,
    load_disk_baseline_snapshot,
    require_valid_stock_checkpoint,
    verify_all_equity_checkpoints,
)
from rdagent.log.server.realtime.calendar import (
    SHANGHAI_TZ,
    elapsed_trading_minutes,
    resolve_dominant_session_quote_time,
)
from rdagent.log.server.realtime.equity_cyq import advance_stock_multiscale_one_day
from rdagent.log.server.realtime.expressions import evaluate_expression_frame
from rdagent.log.server.realtime.index_cyq import (
    synthesize_index_cyq_from_samples,
    synthesize_index_turnover_from_samples,
)
from rdagent.log.server.realtime.models import (
    ConstituentRealtimeSample,
    DiskBaselineSnapshot,
    RealtimeDataIntegrityError,
    TDXShareCapitalRecord,
    UnitRelativeProjection,
)
from rdagent.log.server.realtime.overlay import RealtimeMemoryOverlay
from rdagent.log.server.realtime.tdx_provider import (
    GLOBAL_TDX_ROTATOR,
    TDXServerRotator,
    fetch_csindex_realtime_quote,
    fetch_tdx_intraday_1m_bars,
    fetch_tdx_snapshots_with_failover,
)


def _resolve_baseline(
    *,
    provider_uri: str,
    symbols_path: str,
    region: str,
    all_symbols: list[str],
    index_symbols: set[str],
    configured_expressions: list[str],
    read_pool_constituents_fn,
    cached_baseline: DiskBaselineSnapshot | None,
) -> DiskBaselineSnapshot:
    mkt_dir = Path(provider_uri).resolve()
    cal_file = mkt_dir / "calendars" / "day.txt"
    cal_mtime = cal_file.stat().st_mtime_ns
    data_root = mkt_dir.parents[2] if len(mkt_dir.parents) >= 3 else mkt_dir
    ckpt_dir = data_root / "state" / "cyq_daily" / region.lower()
    ckpt_dir_mtime = ckpt_dir.stat().st_mtime_ns if ckpt_dir.is_dir() else 0

    if (
        cached_baseline is not None
        and cached_baseline.day_txt_mtime_ns == cal_mtime
        and cached_baseline.ckpt_dir_mtime_ns == ckpt_dir_mtime
    ):
        ensure_baseline_rolling_tails(
            cached_baseline.baselines,
            cached_baseline.mkt_dir,
            cached_baseline.cal_len,
            configured_expressions,
        )
        return cached_baseline

    return load_disk_baseline_snapshot(
        provider_uri=provider_uri,
        symbols_path=symbols_path,
        region=region,
        all_symbols=all_symbols,
        index_symbols=index_symbols,
        configured_expressions=configured_expressions,
        read_pool_constituents_fn=read_pool_constituents_fn,
    )


def _build_tdx_symbol_map(
    baseline: DiskBaselineSnapshot,
    all_symbols: list[str],
    index_symbols: set[str],
) -> dict[str, str]:
    tdx_to_sym: dict[str, str] = {}
    for sym in set(baseline.baselines.keys()) | set(all_symbols) | set(index_symbols):
        tc = qlib_symbol_to_tdx(sym)
        if tc:
            tdx_to_sym[tc] = sym.upper()
    return tdx_to_sym


def _is_valid_market_quote_time(qt: Any) -> bool:
    return isinstance(qt, dt_time) and dt_time(9, 15) <= qt <= dt_time(16, 0)


def _is_traded_snapshot(snap: Any) -> bool:
    return (
        int(snap.total_hand) > 0
        and float(snap.last_price) > 0.0
        and float(snap.open_price) > 0.0
        and float(snap.high_price) > 0.0
        and float(snap.low_price) > 0.0
    )


def _resolve_session_clock_from_snapshots(
    snaps_by_sym: dict[str, Any],
    baseline: DiskBaselineSnapshot,
    index_symbols: set[str],
    initial_quote_clock: str,
) -> tuple[bool, dt_time | None, str, float]:
    """Scan snapshots once to resolve the dominant session clock and elapsed trading minutes."""
    equity_qts: list[dt_time] = []
    has_traded_snapshot = False
    for sym_u, snap in snaps_by_sym.items():
        if int(snap.total_hand) <= 0 or float(snap.last_price) <= 0.0:
            continue
        has_traded_snapshot = True
        bl = baseline.baselines.get(sym_u)
        is_idx = sym_u in index_symbols or (bl is not None and bl.is_index)
        if is_idx:
            continue
        qt = getattr(snap, "quote_time", None)
        if _is_valid_market_quote_time(qt):
            equity_qts.append(qt)

    if not has_traded_snapshot:
        return False, None, initial_quote_clock, 240.0

    session_qt = resolve_dominant_session_quote_time(equity_qts, fallback_clock=initial_quote_clock)
    session_el_mins = elapsed_trading_minutes(session_qt)
    return True, session_qt, session_qt.strftime("%H:%M:%S"), session_el_mins


def _aggregate_pool_traded_volume_amount(
    pool_members: list[str],
    samples_by_sym: dict[str, ConstituentRealtimeSample],
) -> tuple[float, float]:
    vol_sum = 0.0
    amt_sum = 0.0
    for member in pool_members:
        sample = samples_by_sym.get(member.upper())
        if sample is not None and sample.traded:
            if math.isfinite(sample.vol_shares) and sample.vol_shares > 0.0:
                vol_sum += sample.vol_shares
            if math.isfinite(sample.amount_yuan) and sample.amount_yuan > 0.0:
                amt_sum += sample.amount_yuan
    return vol_sum, amt_sum


def _process_tdx_snapshots(
    *,
    snaps_by_sym: dict[str, Any],
    shares_by_sym: dict[str, TDXShareCapitalRecord],
    baseline: DiskBaselineSnapshot,
    index_symbols: set[str],
    initial_quote_clock: str,
    require_tdx_shares: bool = True,
    expected_equity_syms: set[str] | frozenset[str] | None = None,
    checkpoints_preverified: bool = False,
) -> tuple[dict[str, dict[str, float]], dict[str, ConstituentRealtimeSample], int, int, int, str, float]:
    """Convert raw TDX snapshots + live TDX share capital/valuation into Qlib rows and samples."""
    if expected_equity_syms:
        omitted = sorted(s for s in expected_equity_syms if s not in snaps_by_sym)
        if omitted:
            preview = ", ".join(omitted[:8])
            raise RealtimeDataIntegrityError(
                f"通达信实时快照缺失 {len(omitted)} 只在市股票 ({preview})，拒绝将漏报当作停牌处理。"
            )

    raw_rows: dict[str, dict[str, float]] = {}
    samples_by_sym: dict[str, ConstituentRealtimeSample] = {}
    stocks_updated = 0
    indices_updated = 0
    cyq_stocks_updated = 0

    # First pass: collect valid traded equity quote timestamps and resolve the dominant session clock
    # (rejecting isolated residual 15:00 outliers mixed into an intraday batch).
    has_traded_snapshot, session_qt, latest_qt_str, session_el_mins = _resolve_session_clock_from_snapshots(
        snaps_by_sym, baseline, index_symbols, initial_quote_clock
    )
    if not has_traded_snapshot or session_qt is None:
        return raw_rows, samples_by_sym, 0, 0, 0, initial_quote_clock, 240.0

    session_min = session_qt.hour * 60 + session_qt.minute

    for sym_u, snap in snaps_by_sym.items():
        open_nom = float(snap.open_price)
        high_nom = float(snap.high_price)
        low_nom = float(snap.low_price)
        close_nom = float(snap.last_price)
        pre_nom = float(snap.pre_close_price)
        vol_hands = int(snap.total_hand)
        amount_yuan = float(snap.amount)

        bl = baseline.baselines.get(sym_u)
        is_idx = sym_u in index_symbols or (bl is not None and bl.is_index)

        # Genuine TDX suspended / zero-trade snapshot: TDX explicitly returned a snapshot with total_hand == 0
        if vol_hands <= 0 or close_nom <= 0.0 or open_nom <= 0.0 or high_nom <= 0.0 or low_nom <= 0.0:
            if not is_idx:
                tdx_sh = shares_by_sym.get(sym_u)
                if require_tdx_shares and tdx_sh is None:
                    raise RealtimeDataIntegrityError(
                        f"通达信未返回停牌标的 {sym_u} 的当日实时股本数据，拒绝使用历史股本推算。"
                    )
                fl_sh = (
                    tdx_sh.float_share_wan
                    if (tdx_sh is not None and math.isfinite(tdx_sh.float_share_wan) and tdx_sh.float_share_wan > 0)
                    else (bl.last_float_share if bl is not None else float("nan"))
                )
                fr_sh = (
                    tdx_sh.free_share_wan
                    if (tdx_sh is not None and math.isfinite(tdx_sh.free_share_wan) and tdx_sh.free_share_wan > 0)
                    else (bl.last_free_share if bl is not None else float("nan"))
                )
                samples_by_sym[sym_u] = ConstituentRealtimeSample(
                    symbol=sym_u,
                    traded=False,
                    eff_float_share=fl_sh,
                    eff_free_share=fr_sh,
                )
            continue

        vol_shares = float(vol_hands) * 100.0
        if is_idx:
            raw_rows[sym_u] = build_index_qlib_row(
                open_nom=open_nom,
                high_nom=high_nom,
                low_nom=low_nom,
                close_nom=close_nom,
                pre_nom=pre_nom,
                vol_shares=vol_shares,
                amount_yuan=amount_yuan,
                el_mins=session_el_mins,
                bl_idx=bl,
            )
            indices_updated += 1
            continue

        qt = getattr(snap, "quote_time", None)
        if _is_valid_market_quote_time(qt) and (qt.hour * 60 + qt.minute) <= (session_min + 5):
            el_mins = elapsed_trading_minutes(qt)
        else:
            el_mins = session_el_mins

        tdx_sh = shares_by_sym.get(sym_u)
        if require_tdx_shares and tdx_sh is None:
            raise RealtimeDataIntegrityError(
                f"通达信未返回交易标的 {sym_u} 的当日实时股本数据，拒绝使用历史股本推算。"
            )

        valid_ckpt = None
        if bl is not None:
            if checkpoints_preverified and bl.ckpt is not None:
                valid_ckpt = bl.ckpt
            else:
                valid_ckpt = require_valid_stock_checkpoint(
                    bl,
                    disk_last_date=baseline.disk_last_date,
                    expected_config_hash=baseline.expected_config_hash,
                    expected_region="cn",
                    verify_file_exists=True,
                )

        adj = resolve_equity_adjustment_and_shares(
            close_nom=close_nom,
            pre_nom=pre_nom,
            vol_shares=vol_shares,
            bl=bl,
            tdx_shares=tdx_sh,
            symbol=sym_u,
        )
        row = build_equity_qlib_row(
            open_nom=open_nom,
            high_nom=high_nom,
            low_nom=low_nom,
            close_nom=close_nom,
            pre_nom=pre_nom,
            vol_shares=vol_shares,
            amount_yuan=amount_yuan,
            el_mins=el_mins,
            adj=adj,
            bl=bl,
            tdx_shares=tdx_sh,
        )

        vol_qlib = row["volume"]
        amount_qlib = row["amount"]
        vwap_qlib = ((amount_qlib * 1000.0) / vol_qlib) if (amount_qlib > 0.0 and vol_qlib > 0.0) else float("nan")
        turn_cyq = adj.turnover_free_frac if (math.isfinite(adj.turnover_free_frac) and adj.turnover_free_frac >= 0.0) else 0.0

        cyq_out, new_states = advance_stock_multiscale_one_day(
            ckpt=valid_ckpt,
            low_qlib=row["low"],
            high_qlib=row["high"],
            close_qlib=row["close"],
            vwap_qlib=vwap_qlib,
            turnover_frac=turn_cyq,
            scale_K=adj.scale_K,
        )
        row.update(cyq_out)
        raw_rows[sym_u] = row
        stocks_updated += 1
        cyq_stocks_updated += 1

        free_mv = (
            (adj.eff_free_share * close_nom)
            if (math.isfinite(adj.eff_free_share) and adj.eff_free_share > 0.0)
            else float("nan")
        )
        samples_by_sym[sym_u] = ConstituentRealtimeSample(
            symbol=sym_u,
            traded=True,
            open_nom=open_nom,
            close_nom=close_nom,
            pre_close_nom=pre_nom,
            close_hfq=row["close"] * adj.scale_K,
            vol_shares=vol_shares,
            amount_yuan=amount_yuan,
            eff_float_share=adj.eff_float_share,
            eff_free_share=adj.eff_free_share,
            free_mv=free_mv,
            scale_states=new_states,
        )

    return raw_rows, samples_by_sym, stocks_updated, indices_updated, cyq_stocks_updated, latest_qt_str, session_el_mins


def _fetch_csi_official_quotes(
    csi_candidates: list[str],
    baseline: DiskBaselineSnapshot,
    trade_date: str,
) -> dict[str, dict[str, Any]]:
    """Concurrently fetch official CSIndex intraday/daily quotes for ``.CSI`` benchmark symbols."""
    if not csi_candidates:
        return {}
    csi_fetched: dict[str, dict[str, Any]] = {}

    def _fetch_one_csi(sym_csi: str) -> tuple[str, dict[str, Any] | None]:
        code6 = sym_csi.split(".")[0]
        bl_c = baseline.baselines.get(sym_csi)
        prev_n = (
            (bl_c.last_close_qlib / bl_c.last_factor)
            if (bl_c is not None and bl_c.last_factor > 0 and math.isfinite(bl_c.last_close_qlib))
            else 0.0
        )
        return sym_csi, fetch_csindex_realtime_quote(code6, trade_date, prev_nom_fallback=prev_n)

    with ThreadPoolExecutor(max_workers=min(4, len(csi_candidates))) as ex:
        for sym_csi, q_dict in ex.map(_fetch_one_csi, csi_candidates):
            if q_dict is not None:
                csi_fetched[sym_csi] = q_dict
    return csi_fetched


def _prefetch_missing_benchmark_inputs(
    *,
    snaps_by_sym: dict[str, Any],
    baseline: DiskBaselineSnapshot,
    index_symbols: set[str],
    trade_date: str,
    session_el_mins: float,
    rotator: TDXServerRotator,
    preferred_hosts: list[str] | None = None,
    extra_tdx_hosts: list[str] | None = None,
) -> tuple[dict[str, dict[str, Any]], dict[str, list[tuple[Any, float, float]]]]:
    """Fetch official CSIndex quotes + fallback 1m constituent bars concurrently with CPU CYQ advancement."""
    all_target_indices = sorted(set(index_symbols) | set(baseline.index_pools.keys()))
    missing_indices = [
        s
        for s in all_target_indices
        if s not in snaps_by_sym or not _is_traded_snapshot(snaps_by_sym[s])
    ]
    if not missing_indices:
        return {}, {}

    csi_candidates = [s for s in missing_indices if s.endswith(".CSI") and len(s.split(".")[0]) == 6]
    csi_fetched = _fetch_csi_official_quotes(csi_candidates, baseline, trade_date)

    need_synth_indices = [
        idx_s for idx_s in missing_indices if idx_s not in csi_fetched and baseline.index_pools.get(idx_s)
    ]
    intraday_1m_by_sym: dict[str, list[tuple[Any, float, float]]] = {}
    if need_synth_indices and session_el_mins > 1.0:
        sym_to_tdx: dict[str, str] = {}
        for idx_s in need_synth_indices:
            for m_sym in baseline.index_pools.get(idx_s, []):
                su = m_sym.upper()
                snap_m = snaps_by_sym.get(su)
                if snap_m is not None and _is_traded_snapshot(snap_m) and su not in sym_to_tdx:
                    tc = qlib_symbol_to_tdx(su)
                    if tc:
                        sym_to_tdx[su] = tc
        if sym_to_tdx:
            intraday_1m_by_sym = fetch_tdx_intraday_1m_bars(
                rotator=rotator,
                sym_to_tdx=sym_to_tdx,
                trade_date=trade_date,
                extra_tdx_hosts=extra_tdx_hosts,
                preferred_hosts=preferred_hosts,
                session_el_mins=session_el_mins,
            )
    return csi_fetched, intraday_1m_by_sym


def _populate_missing_benchmark_bars(
    *,
    raw_rows: dict[str, dict[str, float]],
    samples_by_sym: dict[str, ConstituentRealtimeSample],
    baseline: DiskBaselineSnapshot,
    index_symbols: set[str],
    trade_date: str,
    session_el_mins: float,
    rotator: TDXServerRotator,
    extra_tdx_hosts: list[str] | None = None,
    preferred_hosts: list[str] | None = None,
    prefetched_csi: dict[str, dict[str, Any]] | None = None,
    prefetched_intraday_1m: dict[str, list[tuple[Any, float, float]]] | None = None,
) -> tuple[int, dict[str, str]]:
    """Fetch official CSIndex quotes for non-TDX ``.CSI`` indices, falling back to 1m-curve constituent synthesis."""
    all_target_indices = sorted(set(index_symbols) | set(baseline.index_pools.keys()))
    missing_indices = [s for s in all_target_indices if s not in raw_rows]
    if not missing_indices:
        return 0, {}

    if prefetched_csi is not None:
        csi_fetched = prefetched_csi
    else:
        csi_candidates = [s for s in missing_indices if s.endswith(".CSI") and len(s.split(".")[0]) == 6]
        csi_fetched = _fetch_csi_official_quotes(csi_candidates, baseline, trade_date)

    need_synth_indices = [idx_s for idx_s in missing_indices if idx_s not in csi_fetched and baseline.index_pools.get(idx_s)]
    intraday_1m_by_sym: dict[str, list[tuple[Any, float, float]]] = (
        dict(prefetched_intraday_1m) if prefetched_intraday_1m is not None else {}
    )
    need_1m = session_el_mins > 1.0
    if need_synth_indices and need_1m and prefetched_intraday_1m is None:
        sym_to_tdx: dict[str, str] = {}
        for idx_s in need_synth_indices:
            for m_sym in baseline.index_pools.get(idx_s, []):
                su = m_sym.upper()
                sample = samples_by_sym.get(su)
                if sample is not None and sample.traded and su not in sym_to_tdx:
                    tc = qlib_symbol_to_tdx(su)
                    if tc:
                        sym_to_tdx[su] = tc
        if sym_to_tdx:
            intraday_1m_by_sym = fetch_tdx_intraday_1m_bars(
                rotator=rotator,
                sym_to_tdx=sym_to_tdx,
                trade_date=trade_date,
                extra_tdx_hosts=extra_tdx_hosts,
                preferred_hosts=preferred_hosts,
                session_el_mins=session_el_mins,
            )

    added = 0
    csi_sources: dict[str, str] = {}
    for idx_sym in missing_indices:
        bl_idx = baseline.baselines.get(idx_sym)
        q_info = csi_fetched.get(idx_sym)
        source_tag = "csindex_official"
        pool_members = baseline.index_pools.get(idx_sym, [])
        if q_info is None:
            source_tag = "constituent_1m_synthesis" if need_1m else "constituent_auction_synthesis"
            if pool_members:
                q_info = synthesize_index_bar_from_samples(
                    constituents=pool_members,
                    samples_by_sym=samples_by_sym,
                    bl_idx=bl_idx,
                    intraday_1m_by_sym=intraday_1m_by_sym,
                    require_intraday_1m=need_1m,
                )
        elif pool_members and float(q_info.get("vol_shares") or 0.0) <= 0.0:
            # Fill missing official CSI volume/amount directly from live TDX constituent transactions
            c_vol, c_amt = _aggregate_pool_traded_volume_amount(pool_members, samples_by_sym)
            if c_vol > 0.0:
                q_info = dict(q_info)
                q_info["vol_shares"] = c_vol
                if float(q_info.get("amount_yuan") or 0.0) <= 0.0:
                    q_info["amount_yuan"] = c_amt

        if q_info is not None:
            raw_rows[idx_sym] = build_index_qlib_row(
                open_nom=float(q_info["open"]),
                high_nom=float(q_info["high"]),
                low_nom=float(q_info["low"]),
                close_nom=float(q_info["close"]),
                pre_nom=float(q_info["pre_close"]),
                vol_shares=float(q_info.get("vol_shares") or 0.0),
                amount_yuan=float(q_info.get("amount_yuan") or 0.0),
                el_mins=session_el_mins,
                bl_idx=bl_idx,
            )
            csi_sources[idx_sym] = source_tag
            added += 1

    return added, csi_sources


def _synthesize_all_benchmark_cyq_and_turnover(
    *,
    raw_rows: dict[str, dict[str, float]],
    samples_by_sym: dict[str, ConstituentRealtimeSample],
    baseline: DiskBaselineSnapshot,
) -> int:
    """Synthesize 19 CYQ fields + 2 turnover fields across all benchmark indices sharing relative projections."""
    cyq_indices_updated = 0
    shared_projections: dict[tuple[str, str], UnitRelativeProjection] = {}

    for idx_sym, pool_members in baseline.index_pools.items():
        idx_row = raw_rows.get(idx_sym)
        if idx_row is None:
            continue
        bl_idx = baseline.baselines.get(idx_sym)
        idx_cl_q = idx_row["close"]
        idx_lo_q = min(idx_row["low"], idx_cl_q)
        idx_hi_q = max(idx_row["high"], idx_cl_q)
        prev_hlo = bl_idx.last_his_low_qlib if bl_idx is not None else float("nan")
        prev_hhi = bl_idx.last_his_high_qlib if bl_idx is not None else float("nan")
        his_lo_q = min(prev_hlo, idx_lo_q) if (math.isfinite(prev_hlo) and prev_hlo > 0) else idx_lo_q
        his_hi_q = max(prev_hhi, idx_hi_q) if (math.isfinite(prev_hhi) and prev_hhi > 0) else idx_hi_q

        idx_cyq = synthesize_index_cyq_from_samples(
            pool_members,
            samples_by_sym,
            index_close_qlib=idx_cl_q,
            index_his_low_qlib=his_lo_q,
            index_his_high_qlib=his_hi_q,
            preprojected=shared_projections,
        )
        idx_turn = synthesize_index_turnover_from_samples(pool_members, samples_by_sym)
        if math.isfinite(idx_cyq.get("winner_rate", float("nan"))):
            cyq_indices_updated += 1
        idx_row.update(idx_cyq)
        idx_row.update(idx_turn)

    return cyq_indices_updated


def build_cn_realtime_overlay(
    *,
    provider_uri: str,
    symbols_path: str,
    region: str,
    all_symbols: list[str],
    index_symbols: set[str],
    configured_expressions: list[str],
    read_pool_constituents_fn,
    cached_baseline: DiskBaselineSnapshot | None,
    previous_revision: int = 0,
    extra_tdx_hosts: list[str] | None = None,
    rotator: TDXServerRotator = GLOBAL_TDX_ROTATOR,
) -> tuple[RealtimeMemoryOverlay | None, DiskBaselineSnapshot, dict[str, Any]]:
    """Orchestrate TDX rotated fetch, live TDX share/valuation resolution, and equity + index CYQ/turnover synthesis."""
    t_start = time.perf_counter()
    reg = region.strip().lower()
    if reg != "cn":
        raise ValueError(f"通达信实时行情与自算筹码当前仅支持 CN 市场 (当前: {region})")

    baseline = _resolve_baseline(
        provider_uri=provider_uri,
        symbols_path=symbols_path,
        region=reg,
        all_symbols=all_symbols,
        index_symbols=index_symbols,
        configured_expressions=configured_expressions,
        read_pool_constituents_fn=read_pool_constituents_fn,
        cached_baseline=cached_baseline,
    )
    verify_all_equity_checkpoints(baseline, region=reg)

    tdx_to_sym = _build_tdx_symbol_map(baseline, all_symbols, index_symbols)
    fetched = fetch_tdx_snapshots_with_failover(
        rotator=rotator,
        tdx_to_sym=tdx_to_sym,
        baseline=baseline,
        index_symbols=index_symbols,
        extra_tdx_hosts=extra_tdx_hosts,
    )

    if fetched.up_to_date:
        elapsed = round(time.perf_counter() - t_start, 3)
        return (
            None,
            baseline,
            {
                "status": "up_to_date",
                "region": reg,
                "realtime_active": False,
                "disk_last_date": baseline.disk_last_date,
                "tdx_trade_date": fetched.trade_date,
                "servers_used": fetched.selected_hosts,
                "healthy_servers_total": fetched.healthy_total,
                "elapsed_sec": elapsed,
                "message": (
                    f"本地 Qlib 数据已包含最新交易日 {baseline.disk_last_date}"
                    f"（通达信最新交易日 {fetched.trade_date}），无需叠加内存实时数据"
                ),
            },
        )

    # Overlap official CSIndex HTTP + fallback TDX 1m-bar network I/O with 5,500-stock CPU CYQ advancement
    has_traded_pre, _, _, pre_el_mins = _resolve_session_clock_from_snapshots(
        fetched.snaps_by_sym, baseline, index_symbols, fetched.quote_clock
    )
    prefetched_csi: dict[str, dict[str, Any]] | None = None
    prefetched_1m: dict[str, list[tuple[Any, float, float]]] | None = None

    with ThreadPoolExecutor(max_workers=1) as bg_pool:
        idx_future = (
            bg_pool.submit(
                _prefetch_missing_benchmark_inputs,
                snaps_by_sym=fetched.snaps_by_sym,
                baseline=baseline,
                index_symbols=index_symbols,
                trade_date=fetched.trade_date,
                session_el_mins=pre_el_mins,
                rotator=rotator,
                preferred_hosts=fetched.selected_hosts,
                extra_tdx_hosts=extra_tdx_hosts,
            )
            if has_traded_pre
            else None
        )

        (
            raw_rows,
            samples_by_sym,
            stocks_updated,
            indices_updated,
            cyq_stocks_updated,
            latest_qt_str,
            session_el_mins,
        ) = _process_tdx_snapshots(
            snaps_by_sym=fetched.snaps_by_sym,
            shares_by_sym=fetched.shares_by_sym,
            baseline=baseline,
            index_symbols=index_symbols,
            initial_quote_clock=fetched.quote_clock,
            require_tdx_shares=True,
            expected_equity_syms=fetched.active_equity_syms,
            checkpoints_preverified=True,
        )

        if idx_future is not None:
            prefetched_csi, prefetched_1m = idx_future.result()

    for idx_sym, pool_members in baseline.index_pools.items():
        if idx_sym in raw_rows:
            harmonize_szse_index_volume(
                idx_sym=idx_sym,
                pool_members=pool_members,
                idx_row=raw_rows[idx_sym],
                samples_by_sym=samples_by_sym,
                bl_idx=baseline.baselines.get(idx_sym),
                session_el_mins=session_el_mins,
            )

    added_idx, csi_sources = _populate_missing_benchmark_bars(
        raw_rows=raw_rows,
        samples_by_sym=samples_by_sym,
        baseline=baseline,
        index_symbols=index_symbols,
        trade_date=fetched.trade_date,
        session_el_mins=session_el_mins,
        rotator=rotator,
        extra_tdx_hosts=extra_tdx_hosts,
        preferred_hosts=fetched.selected_hosts,
        prefetched_csi=prefetched_csi,
        prefetched_intraday_1m=prefetched_1m,
    )
    indices_updated += added_idx

    cyq_indices_updated = _synthesize_all_benchmark_cyq_and_turnover(
        raw_rows=raw_rows,
        samples_by_sym=samples_by_sym,
        baseline=baseline,
    )

    if not raw_rows:
        raise RuntimeError(f"通达信返回了空行情数据（交易日 {fetched.trade_date}），未生成任何有效实时记录")

    ts = pd.Timestamp(fetched.trade_date)
    sorted_syms = sorted(raw_rows.keys())
    idx_multi = pd.MultiIndex.from_tuples([(ts, s) for s in sorted_syms], names=["date", "instrument"])
    raw_df = pd.DataFrame([raw_rows[s] for s in sorted_syms], index=idx_multi, dtype=np.float64)
    expr_df = evaluate_expression_frame(
        configured_expressions,
        raw_df,
        baseline.baselines,
        cal_len=baseline.cal_len,
    )

    now_str = datetime.now(SHANGHAI_TZ).strftime("%Y-%m-%d %H:%M:%S")
    elapsed = round(time.perf_counter() - t_start, 3)
    overlay = RealtimeMemoryOverlay(
        trade_date=fetched.trade_date,
        updated_at=now_str,
        quote_time=latest_qt_str,
        revision=previous_revision + 1,
        stocks_count=stocks_updated,
        indices_count=indices_updated,
        cyq_stocks_count=cyq_stocks_updated,
        cyq_indices_count=cyq_indices_updated,
        servers_used=fetched.selected_hosts,
        healthy_servers_total=fetched.healthy_total,
        elapsed_sec=elapsed,
        raw_df=raw_df,
        expr_df=expr_df,
        baselines=baseline.baselines,
        csi_sources=csi_sources,
        mkt_dir=baseline.mkt_dir,
        cal_len=baseline.cal_len,
    )
    summary = {
        "status": "success",
        "region": reg,
        "realtime_active": True,
        "disk_last_date": baseline.disk_last_date,
        "trade_date": fetched.trade_date,
        "quote_time": overlay.quote_time,
        "updated_at": overlay.updated_at,
        "stocks_count": stocks_updated,
        "indices_count": indices_updated,
        "cyq_stocks_count": cyq_stocks_updated,
        "cyq_indices_count": cyq_indices_updated,
        "csi_sources": csi_sources,
        "servers_used_count": len(fetched.selected_hosts),
        "healthy_servers_total": fetched.healthy_total,
        "elapsed_sec": elapsed,
    }
    return overlay, baseline, summary
