"""Read-only Qlib ``.day.bin`` tail reader, strict CYQ checkpoint validator, and disk baseline loader."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import csv
import errno
import logging
import math
import os
from pathlib import Path

import numpy as np

from rdagent.core.region_config import benchmark_catalog_path
from rdagent.log.server.realtime.expressions import extract_rolling_requirements
from rdagent.log.server.realtime.models import (
    CHECKPOINT_VERSION,
    CYQ_SCALES,
    DiskBaselineSnapshot,
    RealtimeDataIntegrityError,
    StockCheckpoint,
    SymbolDiskBaseline,
    cyq_scales_for_region,
    expected_cyq_config_hash,
)
from tools.data.cyq.engine import load_checkpoint_fast

logger = logging.getLogger(__name__)
# Keep moderate concurrency (4-6 threads) to avoid random seek & GIL thrashing across 60k+ small .bin/.npz files
_DISK_IO_WORKERS = 6


def load_stock_checkpoint_readonly(path: Path) -> StockCheckpoint | None:
    """Load persisted ``state/cyq_daily/{region}/{SYMBOL}.npz`` in read-only mode via shared ``tools.data.cyq`` loader."""
    state = load_checkpoint_fast(path)
    if state is None:
        return None
    return StockCheckpoint.from_cyq_state(state)


def validate_stock_checkpoint(
    ckpt: StockCheckpoint | None,
    *,
    expected_symbol: str,
    disk_last_date: str = "",
    last_traded_date: str = "",
    last_traded_cal_pos: int = -1,
    expected_config_hash: str = "",
    expected_region: str = "cn",
) -> tuple[bool, str]:
    """Strictly validate a stock's persisted CYQ checkpoint metadata, continuity, and 3-scale arrays."""
    if ckpt is None:
        return False, "missing_checkpoint"

    exp_sym = expected_symbol.strip().upper()
    if ckpt.symbol.strip().upper() != exp_sym:
        return False, f"symbol_mismatch({ckpt.symbol}!={exp_sym})"

    if ckpt.version != CHECKPOINT_VERSION:
        return False, f"version_mismatch({ckpt.version}!={CHECKPOINT_VERSION})"

    if expected_region and ckpt.region and ckpt.region.strip().lower() != expected_region.strip().lower():
        return False, f"region_mismatch({ckpt.region}!={expected_region})"

    if expected_config_hash and ckpt.config_hash != expected_config_hash:
        return False, f"config_hash_mismatch({ckpt.config_hash or 'empty'}!={expected_config_hash})"

    if not ckpt.last_date:
        return False, "empty_last_date"
    if disk_last_date and ckpt.last_date > disk_last_date:
        return False, f"future_checkpoint_date({ckpt.last_date}>{disk_last_date})"
    if last_traded_date and ckpt.last_date < last_traded_date:
        return False, f"stale_checkpoint_date({ckpt.last_date}<{last_traded_date})"
    if last_traded_cal_pos >= 0 and ckpt.last_traded_pos >= 0 and ckpt.last_traded_pos != last_traded_cal_pos:
        return False, f"traded_pos_mismatch({ckpt.last_traded_pos}!={last_traded_cal_pos})"

    if not (math.isfinite(ckpt.scale_K) and ckpt.scale_K > 0.0):
        return False, f"invalid_scale_K({ckpt.scale_K})"

    if not isinstance(ckpt.scales, dict):
        return False, "invalid_scales_container"

    region_scales = cyq_scales_for_region(expected_region or ckpt.region or "cn")
    for spec in region_scales:
        st = ckpt.scales.get(spec.name)
        if st is None:
            return False, f"missing_scale({spec.name})"
        if not getattr(st, "initialized", False):
            return False, f"uninitialized_scale({spec.name})"
        if not (math.isfinite(st.decay_k) and abs(st.decay_k - spec.decay_k) <= 1e-6):
            return False, f"scale_decay_k_mismatch({spec.name}:{st.decay_k}!={spec.decay_k})"
        if not (math.isfinite(st.his_low) and math.isfinite(st.his_high) and 0.0 < st.his_low <= st.his_high):
            return False, f"invalid_his_range({spec.name}:{st.his_low}..{st.his_high})"
        if not (math.isfinite(st.cum_turnover) and st.cum_turnover >= 0.0):
            return False, f"invalid_cum_turnover({spec.name}:{st.cum_turnover})"
        if not getattr(ckpt, "_arrays_verified", False):
            if not (
                isinstance(st.dist, np.ndarray)
                and st.dist.ndim == 1
                and st.dist.size > 0
                and bool(np.all(np.isfinite(st.dist)))
                and bool(np.all(st.dist >= 0.0))
            ):
                return False, f"invalid_scale_dist({spec.name})"
            if not (
                isinstance(st.atom_x, np.ndarray)
                and isinstance(st.atom_w, np.ndarray)
                and st.atom_x.ndim == 1
                and st.atom_x.shape == st.atom_w.shape
                and bool(np.all(np.isfinite(st.atom_x)))
                and bool(np.all(np.isfinite(st.atom_w)))
                and bool(np.all(st.atom_w >= 0.0))
            ):
                return False, f"invalid_scale_atoms({spec.name})"
            mass = float(st.dist.sum()) + float(st.atom_w.sum())
            if not (math.isfinite(mass) and mass > 1e-6):
                return False, f"zero_chip_mass({spec.name}:{mass})"

    ckpt._arrays_verified = True
    return True, ""


