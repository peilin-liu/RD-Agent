"""Historical screening metrics shared by the K-line stock list and screener."""

import math
import threading
import time
from collections import OrderedDict

import numpy as np
import pandas as pd

MA_PERIODS = (5, 10, 20, 30, 60, 250, 500)
# Leave room for suspensions when collecting 501 valid closes for MA500.
SCREENING_HISTORY_DAYS = max(250, 2 * max(MA_PERIODS) + 1)
CHIP_COST_FIELDS = ("weight_avg", "cost_50pct", "cost_15pct", "cost_85pct", "cost_5pct", "cost_95pct")


def chip_screening_fields(chips: dict) -> list[str]:
    fields = []
    if chips.get("rate_fields", {}).get("winner_rate"):
        fields.extend(["winner_rate", "winner_rate_position_250d", "winner_rate_change_5d", "winner_rate_change_20d"])
    prices = chips.get("price_fields", {})
    for suffix, lower, upper in ((70, "cost_15pct", "cost_85pct"), (90, "cost_5pct", "cost_95pct")):
        if prices.get(lower) and prices.get(upper):
            fields.extend([f"chip_concentration_{suffix}", f"chip_band_{suffix}_position"])
    for name, source in (("avg", "weight_avg"), ("median", "cost_50pct")):
        if prices.get(source):
            fields.append(f"chip_{name}_cost_bias")
    return fields


def chip_cost_metrics(close, costs: dict) -> dict:
    """Percent ratios using close and chip costs on the SAME price scale.

    Concentration is (upper-lower)/lower*100; smaller is tighter.
    Band positions are not clipped: values below 0 or above 100 are meaningful.
    """
    def positive(value):
        return value is not None and pd.notna(value) and math.isfinite(value) and value > 0

    def finite(value):
        return float(value) if math.isfinite(value) else None

    result = {}
    for name, source in (("avg", "weight_avg"), ("median", "cost_50pct")):
        cost = costs.get(source)
        result[f"chip_{name}_cost_bias"] = finite(100 * (close / cost - 1)) if positive(close) and positive(cost) else None
    for suffix, lower, upper in ((70, "cost_15pct", "cost_85pct"), (90, "cost_5pct", "cost_95pct")):
        lo, hi = costs.get(lower), costs.get(upper)
        result[f"chip_concentration_{suffix}"] = None
        result[f"chip_band_{suffix}_position"] = None
        if not (positive(lo) and positive(hi) and hi >= lo):
            continue
        result[f"chip_concentration_{suffix}"] = finite(100 * (hi - lo) / lo)
        if positive(close) and hi > lo:
            result[f"chip_band_{suffix}_position"] = finite(100 * (close - lo) / (hi - lo))
    return result


class ScreeningSnapshotCache:
    """Bounded per-provider cache; concurrent callers share one computation."""

    def __init__(self, ttl=300, max_entries=8):
        self.ttl = ttl
        self.max_entries = max_entries
        self._entries = OrderedDict()
        self._lock = threading.Lock()

    def get(self, key, compute, refresh=False):
        requested_at = time.monotonic()
        with self._lock:
            cached = self._entries.get(key)
            if cached is not None:
                created_at, rows = cached
                # A refresh already in flight also satisfies a later refresh.
                if time.monotonic() - created_at < self.ttl and (not refresh or created_at >= requested_at):
                    self._entries.move_to_end(key)
                    return [dict(row) for row in rows]
            rows = compute()
            self._entries[key] = (time.monotonic(), rows)
            self._entries.move_to_end(key)
            while len(self._entries) > self.max_entries:
                self._entries.popitem(last=False)
            # Prediction joins must not mutate the cached market data.
            return [dict(row) for row in rows]


