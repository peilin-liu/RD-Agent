"""In-memory HK real-time market & multi-scale CYQ overlay backed by Tongdaxin MAC-EX (7727)."""

from __future__ import annotations

from datetime import datetime, time as dt_time
import math
import os
import random
import re
import time
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from rdagent.log.server.realtime.baseline import (
    ensure_baseline_rolling_tails,
    load_disk_baseline_snapshot,
    require_valid_stock_checkpoint,
    verify_all_equity_checkpoints,
)
from rdagent.log.server.realtime.equity_cyq import advance_stock_multiscale_one_day
from rdagent.log.server.realtime.expressions import evaluate_expression_frame
from rdagent.log.server.realtime.models import (
    DiskBaselineSnapshot,
    RealtimeDataContinuityError,
    RealtimeDataIntegrityError,
    SymbolDiskBaseline,
    cyq_scales_for_region,
    tdx_recoverable_errors,
)
from rdagent.log.server.realtime.overlay import RealtimeMemoryOverlay

HK_TZ = ZoneInfo("Asia/Hong_Kong")

HK_INDEX_TDX_MAP: dict[str, tuple[int, str]] = {
    "HSI": (27, "HSI"),
    "HSCEI": (27, "HZ5014"),
    "HSTECH": (27, "HZ5017"),
    "HSCI": (27, "HZ5025"),
}

_HK_MAIN_MARKET = 31
_HK_GEM_MARKET = 48
_HK_INDEX_MARKET = 27
_QUOTE_BATCH = 80
_HOST_SPLIT_RE = re.compile(r"[,;\s]+")

# Strictly verified HK-capable TDX MAC-EX 7727 hosts (explicitly pinned via hosts=[host]).
DEFAULT_HK_MACEX_HOSTS: tuple[str, ...] = (
    "116.205.135.205:7727",
    "121.37.232.167:7727",
    "150.158.20.127:7727",
)


def _hk_macex_endpoints() -> list[tuple[str, int]]:
    raw = os.environ.get("HK_TDX_MACEX_HOSTS", "").strip()
    tokens = [t.strip() for t in _HOST_SPLIT_RE.split(raw) if t.strip()] if raw else list(DEFAULT_HK_MACEX_HOSTS)
    out: list[tuple[str, int]] = []
    seen: set[tuple[str, int]] = set()
    for tok in tokens:
        if ":" in tok:
            h, p_s = tok.rsplit(":", 1)
            entry = (h.strip(), int(p_s))
        else:
            entry = (tok.strip(), 7727)
        if entry[0] and entry not in seen:
            seen.add(entry)
            out.append(entry)
    return out or [("116.205.135.205", 7727), ("121.37.232.167", 7727), ("150.158.20.127", 7727)]


def hk_symbol_to_macex(symbol: str) -> tuple[int, str] | None:
    """Convert canonical HK symbol (``00700.HK``, ``08003.HK``, ``HSI``) to ``(macex_market, code)``."""
    sym = str(symbol).strip().upper()
    if sym in HK_INDEX_TDX_MAP:
        return HK_INDEX_TDX_MAP[sym]
    if not sym.endswith(".HK"):
        return None
    digits = sym[:-3]
    if not digits.isdigit() or not (4 <= len(digits) <= 5):
        return None
    code5 = digits.zfill(5)
    return (_HK_GEM_MARKET if code5.startswith("08") else _HK_MAIN_MARKET), code5


def hk_elapsed_trading_minutes(q_time: dt_time) -> float:
    """Compute elapsed HKEX continuous trading minutes in ``(0, 330]`` (09:30-12:00 + 13:00-16:00)."""
    mins = q_time.hour * 60 + q_time.minute + q_time.second / 60.0
    t_0930 = 9 * 60 + 30
    t_1200 = 12 * 60
    t_1300 = 13 * 60
    t_1600 = 16 * 60
    if mins <= t_0930:
        return 1.0
    if mins <= t_1200:
        return max(1.0, mins - t_0930)
    if mins <= t_1300:
        return 150.0
    if mins < t_1600:
        return 150.0 + (mins - t_1300)
    return 330.0