def require_valid_stock_checkpoint(
    bl: SymbolDiskBaseline,
    *,
    disk_last_date: str = "",
    expected_config_hash: str = "",
    expected_region: str = "cn",
    verify_file_exists: bool = False,
) -> StockCheckpoint:
    """Validate an existing disk stock's CYQ checkpoint or raise ``RealtimeDataIntegrityError``."""
    if verify_file_exists and bl.ckpt_path is not None and not bl.ckpt_path.is_file():
        raise RealtimeDataIntegrityError(
            f"本地历史筹码检查点文件缺失 ({bl.symbol}: {bl.ckpt_path})。"
            "实时计算禁止使用当日成交替代历史筹码，请先运行离线数据日更脚本。"
        )
    ok, reason = validate_stock_checkpoint(
        bl.ckpt,
        expected_symbol=bl.symbol,
        disk_last_date=disk_last_date,
        last_traded_date=bl.last_traded_date,
        last_traded_cal_pos=bl.last_traded_cal_pos,
        expected_config_hash=expected_config_hash,
        expected_region=expected_region,
    )
    if not ok or bl.ckpt is None:
        raise RealtimeDataIntegrityError(
            f"本地历史筹码检查点缺失或校验失败 ({bl.symbol}: {reason})。"
            "实时计算禁止使用当日成交初始化老股票筹码，请先运行离线数据日更脚本。"
        )
    return bl.ckpt


def verify_all_equity_checkpoints(baseline: DiskBaselineSnapshot, *, region: str = "cn") -> None:
    """Fail fast if any active equity on disk is missing baseline bins or a valid 3-scale CYQ checkpoint."""
    if baseline.missing_symbols:
        sample_str = ", ".join(baseline.missing_symbols[:8])
        raise RealtimeDataIntegrityError(
            f"本地 Qlib 正式行情缺失在市股票基线数据 ({sample_str} 等共 {len(baseline.missing_symbols)} 只)，"
            "请先运行离线数据日更脚本维护正式数据。"
        )

    failures: list[str] = []
    for sym_u, bl in baseline.baselines.items():
        if bl.is_index:
            continue
        if bl.ckpt_path is not None and not bl.ckpt_path.is_file():
            failures.append(f"{sym_u}:missing_checkpoint_file")
            continue
        ok, reason = validate_stock_checkpoint(
            bl.ckpt,
            expected_symbol=sym_u,
            disk_last_date=baseline.disk_last_date,
            last_traded_date=bl.last_traded_date,
            last_traded_cal_pos=bl.last_traded_cal_pos,
            expected_config_hash=baseline.expected_config_hash,
            expected_region=region,
        )
        if not ok:
            failures.append(f"{sym_u}:{reason}")

    if failures:
        sample_str = ", ".join(failures[:8])
        if len(failures) > 8:
            sample_str += f" 等共 {len(failures)} 只"
        raise RealtimeDataIntegrityError(
            f"本地历史筹码检查点缺失或校验未通过 [{sample_str}]。"
            "实时行情功能不自行填充或重置老股票筹码，请先运行离线数据日更脚本维护正式数据。"
        )