def historical_screening_metrics(frame: pd.DataFrame, date: str, calendar=None) -> dict[str, dict]:
    """Use only data through date; input close is already price-adjusted.

    MA differences use consecutive valid trading observations, matching the
    chart's suspension filtering. Chip range position uses available observations
    in the last 250 market trading days, including the requested date.
    """
    end = pd.Timestamp(date)
    if frame.empty:
        return {}
    dates = pd.to_datetime(frame.index.get_level_values("date"))
    calendar_dates = pd.DatetimeIndex(pd.to_datetime(calendar)) if calendar is not None else dates
    trading_dates = calendar_dates[calendar_dates <= end].unique().sort_values()[-SCREENING_HISTORY_DAYS:]
    chip_dates = trading_dates[-250:]
    frame = frame.loc[dates.isin(trading_dates)]
    if frame.empty:
        return {}

    sub_dates = pd.to_datetime(frame.index.get_level_values("date")).to_numpy(dtype="datetime64[ns]")
    sub_insts = frame.index.get_level_values("instrument").to_numpy()
    order = np.lexsort((sub_dates, sub_insts))
    s_dates = sub_dates[order]
    s_insts = sub_insts[order]

    close_arr = (
        pd.to_numeric(frame["close"], errors="coerce").to_numpy(dtype=np.float64)[order]
        if "close" in frame.columns
        else None
    )
    vol_arr = (
        pd.to_numeric(frame["volume"], errors="coerce").to_numpy(dtype=np.float64)[order]
        if "volume" in frame.columns
        else None
    )
    wr_arr = (
        pd.to_numeric(frame["winner_rate"], errors="coerce").to_numpy(dtype=np.float64)[order]
        if "winner_rate" in frame.columns
        else None
    )

    end_ns = end.to_datetime64().astype("datetime64[ns]")
    chip_dates_ns = chip_dates.to_numpy(dtype="datetime64[ns]")
    chip_start_ns = chip_dates_ns[0] if chip_dates_ns.size > 0 else end_ns
    prev_5_ns = chip_dates_ns[-6] if chip_dates_ns.size > 5 else None
    prev_20_ns = chip_dates_ns[-21] if chip_dates_ns.size > 20 else None

    uniq_syms, start_idxs = np.unique(s_insts, return_index=True)
    end_idxs = np.empty_like(start_idxs)
    end_idxs[:-1] = start_idxs[1:]
    end_idxs[-1] = len(s_insts)

    empty_template = {
        **{f"ma{period}_slope": None for period in MA_PERIODS},
        "winner_rate": None,
        "winner_rate_position_250d": None,
        "winner_rate_change_5d": None,
        "winner_rate_change_20d": None,
    }
    result: dict[str, dict] = {}

    for k, sym in enumerate(uniq_syms):
        i0 = int(start_idxs[k])
        i1 = int(end_idxs[k])
        row = dict(empty_template)
        result[sym] = row
        if i0 >= i1 or s_dates[i1 - 1] != end_ns:
            continue

        if close_arr is not None:
            c_sub = close_arr[i0:i1]
            valid_c = np.isfinite(c_sub)
            if vol_arr is not None:
                v_sub = vol_arr[i0:i1]
                valid_c = valid_c & np.isfinite(v_sub) & (v_sub > 0.0)
            if valid_c[-1]:
                prices = c_sub[valid_c]
                n_p = prices.shape[0]
                last_p = float(prices[-1])
                for period in MA_PERIODS:
                    if n_p > period:
                        slope = (last_p - float(prices[-period - 1])) / period
                        if math.isfinite(slope):
                            row[f"ma{period}_slope"] = slope

        if wr_arr is not None and chip_dates_ns.size > 0:
            d_sub = s_dates[i0:i1]
            c0 = int(np.searchsorted(d_sub, chip_start_ns, side="left"))
            d_chip = d_sub[c0:]
            w_chip = wr_arr[i0 + c0 : i1]
            if w_chip.size > 0:
                cur_w = float(w_chip[-1])
                if math.isfinite(cur_w) and 0.0 <= cur_w <= 100.0:
                    row["winner_rate"] = cur_w
                    if prev_5_ns is not None:
                        p5 = int(np.searchsorted(d_chip, prev_5_ns, side="left"))
                        if p5 < d_chip.size and d_chip[p5] == prev_5_ns:
                            v5 = float(w_chip[p5])
                            if math.isfinite(v5) and 0.0 <= v5 <= 100.0:
                                row["winner_rate_change_5d"] = cur_w - v5
                    if prev_20_ns is not None:
                        p20 = int(np.searchsorted(d_chip, prev_20_ns, side="left"))
                        if p20 < d_chip.size and d_chip[p20] == prev_20_ns:
                            v20 = float(w_chip[p20])
                            if math.isfinite(v20) and 0.0 <= v20 <= 100.0:
                                row["winner_rate_change_20d"] = cur_w - v20
                    valid_w = w_chip[np.isfinite(w_chip) & (w_chip >= 0.0) & (w_chip <= 100.0)]
                    if valid_w.size >= 2:
                        lo_w = float(valid_w.min())
                        hi_w = float(valid_w.max())
                        if hi_w > lo_w:
                            row["winner_rate_position_250d"] = 100.0 * (cur_w - lo_w) / (hi_w - lo_w)

    return result