def _connect_macex_pool(timeout: float = 10.0) -> tuple[list[tuple[Any, str]], int]:
    """Connect to all reachable verified HK 7727 MAC-EX hosts (strict ``hosts=[host]``)."""
    from eltdx.ex import MacExClient

    endpoints = _hk_macex_endpoints()
    random.shuffle(endpoints)
    connected: list[tuple[Any, str]] = []
    last_exc: Exception | None = None
    for host, port in endpoints:
        try:
            c = MacExClient(host=host, port=port, hosts=[host], timeout=timeout)
            c.connect()
            connected.append((c, f"{host}:{port}"))
        except Exception as exc:  # pylint: disable=broad-except
            last_exc = exc
    if not connected:
        raise RuntimeError(f"无法连接通达信港股 7727 行情主站: {last_exc}") from last_exc
    return connected, len(endpoints)


def _verify_hk_continuity(client, *, disk_last_date: str) -> tuple[str, list[str]]:
    """Probe HSI daily bars to confirm the authoritative HK trade date & zero missing intermediate sessions."""
    from eltdx.mac import Adjust, Period

    bars = client.goods_kline(_HK_INDEX_MARKET, "HSI", period=Period.DAILY, start=0, count=250, adjust=Adjust.NONE)
    if not bars:
        raise RuntimeError("通达信 7727 返回空恒生指数(HSI)日线，无法确认港股真实交易日")
    cal_dates = sorted({b.datetime.date().isoformat() for b in bars})
    trade_date = cal_dates[-1]
    if disk_last_date and trade_date > disk_last_date:
        if cal_dates[0] > disk_last_date:
            raise RealtimeDataContinuityError(
                f"本地 HK 正式数据最新日期 ({disk_last_date}) 落后超过 250 个交易日，请先运行离线港股日更脚本。"
            )
        missing = [d for d in cal_dates if disk_last_date < d < trade_date]
        if missing:
            preview = ", ".join(missing[:5])
            raise RealtimeDataContinuityError(
                f"本地 HK 正式数据缺失中间交易日 ({preview} 等共 {len(missing)} 天；"
                f"磁盘最新 {disk_last_date}，最新交易日 {trade_date})，请先运行离线港股日更脚本补齐后再拉取实时行情。"
            )
    return trade_date, cal_dates


