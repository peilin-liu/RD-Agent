"""In-memory real-time DataFrame overlay and atomic versioned view snapshot."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import threading
from typing import Any

import numpy as np
import pandas as pd

from rdagent.log.server.realtime.baseline import ensure_baseline_rolling_tails
from rdagent.log.server.realtime.expressions import evaluate_expression_for_today
from rdagent.log.server.realtime.models import SymbolDiskBaseline
from rdagent.log.server.screening import ScreeningSnapshotCache


@dataclass
class RealtimeMemoryOverlay:
    """In-memory single-day market & CYQ snapshot aligned to ``D.features`` schema."""

    trade_date: str
    updated_at: str
    quote_time: str
    revision: int
    stocks_count: int
    indices_count: int
    cyq_stocks_count: int
    cyq_indices_count: int
    servers_used: list[str]
    healthy_servers_total: int
    elapsed_sec: float
    raw_df: pd.DataFrame
    expr_df: pd.DataFrame
    baselines: dict[str, SymbolDiskBaseline] = field(repr=False, default_factory=dict)
    csi_sources: dict[str, str] = field(default_factory=dict)
    mkt_dir: Path | None = field(repr=False, default=None)
    cal_len: int = field(repr=False, default=0)
    _expr_lock: threading.Lock = field(repr=False, default_factory=threading.Lock)

    def select(self, instruments: list[str], fields: list[str]) -> pd.DataFrame:
        """Slice today's in-memory DataFrame matching ``D.features`` output schema without mutating ``expr_df`` in place."""
        if not instruments or not fields or self.expr_df.empty:
            return pd.DataFrame()

        missing = [f for f in fields if f not in self.expr_df.columns]
        if missing:
            with self._expr_lock:
                still_missing = [f for f in missing if f not in self.expr_df.columns]
                if still_missing:
                    # Dynamically backfill required historical tails from authoritative disk .day.bin
                    # before evaluating un-preloaded rolling/lag expressions (e.g. Mean($close, 120)).
                    ensure_baseline_rolling_tails(self.baselines, self.mkt_dir, self.cal_len, still_missing)
                    extra_cols: dict[str, Any] = {}
                    for f in still_missing:
                        col_s = evaluate_expression_for_today(
                            f,
                            self.raw_df,
                            self.baselines,
                            cal_len=self.cal_len,
                        )
                        extra_cols[f] = col_s if col_s is not None else np.nan
                    extra_df = pd.DataFrame(extra_cols, index=self.expr_df.index, dtype=np.float64)
                    # Atomic copy-on-write column extension so concurrent readers never see half-mutated blocks
                    self.expr_df = pd.concat([self.expr_df, extra_df], axis=1)

        expr_snap = self.expr_df
        ts = pd.Timestamp(self.trade_date)
        upper_map = {str(s).upper(): s for s in instruments}
        target_keys = [(ts, su) for su in upper_map if (ts, su) in expr_snap.index]
        if not target_keys:
            return pd.DataFrame()

        sub = expr_snap.loc[target_keys, list(fields)].copy()
        if any(upper_map[su] != su for _, su in target_keys):
            sub.index = pd.MultiIndex.from_tuples(
                [(d, upper_map[su]) for d, su in sub.index],
                names=["date", "instrument"],
            )
        return sub.sort_index()


class PriceAnchorStore:
    """Thread-safe QFQ adjustment anchor store scoped to a single published view generation."""

    def __init__(self, initial: dict[tuple[str, str], dict[str, Any]] | None = None) -> None:
        self._lock = threading.Lock()
        self._anchors: dict[tuple[str, str], dict[str, Any]] = dict(initial) if initial else {}

    def get_many(self, symbols: list[str], as_of_end: str) -> tuple[dict[str, dict[str, Any]], list[str]]:
        with self._lock:
            found: dict[str, dict[str, Any]] = {}
            missing: list[str] = []
            for sym in symbols:
                entry = self._anchors.get((sym, as_of_end))
                if entry is not None:
                    found[sym] = entry
                else:
                    missing.append(sym)
            return found, missing

    def put_many(self, entries: dict[tuple[str, str], dict[str, Any]]) -> None:
        if not entries:
            return
        with self._lock:
            self._anchors.update(entries)

    def snapshot_dict(self) -> dict[tuple[str, str], dict[str, Any]]:
        with self._lock:
            return dict(self._anchors)


@dataclass(frozen=True)
class RealtimePublishedView:
    """Atomically published point-in-time market view binding overlay, QFQ anchors, and screening cache.

    Swapped via a single reference assignment on ``QlibDataProvider`` so concurrent HTTP requests
    never observe a torn state between quote rows, adjustment factors, and screening snapshots.
    """

    generation: int
    disk_start: str
    disk_end: str
    cal_mtime_ns: int
    overlay: RealtimeMemoryOverlay | None
    anchor_store: PriceAnchorStore
    screening_cache: ScreeningSnapshotCache

    @property
    def active_overlay(self) -> RealtimeMemoryOverlay | None:
        if self.overlay is None or not self.overlay.trade_date:
            return None
        if self.disk_end and self.overlay.trade_date <= self.disk_end:
            return None
        return self.overlay

    @property
    def data_range(self) -> tuple[str, str]:
        ov = self.active_overlay
        if ov is not None:
            return (self.disk_start, ov.trade_date)
        return (self.disk_start, self.disk_end)

    @property
    def status_dict(self) -> dict[str, Any]:
        ov = self.active_overlay
        if ov is None:
            return {"active": False, "generation": self.generation}
        return {
            "active": True,
            "generation": self.generation,
            "trade_date": ov.trade_date,
            "quote_time": ov.quote_time,
            "updated_at": ov.updated_at,
            "revision": ov.revision,
            "stocks_count": ov.stocks_count,
            "indices_count": ov.indices_count,
            "cyq_stocks_count": ov.cyq_stocks_count,
            "cyq_indices_count": ov.cyq_indices_count,
            "servers_used_count": len(ov.servers_used),
            "healthy_servers_total": ov.healthy_servers_total,
            "elapsed_sec": ov.elapsed_sec,
        }


def build_published_view(
    *,
    generation: int,
    disk_start: str,
    disk_end: str,
    cal_mtime_ns: int,
    overlay: RealtimeMemoryOverlay | None,
) -> RealtimePublishedView:
    """Construct a complete, pre-seeded ``RealtimePublishedView`` ready for atomic single-pointer publication."""
    seeded_anchors: dict[tuple[str, str], dict[str, Any]] = {}
    if overlay is not None and (not disk_end or overlay.trade_date > disk_end):
        td = overlay.trade_date
        if "factor" in overlay.raw_df.columns:
            for (_, sym_u), fac_v in overlay.raw_df["factor"].items():
                if pd.notna(fac_v) and float(fac_v) > 0.0:
                    seeded_anchors[(sym_u, td)] = {
                        "date": td,
                        "factor": float(fac_v),
                    }
        # Pre-seed suspended stocks' latest baseline anchors for today's view as well
        for sym_u, bl in overlay.baselines.items():
            if (sym_u, td) not in seeded_anchors and pd.notna(bl.last_factor) and float(bl.last_factor) > 0.0:
                if disk_end:
                    seeded_anchors[(sym_u, td)] = {
                        "date": disk_end,
                        "factor": float(bl.last_factor),
                    }

    return RealtimePublishedView(
        generation=generation,
        disk_start=disk_start,
        disk_end=disk_end,
        cal_mtime_ns=cal_mtime_ns,
        overlay=overlay,
        anchor_store=PriceAnchorStore(seeded_anchors),
        screening_cache=ScreeningSnapshotCache(),
    )
