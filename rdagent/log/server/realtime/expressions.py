"""Qlib config expression parser & vectorized in-memory evaluator for today's overlay row."""

from __future__ import annotations

import logging
import math
import re

import numpy as np
import pandas as pd

from rdagent.log.server.realtime.models import (
    RealtimeDataIntegrityError,
    SymbolDiskBaseline,
)

logger = logging.getLogger(__name__)

_SIMPLE_FIELD_RE = re.compile(r"^\$([A-Za-z0-9_]+)$")
_DIV_FACTOR_RE = re.compile(r"^\$([A-Za-z0-9_]+)/\$factor$")
_MUL_FACTOR_RE = re.compile(r"^\$([A-Za-z0-9_]+)\*\$factor(?:/([0-9.eE+-]+))?$")
_SCALE_CONST_RE = re.compile(r"^\$([A-Za-z0-9_]+)([*/])([0-9.eE+-]+)$")
_MEAN_RE = re.compile(r"^Mean\(\s*\$([A-Za-z0-9_]+)\s*,\s*(\d+)\s*\)$")
_REF_RE = re.compile(r"^Ref\(\s*\$([A-Za-z0-9_]+)\s*,\s*(\d+)\s*\)$")
_DELTA_REF_RE = re.compile(r"^\$([A-Za-z0-9_]+)\s*-\s*Ref\(\s*\$([A-Za-z0-9_]+)\s*,\s*(\d+)\s*\)$")
_RECIP_RE = re.compile(r"^1/\(\s*\$([A-Za-z0-9_]+)\s*\+\s*([0-9.eE+-]+)\s*\)$")


def extract_rolling_requirements(expressions: list[str]) -> dict[str, int]:
    """Scan Qlib expressions for ``Mean($x, N)`` / ``Ref($x, N)`` historical tail lengths needed on disk."""
    needs: dict[str, int] = {}
    for expr in expressions:
        for m in re.finditer(r"\bMean\(\s*\$([A-Za-z0-9_]+)\s*,\s*(\d+)\s*\)", expr):
            col, win = m.group(1), int(m.group(2))
            if win > 1:
                needs[col] = max(needs.get(col, 0), win - 1)
        for m in re.finditer(r"\bRef\(\s*\$([A-Za-z0-9_]+)\s*,\s*(\d+)\s*\)", expr):
            col, lag = m.group(1), int(m.group(2))
            if lag > 0:
                needs[col] = max(needs.get(col, 0), lag)
    return needs


def _verify_loaded_tail_window(
    bl: SymbolDiskBaseline,
    col: str,
    need_h: int,
    cal_len: int,
    expr_str: str,
) -> np.ndarray | None:
    """Verify ``bl`` has loaded at least ``min(cal_len, need_h)`` historical slots for ``col``.

    Raises ``RealtimeDataIntegrityError`` when an un-preloaded rolling/lag expression lacks
    authoritative disk history, preventing silent collapse of ``Mean($col, N)`` to today's price.
    """
    req_len = min(cal_len, need_h) if cal_len > 0 else need_h
    if col in bl.loaded_tail_lens:
        loaded_len = bl.loaded_tail_lens[col]
    elif col in bl.tails:
        loaded_len = int(bl.tails[col].size)
    else:
        loaded_len = -1

    if req_len > 0 and loaded_len < req_len:
        raise RealtimeDataIntegrityError(
            f"实时表达式 '{expr_str}' 缺少标的 {bl.symbol} 字段 '{col}' 的历史基线数据 "
            f"(已加载窗口={loaded_len}, 需要历史窗口={req_len})，拒绝直接返回当日价格或截断数据。"
        )
    return bl.tails.get(col)