def _fetch_hk_macex_quotes(
    clients: list[tuple[Any, str]],
    *,
    symbols: list[str],
    index_symbols: set[str],
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]], list[str]]:
    """Batch-fetch live quotes for all HK equities and benchmark indices rotated across healthy 7727 hosts."""
    from eltdx.mac import FieldBit, PresetField

    eq_fields = (
        PresetField.BASIC
        + FieldBit.AMOUNT
        + FieldBit.PE_TTM
        + FieldBit.NET_ASSETS
        + FieldBit.DIVIDEND_YIELD
        + FieldBit.DIVIDEND_YIELD_RATE
        + FieldBit.TOTAL_SHARES
        + FieldBit.FLOAT_SHARES
        + FieldBit.TOTAL_MARKET_CAP_AB
        + FieldBit.TURNOVER
        + FieldBit.VOL_RATIO
    )
    idx_fields = PresetField.BASIC + FieldBit.AMOUNT + FieldBit.VOL_RATIO

    eq_pairs: list[tuple[int, str]] = []
    eq_by_tdx: dict[tuple[int, str], str] = {}
    idx_pairs: list[tuple[int, str]] = []
    idx_by_tdx: dict[tuple[int, str], str] = {}

    for sym in symbols:
        su = sym.upper()
        mapped = hk_symbol_to_macex(su)
        if mapped is None:
            continue
        if su in index_symbols or mapped[0] == _HK_INDEX_MARKET:
            idx_pairs.append(mapped)
            idx_by_tdx[mapped] = su
        else:
            eq_pairs.append(mapped)
            eq_by_tdx[mapped] = su

    healthy = list(clients)
    used_labels: list[str] = []
    cursor = 0

    def _call_rotated(fn):
        nonlocal cursor
        last_exc: Exception | None = None
        for _ in range(len(healthy)):
            idx = cursor % len(healthy)
            cursor += 1
            cli, lbl = healthy[idx]
            try:
                res = fn(cli)
                if lbl not in used_labels:
                    used_labels.append(lbl)
                return res
            except tdx_recoverable_errors() as exc:
                last_exc = exc
        raise RuntimeError(f"通达信港股 7727 批量快照失败: {last_exc}") from last_exc

    eq_quotes: dict[str, dict[str, Any]] = {}
    for i in range(0, len(eq_pairs), _QUOTE_BATCH):
        batch = eq_pairs[i : i + _QUOTE_BATCH]
        qs = _call_rotated(lambda c, b=batch: c.goods_quotes(b, fields=eq_fields))
        for q in qs or []:
            key = (int(q.market), str(q.code).strip())
            sym_u = eq_by_tdx.get(key)
            if sym_u is None:
                sym_u = f"{str(q.code).strip().zfill(5)}.HK"
            eq_quotes[sym_u] = dict(q.fields or {})

    idx_quotes: dict[str, dict[str, Any]] = {}
    if idx_pairs:
        qs = _call_rotated(lambda c: c.goods_quotes(idx_pairs, fields=idx_fields))
        for q in qs or []:
            key = (int(q.market), str(q.code).strip())
            sym_u = idx_by_tdx.get(key)
            if sym_u is not None:
                idx_quotes[sym_u] = dict(q.fields or {})

    return eq_quotes, idx_quotes, used_labels


def _num_pos(val: Any) -> float:
    try:
        f = float(val)
    except (TypeError, ValueError):
        return float("nan")
    return f if (math.isfinite(f) and f > 0.0) else float("nan")


def _num_nonneg(val: Any) -> float:
    try:
        f = float(val)
    except (TypeError, ValueError):
        return float("nan")
    return f if (math.isfinite(f) and f >= 0.0) else float("nan")