def read_bin_tail(path: Path, cal_len: int, tail_len: int) -> np.ndarray | None:
    """Read the last ``tail_len`` calendar positions ``[cal_len - tail_len .. cal_len - 1]`` via ``os.pread``."""
    if tail_len <= 0:
        return None
    fd = -1
    try:
        fd = os.open(path, os.O_RDONLY)
        st_size = os.fstat(fd).st_size
        if st_size < 8 or (st_size % 4) != 0:
            return None
        hdr = os.pread(fd, 4, 0)
        if len(hdr) != 4:
            return None
        start_pos_f = float(np.frombuffer(hdr, dtype="<f4")[0])
        if not math.isfinite(start_pos_f) or int(start_pos_f) != start_pos_f:
            return None
        start_pos = int(start_pos_f)
        n_vals = (st_size // 4) - 1
        end_pos = start_pos + n_vals - 1
        win_start = max(0, cal_len - tail_len)
        out = np.full(cal_len - win_start, np.nan, dtype=np.float64)
        ov_lo = max(start_pos, win_start)
        ov_hi = min(end_pos, cal_len - 1)
        if ov_lo <= ov_hi:
            cnt = ov_hi - ov_lo + 1
            raw_vals = os.pread(fd, cnt * 4, 4 + (ov_lo - start_pos) * 4)
            vals = np.frombuffer(raw_vals, dtype="<f4")
            out[ov_lo - win_start : ov_lo - win_start + len(vals)] = vals
        return out
    except OSError as exc:
        if exc.errno != errno.ENOENT:
            logger.warning("Failed reading Qlib bin tail %s: %s", path, exc)
        return None
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass


def _read_last_valid_bar_from_full_bin(close_path: Path, fac_path: Path, cal_len: int) -> tuple[int, float, float] | None:
    """Fallback for long-suspended stocks (>30 days) to locate their exact last traded calendar position."""
    close_all = read_bin_tail(close_path, cal_len, cal_len)
    fac_all = read_bin_tail(fac_path, cal_len, cal_len)
    if close_all is None or fac_all is None:
        return None
    valid = np.flatnonzero(np.isfinite(close_all) & (close_all > 0.0) & np.isfinite(fac_all) & (fac_all > 0.0))
    if valid.size == 0:
        return None
    pos = int(valid[-1])
    return pos, float(close_all[pos]), float(fac_all[pos])


def ensure_baseline_rolling_tails(
    baselines: dict[str, SymbolDiskBaseline],
    mkt_dir: Path | None,
    cal_len: int,
    expressions: list[str],
) -> None:
    """On-demand load authoritative disk ``.day.bin`` tails for dynamically requested rolling/lag expressions."""
    if not baselines or not expressions:
        return
    needs = extract_rolling_requirements(expressions)
    if not needs or mkt_dir is None or cal_len <= 0:
        return

    for col, raw_need in needs.items():
        eff_need = min(cal_len, raw_need)
        if eff_need <= 0:
            continue
        targets = [
            bl
            for bl in baselines.values()
            if bl.loaded_tail_lens.get(col, int(bl.tails[col].size) if col in bl.tails else 0) < eff_need
        ]
        if not targets:
            continue

        def _read_col(bl_item: SymbolDiskBaseline) -> tuple[SymbolDiskBaseline, np.ndarray | None, bool]:
            p = mkt_dir / "features" / bl_item.symbol.lower() / f"{col}.day.bin"
            exists = p.exists()
            arr = read_bin_tail(p, cal_len, eff_need) if exists else None
            return bl_item, arr, exists

        any_exists = any((mkt_dir / "features" / bl_item.symbol.lower() / f"{col}.day.bin").exists() for bl_item in baselines.values())
        if not any_exists:
            raise RealtimeDataIntegrityError(
                f"本地 Qlib 正式数据不存在历史字段 '{col}.day.bin'，无法计算动态滚动表达式 {expressions}。"
            )

        if len(targets) > 64:
            with ThreadPoolExecutor(max_workers=_DISK_IO_WORKERS) as pool:
                results = list(pool.map(_read_col, targets))
        else:
            results = [_read_col(b) for b in targets]

        for bl_item, arr, _ in results:
            if arr is not None:
                bl_item.tails[col] = arr
            bl_item.loaded_tail_lens[col] = eff_need


def _last_positive(arr: np.ndarray | None) -> float:
    if arr is None or arr.size == 0:
        return float("nan")
    valid = arr[np.isfinite(arr) & (arr > 0.0)]
    return float(valid[-1]) if valid.size > 0 else float("nan")


def _at_traded_or_last_slot(arr: np.ndarray | None, cal_len: int, last_traded_cal_pos: int) -> float:
    """Return value strictly at the stock's latest traded calendar slot (never digging back into old pre-loss quarters!)."""
    if arr is None or arr.size == 0:
        return float("nan")
    win_start = max(0, cal_len - int(arr.size))
    rel_idx = last_traded_cal_pos - win_start
    if 0 <= rel_idx < arr.size:
        val = float(arr[rel_idx])
        return val if math.isfinite(val) else float("nan")
    val_end = float(arr[-1])
    return val_end if math.isfinite(val_end) else float("nan")


def load_disk_baseline_snapshot(
    provider_uri: str,
    symbols_path: str,
    region: str,
    all_symbols: list[str],
    index_symbols: set[str],
    configured_expressions: list[str],
    read_pool_constituents_fn,
) -> DiskBaselineSnapshot:
    """Load read-only historical tails, share capital anchors, and CYQ checkpoints from disk."""
    mkt_dir = Path(provider_uri).resolve()
    cal_file = mkt_dir / "calendars" / "day.txt"
    st = cal_file.stat()
    cal_lines = [ln.strip() for ln in cal_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
    cal_len = len(cal_lines)
    disk_last_date = cal_lines[-1] if cal_lines else ""

    data_root = mkt_dir.parents[2] if len(mkt_dir.parents) >= 3 else mkt_dir
    ckpt_dir = data_root / "state" / "cyq_daily" / region.lower()
    ckpt_dir_mtime_ns = ckpt_dir.stat().st_mtime_ns if ckpt_dir.is_dir() else 0
    cfg_hash = expected_cyq_config_hash(region) if region.strip().lower() in ("cn", "hk") else ""
    rolling_needs = extract_rolling_requirements(configured_expressions)

    def _load_one(sym: str) -> tuple[str, SymbolDiskBaseline | None]:
        su = sym.upper()
        fdir = mkt_dir / "features" / su.lower()
        if not fdir.is_dir():
            return su, None
        is_idx = su in index_symbols
        lookback = 30
        win_start = max(0, cal_len - lookback)
        close_t = read_bin_tail(fdir / "close.day.bin", cal_len, lookback)
        fac_t = read_bin_tail(fdir / "factor.day.bin", cal_len, lookback)
        last_cal_pos = -1
        last_close_qlib = float("nan")
        last_fac = float("nan")

        if close_t is not None and fac_t is not None:
            valid_bar = np.flatnonzero(np.isfinite(close_t) & (close_t > 0.0) & np.isfinite(fac_t) & (fac_t > 0.0))
            if valid_bar.size > 0:
                last_b = int(valid_bar[-1])
                last_cal_pos = win_start + last_b
                last_close_qlib = float(close_t[last_b])
                last_fac = float(fac_t[last_b])

        if last_cal_pos < 0:
            full_hit = _read_last_valid_bar_from_full_bin(fdir / "close.day.bin", fdir / "factor.day.bin", cal_len)
            if full_hit is None:
                return su, None
            last_cal_pos, last_close_qlib, last_fac = full_hit

        last_traded_date = cal_lines[last_cal_pos] if 0 <= last_cal_pos < cal_len else ""

        vol_t = read_bin_tail(fdir / "volume.day.bin", cal_len, lookback)
        mean_5d_vol = float("nan")
        if vol_t is not None and fac_t is not None:
            raw_vols = vol_t * fac_t
            v_ok = raw_vols[np.isfinite(raw_vols) & (raw_vols > 0.0)]
            if v_ok.size > 0:
                mean_5d_vol = float(v_ok[-5:].mean())

        if is_idx:
            hlo_t = read_bin_tail(fdir / "his_low.day.bin", cal_len, lookback)
            hhi_t = read_bin_tail(fdir / "his_high.day.bin", cal_len, lookback)
            tails_idx: dict[str, np.ndarray] = {}
            loaded_idx: dict[str, int] = {}
            for col, need_n in rolling_needs.items():
                eff_n = min(cal_len, need_n) if cal_len > 0 else need_n
                arr = read_bin_tail(fdir / f"{col}.day.bin", cal_len, eff_n)
                if arr is not None:
                    tails_idx[col] = arr
                loaded_idx[col] = eff_n
            return su, SymbolDiskBaseline(
                symbol=su,
                is_index=True,
                last_close_qlib=last_close_qlib,
                last_factor=last_fac,
                last_adjclose=float("nan"),
                last_free_share=float("nan"),
                last_float_share=float("nan"),
                last_total_share=float("nan"),
                last_total_mv=float("nan"),
                last_circ_mv=float("nan"),
                last_pe_ttm=float("nan"),
                last_pb=float("nan"),
                last_ps_ttm=float("nan"),
                last_dv_ttm=float("nan"),
                last_dv_ratio=float("nan"),
                last_his_low_qlib=_last_positive(hlo_t),
                last_his_high_qlib=_last_positive(hhi_t),
                mean_5d_vol_shares=mean_5d_vol,
                tails=tails_idx,
                ckpt=None,
                last_traded_cal_pos=last_cal_pos,
                last_traded_date=last_traded_date,
                loaded_tail_lens=loaded_idx,
                ckpt_path=None,
            )

        adj_t = read_bin_tail(fdir / "adjclose.day.bin", cal_len, lookback)
        rel_b = last_cal_pos - win_start
        if adj_t is not None and 0 <= rel_b < adj_t.size and math.isfinite(adj_t[rel_b]) and adj_t[rel_b] > 0:
            last_adj = float(adj_t[rel_b])
        else:
            last_adj = _last_positive(adj_t)
            if not math.isfinite(last_adj):
                last_adj = _last_positive(read_bin_tail(fdir / "adjclose.day.bin", cal_len, cal_len))

        ckpt_file = ckpt_dir / f"{su}.npz"
        ckpt = load_stock_checkpoint_readonly(ckpt_file)
        fs_val = (
            ckpt.last_free_share
            if (ckpt and math.isfinite(ckpt.last_free_share) and ckpt.last_free_share > 0)
            else _last_positive(read_bin_tail(fdir / "free_share.day.bin", cal_len, lookback))
        )
        fl_val = (
            ckpt.last_float_share
            if (ckpt and math.isfinite(ckpt.last_float_share) and ckpt.last_float_share > 0)
            else _last_positive(read_bin_tail(fdir / "float_share.day.bin", cal_len, lookback))
        )
        ts_val = (
            ckpt.last_total_share
            if (ckpt and math.isfinite(ckpt.last_total_share) and ckpt.last_total_share > 0)
            else _last_positive(read_bin_tail(fdir / "total_share.day.bin", cal_len, lookback))
        )

        tails: dict[str, np.ndarray] = {}
        loaded_lens: dict[str, int] = {}
        for col in set(rolling_needs.keys()) | {"pe_ttm", "pb", "ps_ttm", "ps", "dv_ttm", "dv_ratio", "total_mv", "circ_mv"}:
            need_n = max(rolling_needs.get(col, 0), 5)
            eff_n = min(cal_len, need_n) if cal_len > 0 else need_n
            arr = read_bin_tail(fdir / f"{col}.day.bin", cal_len, eff_n)
            if arr is not None:
                tails[col] = arr
            loaded_lens[col] = eff_n

        # Strictly read valuation anchors ONLY at the latest traded calendar position (never scanning
        # backwards across 119 days, which would resurrect pre-loss positive PE on currently loss-making stocks!).
        return su, SymbolDiskBaseline(
            symbol=su,
            is_index=False,
            last_close_qlib=last_close_qlib,
            last_factor=last_fac,
            last_adjclose=last_adj,
            last_free_share=fs_val,
            last_float_share=fl_val,
            last_total_share=ts_val,
            last_total_mv=_at_traded_or_last_slot(tails.get("total_mv"), cal_len, last_cal_pos),
            last_circ_mv=_at_traded_or_last_slot(tails.get("circ_mv"), cal_len, last_cal_pos),
            last_pe_ttm=_at_traded_or_last_slot(tails.get("pe_ttm"), cal_len, last_cal_pos),
            last_pb=_at_traded_or_last_slot(tails.get("pb"), cal_len, last_cal_pos),
            last_ps_ttm=_at_traded_or_last_slot(tails.get("ps_ttm"), cal_len, last_cal_pos),
            last_dv_ttm=_at_traded_or_last_slot(tails.get("dv_ttm"), cal_len, last_cal_pos),
            last_dv_ratio=_at_traded_or_last_slot(tails.get("dv_ratio"), cal_len, last_cal_pos),
            last_his_low_qlib=float("nan"),
            last_his_high_qlib=float("nan"),
            mean_5d_vol_shares=mean_5d_vol,
            tails=tails,
            ckpt=ckpt,
            last_traded_cal_pos=last_cal_pos,
            last_traded_date=last_traded_date,
            loaded_tail_lens=loaded_lens,
            ckpt_path=ckpt_file,
            last_ps=_at_traded_or_last_slot(tails.get("ps"), cal_len, last_cal_pos),
        )

    baselines: dict[str, SymbolDiskBaseline] = {}
    missing_symbols: list[str] = []
    with ThreadPoolExecutor(max_workers=_DISK_IO_WORKERS) as pool:
        for su, bl in pool.map(_load_one, all_symbols):
            if bl is not None:
                baselines[su] = bl
            elif su not in index_symbols:
                missing_symbols.append(su)

    index_pools: dict[str, list[str]] = {}
    cat_path = benchmark_catalog_path(symbols_path, region)
    if cat_path.is_file():
        with cat_path.open("r", encoding="utf-8-sig", newline="") as f:
            for row in csv.DictReader(f):
                idx_sym = (row.get("symbol") or "").strip().upper()
                pool_name = (row.get("pool") or "").strip()
                if idx_sym and pool_name and idx_sym not in index_pools:
                    members = read_pool_constituents_fn(pool_name)
                    if members:
                        index_pools[idx_sym] = [m["symbol"].upper() for m in members if m.get("symbol")]

    return DiskBaselineSnapshot(
        disk_last_date=disk_last_date,
        cal_len=cal_len,
        day_txt_mtime_ns=st.st_mtime_ns,
        data_root=data_root,
        baselines=baselines,
        index_pools=index_pools,
        mkt_dir=mkt_dir,
        ckpt_dir=ckpt_dir,
        ckpt_dir_mtime_ns=ckpt_dir_mtime_ns,
        expected_config_hash=cfg_hash,
        missing_symbols=sorted(missing_symbols),
    )
