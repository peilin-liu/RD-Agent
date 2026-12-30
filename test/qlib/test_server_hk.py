"""Unit tests for HK Data Explorer endpoints and 7727 realtime overlay."""

from __future__ import annotations

from datetime import time as dt_time
import unittest

import numpy as np
import pandas as pd

from rdagent.log.server.realtime import (
    RealtimeDataContinuityError,
    build_realtime_overlay,
)
from rdagent.log.server.realtime.hk_service import (
    _build_hk_equity_row,
    _build_hk_index_row,
    _fetch_hk_macex_quotes,
    _verify_hk_continuity,
    hk_elapsed_trading_minutes,
    hk_symbol_to_macex,
)
from rdagent.log.server.realtime.models import SymbolDiskBaseline, cyq_scales_for_region


class HKRealtimeOverlayTests(unittest.TestCase):
    def test_hk_symbol_to_macex_and_trading_minutes(self):
        self.assertEqual(hk_symbol_to_macex("00700.HK"), (31, "00700"))
        self.assertEqual(hk_symbol_to_macex("08003.HK"), (48, "08003"))
        self.assertEqual(hk_symbol_to_macex("0700.HK"), (31, "00700"))
        self.assertEqual(hk_symbol_to_macex("HSI"), (27, "HSI"))
        self.assertEqual(hk_symbol_to_macex("HSCEI"), (27, "HZ5014"))
        self.assertEqual(hk_symbol_to_macex("HSTECH"), (27, "HZ5017"))
        self.assertIsNone(hk_symbol_to_macex("000001.SZ"))

        self.assertEqual(hk_elapsed_trading_minutes(dt_time(9, 25)), 1.0)
        self.assertEqual(hk_elapsed_trading_minutes(dt_time(10, 30)), 60.0)
        self.assertEqual(hk_elapsed_trading_minutes(dt_time(12, 30)), 150.0)
        self.assertEqual(hk_elapsed_trading_minutes(dt_time(14, 0)), 210.0)
        self.assertEqual(hk_elapsed_trading_minutes(dt_time(16, 5)), 330.0)

    def test_hk_equity_and_index_row_construction_and_ex_date(self):
        bl = SymbolDiskBaseline(
            symbol="00700.HK",
            is_index=False,
            last_close_qlib=10.0,
            last_factor=0.1,
            last_adjclose=200.0,
            last_free_share=float("nan"),
            last_float_share=900000.0,
            last_total_share=900000.0,
            last_total_mv=90000000.0,
            last_circ_mv=90000000.0,
            last_pe_ttm=12.0,
            last_pb=2.2,
            last_ps_ttm=float("nan"),
            last_dv_ttm=1.5,
            last_dv_ratio=float("nan"),
            last_his_low_qlib=float("nan"),
            last_his_high_qlib=float("nan"),
            mean_5d_vol_shares=10_000_000.0,
            last_ps=4.0,
        )
        qf = {
            "open": 98.5,
            "high": 100.0,
            "low": 97.5,
            "close": 99.0,
            "pre_close": 98.0,
            "vol": 12_000_000.0,
            "amount": 1_188_000_000.0,
            "total_shares": 900000.0,
            "float_shares": 900000.0,
            "turnover": 0.1333,
            "vol_ratio": 1.2,
            "pe_ttm": 11.9,
            "net_assets": 45.0,
            "dividend_yield_rate": 1.55,
        }
        row, cyq_ok = _build_hk_equity_row(sym_u="00700.HK", qf=qf, bl=bl, el_mins=330.0)
        self.assertIsNotNone(row)
        self.assertFalse(cyq_ok)
        expected_factor = 0.1 * (100.0 / 98.0)
        self.assertAlmostEqual(row["factor"], expected_factor, places=6)
        self.assertAlmostEqual(row["close"] / row["factor"], 99.0, places=5)
        self.assertAlmostEqual(row["amount"], 1_188_000_000.0, places=2)
        self.assertAlmostEqual(row["turnover"], 0.001333, places=6)
        self.assertAlmostEqual(row["pe_ttm"], 11.9, places=5)
        self.assertAlmostEqual(row["pb"], 99.0 / 45.0, places=5)
        self.assertAlmostEqual(row["ps"], 4.0 * (99.0 / 98.0), places=5)
        self.assertAlmostEqual(row["dv_ttm"], 1.55, places=5)

        # Loss-making PE <= 0 must become NaN
        qf_loss = {**qf, "pe_ttm": -8.5}
        row_loss, _ = _build_hk_equity_row(sym_u="00020.HK", qf=qf_loss, bl=bl, el_mins=330.0)
        self.assertIsNotNone(row_loss)
        self.assertTrue(np.isnan(row_loss["pe_ttm"]))

        bl_idx = SymbolDiskBaseline(
            symbol="HSI",
            is_index=True,
            last_close_qlib=1.0,
            last_factor=0.00005,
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
            last_his_low_qlib=float("nan"),
            last_his_high_qlib=float("nan"),
            mean_5d_vol_shares=100_000_000.0,
        )
        idx_row = _build_hk_index_row(
            qf={
                "open": 22500.0,
                "high": 22600.0,
                "low": 22400.0,
                "close": 22550.0,
                "pre_close": 22400.0,
                "vol": 120_000_000.0,
                "amount": 51_000_000_000.0,
                "vol_ratio": 1.85,
            },
            bl=bl_idx,
            el_mins=330.0,
        )
        self.assertIsNotNone(idx_row)
        self.assertAlmostEqual(idx_row["close"] / idx_row["factor"], 22550.0, places=4)
        self.assertAlmostEqual(idx_row["amount"], 51_000_000_000.0, places=1)
        self.assertAlmostEqual(idx_row["volume_ratio"], 1.85, places=5)

    def test_build_realtime_overlay_rejects_unsupported_region(self):
        with self.assertRaisesRegex(ValueError, "CN/HK"):
            build_realtime_overlay(region="us")

    def test_hk_continuity_check_rejects_missing_intermediate_session(self):
        class _Bar:
            def __init__(self, iso_d: str):
                self.datetime = pd.Timestamp(iso_d)

        class _FakeClient:
            def goods_kline(self, *args, **kwargs):
                return [_Bar("2026-12-24"), _Bar("2026-12-28"), _Bar("2026-12-29")]

        with self.assertRaisesRegex(RealtimeDataContinuityError, "缺失中间交易日"):
            _verify_hk_continuity(_FakeClient(), disk_last_date="2026-12-24")

        td, _ = _verify_hk_continuity(_FakeClient(), disk_last_date="2026-12-28")
        self.assertEqual(td, "2026-12-29")

    def test_hk_macex_quotes_rotates_batches_across_multiple_hosts(self):
        class _FakeQuote:
            def __init__(self, market: int, code: str):
                self.market = market
                self.code = code
                self.fields = {"close": 10.0}

        calls: dict[str, int] = {"h1": 0, "h2": 0, "h3": 0}

        class _FakeMacEx:
            def __init__(self, label: str):
                self.label = label

            def goods_quotes(self, batch, fields=None):
                calls[self.label] += 1
                return [_FakeQuote(m, c) for m, c in batch]

        syms = [f"{i:05d}.HK" for i in range(1, 200)] + ["HSI"]
        clients = [(_FakeMacEx("h1"), "h1"), (_FakeMacEx("h2"), "h2"), (_FakeMacEx("h3"), "h3")]
        eq_q, idx_q, used = _fetch_hk_macex_quotes(clients, symbols=syms, index_symbols={"HSI"})
        self.assertEqual(len(eq_q), 199)
        self.assertIn("HSI", idx_q)
        self.assertEqual(sorted(used), ["h1", "h2", "h3"])
        self.assertTrue(all(v >= 1 for v in calls.values()))

    def test_hk_scales_and_ccass_free_share_turnover_rate_f(self):
        hk_scales = {s.name: s.decay_k for s in cyq_scales_for_region("hk")}
        cn_scales = {s.name: s.decay_k for s in cyq_scales_for_region("cn")}
        self.assertEqual(hk_scales, {"main": 1.5, "slow": 1.0, "fast": 2.5})
        self.assertEqual(cn_scales, {"main": 1.0, "slow": 0.5, "fast": 1.5})

        bl = SymbolDiskBaseline(
            symbol="00005.HK",
            is_index=False,
            last_close_qlib=10.0,
            last_factor=0.1,
            last_adjclose=100.0,
            last_free_share=640_000.0,  # CCASS free_share (万股)
            last_float_share=1_700_000.0,
            last_total_share=1_700_000.0,
            last_total_mv=170_000_000.0,
            last_circ_mv=170_000_000.0,
            last_pe_ttm=9.3,
            last_pb=1.38,
            last_ps_ttm=float("nan"),
            last_dv_ttm=4.74,
            last_dv_ratio=float("nan"),
            last_his_low_qlib=float("nan"),
            last_his_high_qlib=float("nan"),
            mean_5d_vol_shares=10_000_000.0,
            last_ps=float("nan"),
        )
        qf = {
            "open": 100.0,
            "high": 101.0,
            "low": 99.0,
            "close": 100.0,
            "pre_close": 100.0,
            "vol": 6_400_000.0,  # 640万股 -> 1.0% of 640,000万 CCASS free_share
            "amount": 640_000_000.0,
            "total_shares": 1_700_000.0,
            "float_shares": 1_700_000.0,
            "turnover": 0.3765,
        }
        row, _ = _build_hk_equity_row(sym_u="00005.HK", qf=qf, bl=bl, el_mins=330.0)
        self.assertIsNotNone(row)
        self.assertAlmostEqual(row["free_share"], 640_000.0, places=3)
        self.assertAlmostEqual(row["turnover_rate_f"], 0.1, places=5)  # 640万 / 640,000万 * 100 = 0.1%


if __name__ == "__main__":
    unittest.main()