def _build_hk_equity_row(
    *,
    sym_u: str,
    qf: dict[str, Any],
    bl: SymbolDiskBaseline,
    el_mins: float,
) -> tuple[dict[str, float] | None, bool]:
    """Build one Qlib-normalized HK equity realtime row + 3-scale CYQ advancement."""
    close_nom = _num_pos(qf.get("close") if qf.get("close") is not None else qf.get("price"))
    open_nom = _num_pos(qf.get("open"))
    high_nom = _num_pos(qf.get("high"))
    low_nom = _num_pos(qf.get("low"))
    pre_nom = _num_pos(qf.get("pre_close"))
    vol_shares = _num_nonneg(qf.get("vol"))
    amount_hkd = _num_nonneg(qf.get("amount"))

    if not (math.isfinite(close_nom) and math.isfinite(vol_shares) and vol_shares > 0.0):
        return None, False

    if not math.isfinite(open_nom):
        open_nom = close_nom
    if not math.isfinite(high_nom):
        high_nom = max(open_nom, close_nom)
    if not math.isfinite(low_nom):
        low_nom = min(open_nom, close_nom)
    high_nom = max(high_nom, open_nom, close_nom)
    low_nom = min(low_nom, open_nom, close_nom)

    # Resolve XD/XR adjustment factor from prior disk nominal close vs live pre_close.
    prev_nom = (bl.last_close_qlib / bl.last_factor) if (math.isfinite(bl.last_factor) and bl.last_factor > 0.0) else float("nan")
    if math.isfinite(pre_nom) and math.isfinite(prev_nom) and abs(prev_nom - pre_nom) > 0.006:
        ex_ratio = prev_nom / pre_nom
    else:
        ex_ratio = 1.0
    factor_t = bl.last_factor * ex_ratio if (math.isfinite(bl.last_factor) and bl.last_factor > 0.0) else 1.0
    eff_pre = pre_nom if math.isfinite(pre_nom) else (prev_nom if math.isfinite(prev_nom) else close_nom)
    price_ratio = (close_nom / eff_pre) if eff_pre > 0.0 else 1.0
    adjclose_t = (
        bl.last_adjclose * price_ratio
        if (math.isfinite(bl.last_adjclose) and bl.last_adjclose > 0.0)
        else close_nom * factor_t
    )

    total_share = _num_pos(qf.get("total_shares"))
    if not math.isfinite(total_share):
        total_share = bl.last_total_share
    float_share = _num_pos(qf.get("float_shares"))
    if not math.isfinite(float_share):
        float_share = total_share if math.isfinite(total_share) else bl.last_float_share

    turnover_pct = _num_nonneg(qf.get("turnover"))
    if math.isfinite(turnover_pct):
        turnover_frac = turnover_pct / 100.0
    elif math.isfinite(float_share) and float_share > 0.0:
        turnover_frac = vol_shares / (float_share * 1e4)
    else:
        turnover_frac = float("nan")

    # Resolve live HK CCASS free_share (万股) matching offline cyq_daily's free_float caliber.
    free_share = float("nan")
    if math.isfinite(bl.last_free_share) and bl.last_free_share > 0.0:
        if math.isfinite(float_share) and float_share > 0.0 and math.isfinite(bl.last_float_share) and bl.last_float_share > 0.0:
            free_share = min(float_share, bl.last_free_share * (float_share / bl.last_float_share))
        else:
            free_share = bl.last_free_share

    if math.isfinite(free_share) and free_share > 0.0:
        cyq_turnover_frac = vol_shares / (free_share * 1e4)
        turnover_rate_f_pct = cyq_turnover_frac * 100.0
    else:
        cyq_turnover_frac = turnover_frac
        turnover_rate_f_pct = float("nan")

    vol_ratio = _num_pos(qf.get("vol_ratio"))
    if not math.isfinite(vol_ratio) and el_mins > 0.0 and math.isfinite(bl.mean_5d_vol_shares) and bl.mean_5d_vol_shares > 0.0:
        vol_ratio = (vol_shares / el_mins) / (bl.mean_5d_vol_shares / 330.0)

    pe_raw = qf.get("pe_ttm")
    if pe_raw is not None:
        pe_ttm = _num_pos(pe_raw)  # loss-making <= 0 -> NaN
    elif math.isfinite(bl.last_pe_ttm) and bl.last_pe_ttm > 0.0:
        pe_ttm = bl.last_pe_ttm * price_ratio
    else:
        pe_ttm = float("nan")

    bps = _num_pos(qf.get("net_assets"))
    if math.isfinite(bps):
        pb = close_nom / bps
    elif math.isfinite(bl.last_pb) and bl.last_pb > 0.0:
        pb = bl.last_pb * price_ratio
    else:
        pb = float("nan")

    last_ps = getattr(bl, "last_ps", float("nan"))
    ps = (last_ps * price_ratio) if (math.isfinite(last_ps) and last_ps > 0.0) else float("nan")

    dv_ttm = _num_nonneg(qf.get("dividend_yield_rate"))
    if not math.isfinite(dv_ttm) and math.isfinite(bl.last_dv_ttm) and bl.last_dv_ttm >= 0.0 and price_ratio > 0.0:
        dv_ttm = bl.last_dv_ttm / price_ratio

    pct_chg = ((close_nom / eff_pre) - 1.0) * 100.0 if eff_pre > 0.0 else 0.0
    open_q = open_nom * factor_t
    high_q = high_nom * factor_t
    low_q = low_nom * factor_t
    close_q = close_nom * factor_t
    vol_q = vol_shares / factor_t
    amt_hkd = amount_hkd if math.isfinite(amount_hkd) else float("nan")

    row: dict[str, float] = {
        "open": open_q,
        "high": high_q,
        "low": low_q,
        "close": close_q,
        "pre_close": eff_pre,
        "factor": factor_t,
        "adjclose": adjclose_t,
        "pct_chg": pct_chg,
        "change": pct_chg / 100.0,
        "volume": vol_q,
        "amount": amt_hkd,
        "volume_ratio": vol_ratio,
        "dividends": 0.0,
        "total_share": total_share,
        "float_share": float_share,
        "free_share": free_share,
        "total_mv": (total_share * close_nom) if math.isfinite(total_share) else float("nan"),
        "circ_mv": (float_share * close_nom) if math.isfinite(float_share) else float("nan"),
        "pe_ttm": pe_ttm,
        "pb": pb,
        "ps": ps,
        "dv_ttm": dv_ttm,
        "turnover": turnover_frac,
        "turnover_rate_f": turnover_rate_f_pct,
    }

    cyq_ok = False
    ckpt = bl.ckpt
    if ckpt is not None and math.isfinite(cyq_turnover_frac) and cyq_turnover_frac > 0.0:
        scale_K = ckpt.scale_K
        if math.isfinite(amt_hkd) and amt_hkd > 0.0 and vol_shares > 0.0:
            vwap_nom = amt_hkd / vol_shares
            vwap_q = max(low_q, min(high_q, vwap_nom * factor_t))
        else:
            vwap_q = (high_q + low_q + 2.0 * close_q) * 0.25
        cyq_out, _ = advance_stock_multiscale_one_day(
            ckpt,
            low_qlib=low_q,
            high_qlib=high_q,
            close_qlib=close_q,
            vwap_qlib=vwap_q,
            turnover_frac=cyq_turnover_frac,
            scale_K=scale_K,
            scales=cyq_scales_for_region("hk"),
        )
        row.update(cyq_out)
        cyq_ok = True

    return row, cyq_ok