def evaluate_expression_for_today(
    expr: str,
    raw_df: pd.DataFrame,
    baselines: dict[str, SymbolDiskBaseline],
    *,
    cal_len: int = 0,
) -> pd.Series | None:
    """Evaluate a Qlib config expression on today's in-memory raw fields + authoritative disk tail."""
    s_expr = expr.strip()
    compact = s_expr.replace(" ", "")

    m_simple = _SIMPLE_FIELD_RE.match(compact)
    if m_simple:
        col = m_simple.group(1)
        return raw_df[col] if col in raw_df.columns else None

    m_div = _DIV_FACTOR_RE.match(compact)
    if m_div:
        col = m_div.group(1)
        if col in raw_df.columns and "factor" in raw_df.columns:
            return raw_df[col] / raw_df["factor"]
        return None

    m_mul_fac = _MUL_FACTOR_RE.match(compact)
    if m_mul_fac:
        col, denom_s = m_mul_fac.group(1), m_mul_fac.group(2)
        if col in raw_df.columns and "factor" in raw_df.columns:
            prod = raw_df[col] * raw_df["factor"]
            return prod / float(denom_s) if denom_s else prod
        return None

    m_scale = _SCALE_CONST_RE.match(compact)
    if m_scale:
        col, op, num_s = m_scale.group(1), m_scale.group(2), m_scale.group(3)
        if col in raw_df.columns:
            c = float(num_s)
            return raw_df[col] * c if op == "*" else raw_df[col] / c
        return None

    if compact == "$factor*$adjclose/$close":
        if {"factor", "adjclose", "close"}.issubset(raw_df.columns):
            return (raw_df["factor"] * raw_df["adjclose"]) / raw_df["close"]
        return None

    m_recip = _RECIP_RE.match(compact)
    if m_recip:
        col, eps = m_recip.group(1), float(m_recip.group(2))
        if col in raw_df.columns:
            return 1.0 / (raw_df[col] + eps)
        return None

    m_mean = _MEAN_RE.match(s_expr)
    if m_mean:
        col, win = m_mean.group(1), int(m_mean.group(2))
        if col not in raw_df.columns or win <= 0:
            return None
        if win == 1:
            return raw_df[col].copy()
        n_rows = len(raw_df)
        today_arr = raw_df[col].to_numpy(dtype=np.float64)
        hist_sums = np.zeros(n_rows, dtype=np.float64)
        hist_cnts = np.zeros(n_rows, dtype=np.float64)
        inst_list = raw_df.index.get_level_values("instrument")
        need_h = win - 1
        for idx, sym in enumerate(inst_list):
            bl = baselines.get(sym)
            if bl is None:
                continue
            hist = _verify_loaded_tail_window(bl, col, need_h, cal_len, s_expr)
            if hist is not None and hist.size > 0:
                h_slice = hist[-need_h:]
                fin = np.isfinite(h_slice)
                if np.any(fin):
                    hist_sums[idx] = float(h_slice[fin].sum())
                    hist_cnts[idx] = float(fin.sum())
        t_fin = np.isfinite(today_arr)
        tot_sums = hist_sums + np.where(t_fin, today_arr, 0.0)
        tot_cnts = hist_cnts + t_fin.astype(np.float64)
        out_vals = np.where(tot_cnts > 0.0, tot_sums / np.where(tot_cnts > 0.0, tot_cnts, 1.0), np.nan)
        return pd.Series(out_vals, index=raw_df.index, dtype=np.float64)

    m_ref = _REF_RE.match(s_expr)
    if m_ref:
        col, lag = m_ref.group(1), int(m_ref.group(2))
        if col not in raw_df.columns or lag < 0:
            return None
        if lag == 0:
            return raw_df[col].copy()
        out_vals = np.full(len(raw_df), np.nan, dtype=np.float64)
        inst_list = raw_df.index.get_level_values("instrument")
        for idx, sym in enumerate(inst_list):
            bl = baselines.get(sym)
            if bl is None:
                continue
            hist = _verify_loaded_tail_window(bl, col, lag, cal_len, s_expr)
            if hist is not None and hist.size >= lag:
                ref_val = float(hist[-lag])
                if math.isfinite(ref_val):
                    out_vals[idx] = ref_val
        return pd.Series(out_vals, index=raw_df.index, dtype=np.float64)

    m_delta = _DELTA_REF_RE.match(s_expr)
    if m_delta and m_delta.group(1) == m_delta.group(2):
        col, lag = m_delta.group(1), int(m_delta.group(3))
        if col not in raw_df.columns or lag <= 0:
            return None
        out_vals = np.full(len(raw_df), np.nan, dtype=np.float64)
        today_arr = raw_df[col].to_numpy(dtype=np.float64)
        inst_list = raw_df.index.get_level_values("instrument")
        for idx, sym in enumerate(inst_list):
            bl = baselines.get(sym)
            hist = _verify_loaded_tail_window(bl, col, lag, cal_len, s_expr) if bl is not None else None
            v_today = today_arr[idx]
            if not math.isfinite(v_today):
                continue
            if hist is not None and hist.size >= lag:
                ref_val = float(hist[-lag])
                if math.isfinite(ref_val):
                    out_vals[idx] = v_today - ref_val
        return pd.Series(out_vals, index=raw_df.index, dtype=np.float64)

    logger.debug("Unsupported Qlib realtime expression syntax (evaluated as NaN): %s", s_expr)
    return None


def evaluate_expression_frame(
    expressions: list[str],
    raw_df: pd.DataFrame,
    baselines: dict[str, SymbolDiskBaseline],
    *,
    cal_len: int = 0,
) -> pd.DataFrame:
    """Evaluate all configured Qlib expressions + adjustment helper columns into ``expr_df``."""
    all_exprs = list(
        dict.fromkeys(
            list(expressions)
            + ["$factor", "$factor*$adjclose/$close"]
        )
    )
    expr_cols: dict[str, pd.Series | float] = {}
    for expr in all_exprs:
        s_val = evaluate_expression_for_today(expr, raw_df, baselines, cal_len=cal_len)
        expr_cols[expr] = s_val if s_val is not None else np.nan
    return pd.DataFrame(expr_cols, index=raw_df.index, dtype=np.float64)