def _build_hk_index_row(
    *,
    qf: dict[str, Any],
    bl: SymbolDiskBaseline | None,
    el_mins: float,
) -> dict[str, float] | None:
    close_nom = _num_pos(qf.get("close") if qf.get("close") is not None else qf.get("price"))
    if not math.isfinite(close_nom):
        return None
    open_nom = _num_pos(qf.get("open"))
    high_nom = _num_pos(qf.get("high"))
    low_nom = _num_pos(qf.get("low"))
    pre_nom = _num_pos(qf.get("pre_close"))
    vol_shares = _num_nonneg(qf.get("vol"))
    amount_hkd = _num_nonneg(qf.get("amount"))

    if not math.isfinite(open_nom):
        open_nom = close_nom
    if not math.isfinite(high_nom):
        high_nom = max(open_nom, close_nom)
    if not math.isfinite(low_nom):
        low_nom = min(open_nom, close_nom)

    factor_t = (
        bl.last_factor
        if (bl is not None and math.isfinite(bl.last_factor) and bl.last_factor > 0.0)
        else 1.0
    )
    eff_pre = pre_nom
    if not math.isfinite(eff_pre) and bl is not None and factor_t > 0.0 and math.isfinite(bl.last_close_qlib):
        eff_pre = bl.last_close_qlib / factor_t
    pct_chg = ((close_nom / eff_pre) - 1.0) * 100.0 if (math.isfinite(eff_pre) and eff_pre > 0.0) else 0.0
    vol_ratio = _num_pos(qf.get("vol_ratio"))
    if (
        not math.isfinite(vol_ratio)
        and math.isfinite(vol_shares)
        and vol_shares > 0.0
        and el_mins > 0.0
        and bl is not None
        and math.isfinite(bl.mean_5d_vol_shares)
        and bl.mean_5d_vol_shares > 0.0
    ):
        vol_ratio = (vol_shares / el_mins) / (bl.mean_5d_vol_shares / 330.0)

    return {
        "open": open_nom * factor_t,
        "high": max(high_nom, open_nom, close_nom) * factor_t,
        "low": min(low_nom, open_nom, close_nom) * factor_t,
        "close": close_nom * factor_t,
        "pre_close": eff_pre if math.isfinite(eff_pre) else close_nom,
        "factor": factor_t,
        "adjclose": close_nom,
        "pct_chg": pct_chg,
        "change": pct_chg / 100.0,
        "volume": (vol_shares / factor_t) if (math.isfinite(vol_shares) and vol_shares > 0.0) else float("nan"),
        "amount": amount_hkd if (math.isfinite(amount_hkd) and amount_hkd > 0.0) else float("nan"),
        "volume_ratio": vol_ratio,
        "dividends": 0.0,
    }


def build_hk_realtime_overlay(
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
) -> tuple[RealtimeMemoryOverlay | None, DiskBaselineSnapshot, dict[str, Any]]:
    """Fetch live HK quotes & advance 3-scale CYQ in memory via Tongdaxin MAC-EX (7727)."""
    from pathlib import Path

    t_start = time.perf_counter()
    reg = region.strip().lower()
    if reg != "hk":
        raise ValueError(f"build_hk_realtime_overlay only supports region='hk' (got {region!r})")

    mkt_dir = Path(provider_uri).resolve()
    cal_file = mkt_dir / "calendars" / "day.txt"
    cal_mtime = cal_file.stat().st_mtime_ns
    data_root = mkt_dir.parents[2] if len(mkt_dir.parents) >= 3 else mkt_dir
    ckpt_dir = data_root / "state" / "cyq_daily" / reg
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
        baseline = cached_baseline
    else:
        baseline = load_disk_baseline_snapshot(
            provider_uri=provider_uri,
            symbols_path=symbols_path,
            region=reg,
            all_symbols=all_symbols,
            index_symbols=index_symbols,
            configured_expressions=configured_expressions,
            read_pool_constituents_fn=read_pool_constituents_fn,
        )

    verify_all_equity_checkpoints(baseline, region=reg)

    clients, healthy_total = _connect_macex_pool()
    servers_used: list[str] = []
    try:
        trade_date = ""
        cont_exc: Exception | None = None
        for cli, lbl in clients:
            try:
                trade_date, _ = _verify_hk_continuity(cli, disk_last_date=baseline.disk_last_date)
                servers_used.append(lbl)
                break
            except RealtimeDataContinuityError:
                raise
            except tdx_recoverable_errors() as exc:
                cont_exc = exc
        if not trade_date:
            raise RuntimeError(f"通达信港股 7727 交易日校验失败: {cont_exc}") from cont_exc
        if baseline.disk_last_date and trade_date <= baseline.disk_last_date:
            elapsed = round(time.perf_counter() - t_start, 3)
            return (
                None,
                baseline,
                {
                    "status": "up_to_date",
                    "region": reg,
                    "realtime_active": False,
                    "disk_last_date": baseline.disk_last_date,
                    "tdx_trade_date": trade_date,
                    "servers_used": servers_used,
                    "servers_used_count": len(servers_used),
                    "healthy_servers_total": healthy_total,
                    "elapsed_sec": elapsed,
                    "message": (
                        f"本地 HK Qlib 数据已包含最新交易日 {baseline.disk_last_date}"
                        f"（通达信最新交易日 {trade_date}），无需叠加内存实时数据"
                    ),
                },
            )

        target_syms = sorted(set(baseline.baselines.keys()) | set(all_symbols) | set(index_symbols))
        eq_quotes, idx_quotes, quote_servers = _fetch_hk_macex_quotes(
            clients, symbols=target_syms, index_symbols=index_symbols
        )
        for lbl in quote_servers:
            if lbl not in servers_used:
                servers_used.append(lbl)
    except RealtimeDataContinuityError:
        raise
    except tdx_recoverable_errors() as exc:
        raise RuntimeError(f"通达信港股 7727 实时行情拉取失败 ({','.join(servers_used)}): {exc}") from exc
    finally:
        for cli, _ in clients:
            try:
                cli.close()
            except Exception:  # pylint: disable=broad-except
                pass

    now_hk = datetime.now(HK_TZ)
    quote_clock = now_hk.strftime("%H:%M:%S")
    el_mins = hk_elapsed_trading_minutes(now_hk.time()) if now_hk.date().isoformat() == trade_date else 330.0

    raw_rows: dict[str, dict[str, float]] = {}
    stocks_updated = 0
    indices_updated = 0
    cyq_stocks_updated = 0

    for sym_u, qf in eq_quotes.items():
        bl = baseline.baselines.get(sym_u)
        if bl is None or bl.is_index:
            continue
        require_valid_stock_checkpoint(
            bl,
            disk_last_date=baseline.disk_last_date,
            expected_config_hash=baseline.expected_config_hash,
            expected_region=reg,
        )
        row, cyq_ok = _build_hk_equity_row(sym_u=sym_u, qf=qf, bl=bl, el_mins=el_mins)
        if row is not None:
            raw_rows[sym_u] = row
            stocks_updated += 1
            if cyq_ok:
                cyq_stocks_updated += 1

    for idx_u, qf in idx_quotes.items():
        bl_idx = baseline.baselines.get(idx_u)
        row = _build_hk_index_row(qf=qf, bl=bl_idx, el_mins=el_mins)
        if row is not None:
            raw_rows[idx_u] = row
            indices_updated += 1

    if not raw_rows:
        raise RuntimeError(f"通达信 7727 返回了空港股行情数据（交易日 {trade_date}），未生成任何有效实时记录")

    ts = pd.Timestamp(trade_date)
    sorted_syms = sorted(raw_rows.keys())
    idx_multi = pd.MultiIndex.from_tuples([(ts, s) for s in sorted_syms], names=["date", "instrument"])
    raw_df = pd.DataFrame([raw_rows[s] for s in sorted_syms], index=idx_multi, dtype=np.float64)
    expr_df = evaluate_expression_frame(
        configured_expressions,
        raw_df,
        baseline.baselines,
        cal_len=baseline.cal_len,
    )

    now_str = now_hk.strftime("%Y-%m-%d %H:%M:%S")
    elapsed = round(time.perf_counter() - t_start, 3)
    overlay = RealtimeMemoryOverlay(
        trade_date=trade_date,
        updated_at=now_str,
        quote_time=quote_clock,
        revision=previous_revision + 1,
        stocks_count=stocks_updated,
        indices_count=indices_updated,
        cyq_stocks_count=cyq_stocks_updated,
        cyq_indices_count=0,
        servers_used=servers_used,
        healthy_servers_total=healthy_total,
        elapsed_sec=elapsed,
        raw_df=raw_df,
        expr_df=expr_df,
        baselines=baseline.baselines,
        csi_sources={},
        mkt_dir=baseline.mkt_dir,
        cal_len=baseline.cal_len,
    )
    summary = {
        "status": "success",
        "region": reg,
        "realtime_active": True,
        "disk_last_date": baseline.disk_last_date,
        "trade_date": trade_date,
        "quote_time": overlay.quote_time,
        "updated_at": overlay.updated_at,
        "stocks_count": stocks_updated,
        "indices_count": indices_updated,
        "cyq_stocks_count": cyq_stocks_updated,
        "cyq_indices_count": 0,
        "csi_sources": {},
        "servers_used_count": len(servers_used),
        "healthy_servers_total": healthy_total,
        "elapsed_sec": elapsed,
    }
    return overlay, baseline, summary
