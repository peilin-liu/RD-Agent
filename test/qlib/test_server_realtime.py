import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import numpy as np
import pandas as pd

from rdagent.log.server import app as server
from rdagent.log.server import realtime as rt


class TDXRotationAndConfigTests(unittest.TestCase):
    def test_parse_tdx_connect_cfg_filters_overseas_and_non_7709(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "connect.cfg"
            content = "\n".join(
                [
                    "[HQHOST]",
                    "HostName01=国金成都电信主站1",
                    "IPAddress01=218.6.170.47",
                    "Port01=7709",
                    "HostName02=港澳资讯海外站",
                    "IPAddress02=203.100.1.2",
                    "Port02=7709",
                    "HostName03=期货扩展行情",
                    "IPAddress03=114.80.63.12",
                    "Port03=7727",
                    "HostName04=深圳电信主站",
                    "IPAddress04=14.17.75.71",
                    "Port04=7709",
                ]
            )
            cfg.write_bytes(content.encode("gb18030"))
            hosts = rt.parse_tdx_connect_cfg(cfg)
            self.assertEqual(hosts, ["218.6.170.47:7709", "14.17.75.71:7709"])

    def test_rotator_advances_disjoint_server_slices_across_calls(self):
        rotator = rt.TDXServerRotator(health_ttl=3600.0, window_size=4)
        rotator._healthy_hosts = [f"10.0.0.{i}:7709" for i in range(1, 11)]
        rotator._last_probe_at = 1e12  # prevent live network probe in unit test
        with patch("time.monotonic", return_value=1e12 + 1.0):
            w1, tot1 = rotator.next_window()
            w2, tot2 = rotator.next_window()
            w3, tot3 = rotator.next_window()
        self.assertEqual(tot1, 10)
        self.assertEqual(tot2, 10)
        self.assertEqual(tot3, 10)
        self.assertEqual(w1, ["10.0.0.1:7709", "10.0.0.2:7709", "10.0.0.3:7709", "10.0.0.4:7709"])
        self.assertEqual(w2, ["10.0.0.5:7709", "10.0.0.6:7709", "10.0.0.7:7709", "10.0.0.8:7709"])
        self.assertEqual(w3, ["10.0.0.9:7709", "10.0.0.10:7709", "10.0.0.1:7709", "10.0.0.2:7709"])

    def test_rotator_loads_persisted_probe_cache_without_network_probing(self):
        import json

        with tempfile.TemporaryDirectory() as tmp:
            cache_file = Path(tmp) / "tdx_servers.json"
            cache_file.write_text(
                json.dumps(
                    {
                        "probed_at": "2026-12-21 18:45:00",
                        "total_candidates": 130,
                        "healthy_count": 3,
                        "unreachable_count": 127,
                        "servers": [
                            {"host": "14.17.75.71:7709", "name": "深圳电信主站Z1", "source": "国内券商主站", "latency_ms": 7.5},
                            {"host": "119.147.212.81:7709", "name": "招商证券深圳行情", "source": "国内券商主站", "latency_ms": 8.1},
                            {"host": "180.153.18.170:7709", "name": "上海电信主站Z1", "source": "国内券商主站", "latency_ms": 22.4},
                        ],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            rotator = rt.TDXServerRotator(window_size=2, cache_path=cache_file)
            st = rotator.get_status()
            self.assertEqual(st["source_mode"], "persisted_probe")
            self.assertEqual(st["healthy_count"], 3)
            self.assertEqual(st["probed_at"], "2026-12-21 18:45:00")
            w1, tot = rotator.next_window()
            w2, _ = rotator.next_window()
            self.assertEqual(tot, 3)
            self.assertEqual(w1, ["14.17.75.71:7709", "119.147.212.81:7709"])
            self.assertEqual(w2, ["180.153.18.170:7709", "14.17.75.71:7709"])


class RealtimeCYQMathTests(unittest.TestCase):
    def test_multiscale_stock_cyq_handles_range_and_limit_up_point_atoms(self):
        # Day 1: normal range bar [18.0, 22.0], close=20.0, vwap=20.0, turnover=0.20
        out1, states1 = rt.advance_stock_multiscale_one_day(
            ckpt=None,
            low_qlib=18.0,
            high_qlib=22.0,
            close_qlib=20.0,
            vwap_qlib=20.0,
            turnover_frac=0.20,
            scale_K=2.5,
        )
        self.assertEqual(set(out1.keys()), set(rt.EQUITY_CYQ_COLUMNS))
        self.assertAlmostEqual(out1["his_low"], 18.0, places=9)
        self.assertAlmostEqual(out1["his_high"], 22.0, places=9)
        self.assertTrue(18.0 <= out1["cost_5pct"] <= out1["cost_50pct"] <= out1["cost_95pct"] <= 22.0)
        self.assertAlmostEqual(out1["winner_rate"], 50.0, delta=2.0)

        ckpt1 = rt.StockCheckpoint(
            symbol="002241.SZ",
            last_date="2026-12-18",
            scale_K=2.5,
            last_free_share=300000.0,
            last_float_share=320000.0,
            last_total_share=340000.0,
            last_share_factor=1.0,
            scales=states1,
        )

        # Day 2: single-price one-word limit-up bar (high == low == close == 24.0), turnover=0.10
        out2, states2 = rt.advance_stock_multiscale_one_day(
            ckpt=ckpt1,
            low_qlib=24.0,
            high_qlib=24.0,
            close_qlib=24.0,
            vwap_qlib=24.0,
            turnover_frac=0.10,
            scale_K=2.5,
        )
        # All prior chips (90% remaining on main k=1.0) are strictly below 24.0 -> winner_rate == 90.0%!
        # Slow scale (k=0.5 -> decay=0.05 -> 95% prior chips) -> cyq_s_winner_rate == 95.0%!
        # Fast scale (k=1.5 -> decay=0.15 -> 85% prior chips) -> cyq_f_winner_rate == 85.0%!
        self.assertAlmostEqual(out2["winner_rate"], 90.0, places=9)
        self.assertAlmostEqual(out2["cyq_s_winner_rate"], 95.0, places=9)
        self.assertAlmostEqual(out2["cyq_f_winner_rate"], 85.0, places=9)
        self.assertEqual(states2["main"].atom_w.size, 1)
        self.assertAlmostEqual(float(states2["main"].atom_w[0]), 0.10, places=12)

        # Synthesize index CYQ from two constituents with equal free_mv weights
        _, states_b = rt.advance_stock_multiscale_one_day(
            ckpt=None,
            low_qlib=10.0,
            high_qlib=10.0,
            close_qlib=10.0,
            vwap_qlib=10.0,
            turnover_frac=0.25,
            scale_K=1.0,
        )
        idx_cyq = rt.synthesize_index_cyq_one_day(
            constituents=["002241.SZ", "600519.SH"],
            stock_states_by_sym={"002241.SZ": states2, "600519.SH": states_b},
            stock_close_hfq_by_sym={"002241.SZ": 24.0 * 2.5, "600519.SH": 10.0},
            stock_free_mv_by_sym={"002241.SZ": 1000.0, "600519.SH": 1000.0},
            index_close_qlib=4000.0,
            index_his_low_qlib=3000.0,
            index_his_high_qlib=4500.0,
        )
        self.assertEqual(set(idx_cyq.keys()), set(rt.INDEX_CYQ_COLUMNS))
        # 002241.SZ has 90% winning mass, 600519.SH has 0% winning mass (100% break-even atom at close) -> average 45%!
        self.assertAlmostEqual(idx_cyq["winner_rate"], 45.0, places=9)
        self.assertAlmostEqual(idx_cyq["cyq_s_winner_rate"], 47.5, places=9)
        self.assertAlmostEqual(idx_cyq["cyq_f_winner_rate"], 42.5, places=9)

    def test_exact_parity_against_reference_cyq_engine_if_available(self):
        import sys

        if Path("/home/projects/qlib").is_dir() and "/home/projects/qlib" not in sys.path:
            sys.path.insert(0, "/home/projects/qlib")
        try:
            from tools.data.cyq.engine import advance_cyq_multiscale, config_for_region
            from tools.data.cyq.index_engine import (
                REL_N_BINS,
                accumulate_snapshot_state_to_slots,
                finalize_slot_metrics,
            )
        except Exception:
            self.skipTest("tools.data.cyq with numba not installed in current test python")

        rng = np.random.default_rng(42)
        n_days = 12
        lows = np.linspace(15.0, 22.0, n_days) + rng.uniform(-0.4, 0.4, n_days)
        highs = lows + rng.uniform(0.0, 1.5, n_days)
        highs[5] = lows[5]  # include single-price point-mass session
        closes = lows + rng.uniform(0.0, 1.0, n_days) * (highs - lows)
        vwaps = lows + rng.uniform(0.2, 0.8, n_days) * (highs - lows)
        turns = rng.uniform(0.01, 0.18, n_days)
        traded = np.ones(n_days, dtype=np.uint8)
        scale_K = 3.25

        cfg = config_for_region("cn")
        ref_cols, ref_states = advance_cyq_multiscale(
            config=cfg,
            scale_states={},
            low_hfq=lows * scale_K,
            high_hfq=highs * scale_K,
            close_hfq=closes * scale_K,
            vwap_hfq=vwaps * scale_K,
            turnover_frac=turns,
            traded=traded,
            scale_K=scale_K,
        )

        ckpt = None
        last_out = {}
        last_states = {}
        for i in range(n_days):
            last_out, last_states = rt.advance_stock_multiscale_one_day(
                ckpt=ckpt,
                low_qlib=float(lows[i]),
                high_qlib=float(highs[i]),
                close_qlib=float(closes[i]),
                vwap_qlib=float(vwaps[i]),
                turnover_frac=float(turns[i]),
                scale_K=scale_K,
            )
            ckpt = rt.StockCheckpoint(
                symbol="002241.SZ",
                last_date=f"2026-12-{i + 1:02d}",
                scale_K=scale_K,
                last_free_share=10000.0,
                last_float_share=10000.0,
                last_total_share=10000.0,
                last_share_factor=1.0,
                scales=last_states,
            )

        for col, ref_arr in ref_cols.items():
            self.assertAlmostEqual(last_out[col], float(ref_arr[-1]), places=11, msg=f"Mismatch on equity CYQ column {col}")

        # Verify Index CYQ 19-field parity against tools.data.cyq.index_engine
        idx_close = 3985.5
        our_idx = rt.synthesize_index_cyq_one_day(
            constituents=["002241.SZ"],
            stock_states_by_sym={"002241.SZ": last_states},
            stock_close_hfq_by_sym={"002241.SZ": float(closes[-1] * scale_K)},
            stock_free_mv_by_sym={"002241.SZ": 500000.0},
            index_close_qlib=idx_close,
            index_his_low_qlib=3100.0,
            index_his_high_qlib=4200.0,
        )
        for spec in cfg.scales:
            acc_rel = np.zeros((1, REL_N_BINS), dtype=np.float64)
            acc_be = np.zeros(1, dtype=np.float64)
            acc_rmin = np.full(1, np.inf, dtype=np.float64)
            acc_rmax = np.full(1, -np.inf, dtype=np.float64)
            acc_w = np.zeros(1, dtype=np.float64)
            acc_wa = np.zeros(1, dtype=np.float64)
            acc_v = np.zeros(1, dtype=np.int64)
            acc_m = np.zeros(1, dtype=np.int64)
            accumulate_snapshot_state_to_slots(
                state=ref_states[spec.name],
                close_hfq=float(closes[-1] * scale_K),
                weight=500000.0,
                slot_ids=[0],
                step=rt.DEFAULT_LOG_STEP,
                acc_rel=acc_rel,
                acc_breakeven=acc_be,
                acc_rel_min=acc_rmin,
                acc_rel_max=acc_rmax,
                acc_weight=acc_w,
                acc_wavg_num=acc_wa,
                acc_valid=acc_v,
                acc_missing=acc_m,
            )
            ref_idx = finalize_slot_metrics(
                rel_dist=acc_rel[0],
                breakeven_mass=float(acc_be[0]),
                total_weight=float(acc_w[0]),
                wavg_num=float(acc_wa[0]),
                index_close_qlib=idx_close,
                step=rt.DEFAULT_LOG_STEP,
                scale_spec=spec,
                rel_min=float(acc_rmin[0]),
                rel_max=float(acc_rmax[0]),
            )
            for col, exp_val in ref_idx.items():
                self.assertAlmostEqual(our_idx[col], exp_val, places=10, msg=f"Mismatch on index CYQ column {col}")


class ProviderRealtimeOverlayIntegrationTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        (self.root / "calendars").mkdir()
        (self.root / "calendars/day.txt").write_text("2026-12-17\n2026-12-18\n", encoding="utf-8")
        (self.root / "instruments").mkdir()
        (self.root / "instruments/all.txt").write_text("002241.SZ\t2010-01-01\t2026-12-18\n", encoding="utf-8")

        self.provider = server.QlibDataProvider.__new__(server.QlibDataProvider)
        self.provider.region = "cn"
        self.provider.provider_uri = str(self.root)
        self.provider.symbols_path = str(self.root)
        self.provider.price_adjustment = "qfq"
        self.provider._price_anchor_cache = {}
        self.provider._symbols = [{"symbol": "002241.SZ", "name": "歌尔股份"}]
        self.provider._symbols_meta = {
            "002241.SZ": {"name": "歌尔股份", "listing_date": "2008-05-22", "industry_code": "SW", "industry_name": "消费电子"}
        }
        from rdagent.log.server.screening import ScreeningSnapshotCache

        self.provider._screening_cache = ScreeningSnapshotCache()
        self.provider.ohlcv_fields = {k: f"${k}/$factor" for k in ("open", "high", "low", "close")}
        self.provider.tech_fields = {"volume": "$volume*$factor/1000000", "pct_chg": "$pct_chg", "pe": "$pe_ttm"}
        self.provider.pit_factors = {"pe_ma60": "Mean($pe_ttm, 3)"}
        self.provider.pit_overlay_fields = ["pe_ma60"]
        self.provider.chips = {
            "price_adjustment": "none",
            "price_fields": {
                "weight_avg": "$weight_avg/$factor",
                "cost_15pct": "$cost_15pct/$factor",
                "cost_85pct": "$cost_85pct/$factor",
            },
            "rate_fields": {"winner_rate": "$winner_rate"},
            "default_layers": ["weight_avg", "band_70", "winner_rate"],
        }

        # Historical disk D.features fixture (Qlib returns (instrument, datetime) before swaplevel)
        hist_idx = pd.MultiIndex.from_tuples(
            [
                ("002241.SZ", pd.Timestamp("2026-12-17")),
                ("002241.SZ", pd.Timestamp("2026-12-18")),
            ],
            names=["instrument", "datetime"],
        )
        self.disk_df = pd.DataFrame(
            {
                "$open/$factor": [25.0, 26.0],
                "$high/$factor": [26.0, 27.0],
                "$low/$factor": [24.5, 25.5],
                "$close/$factor": [25.5, 26.0],
                "$volume*$factor/1000000": [30.0, 35.0],
                "$pct_chg": [1.2, 1.96],
                "$pe_ttm": [20.0, 21.0],
                "Mean($pe_ttm, 3)": [19.5, 20.5],
                "$weight_avg/$factor": [24.0, 24.5],
                "$cost_15pct/$factor": [22.0, 22.5],
                "$cost_85pct/$factor": [26.0, 26.5],
                "$winner_rate": [60.0, 65.0],
                "$factor": [10.0, 10.0],
                "$factor*$adjclose/$close": [10.0, 10.0],
            },
            index=hist_idx,
        )
        mock_D = Mock()

        def fake_features(instruments, fields, start_time, end_time, freq="day"):
            s_ts = pd.Timestamp(start_time)
            e_ts = pd.Timestamp(end_time)
            dts = self.disk_df.index.get_level_values("datetime")
            insts = self.disk_df.index.get_level_values("instrument")
            mask = (dts >= s_ts) & (dts <= e_ts) & insts.isin([x.upper() for x in instruments])
            return self.disk_df.loc[mask, list(fields)].copy()

        mock_D.features = Mock(side_effect=fake_features)
        self.provider.D = mock_D

        # Construct in-memory overlay for 2026-12-21 with a 2-for-1 split (factor jumps 10 -> 20, nominal close 14.3 -> +10%)
        rt_idx = pd.MultiIndex.from_tuples([(pd.Timestamp("2026-12-21"), "002241.SZ")], names=["date", "instrument"])
        raw_df = pd.DataFrame(
            [
                {
                    "open": 13.0 * 20.0,
                    "high": 14.5 * 20.0,
                    "low": 12.9 * 20.0,
                    "close": 14.3 * 20.0,
                    "factor": 20.0,
                    "adjclose": 286.0,
                    "volume": (50_000_000.0) / 20.0,
                    "pct_chg": 10.0,
                    "pe_ttm": 23.1,
                    "weight_avg": 13.0 * 20.0,
                    "cost_15pct": 11.5 * 20.0,
                    "cost_85pct": 14.0 * 20.0,
                    "winner_rate": 88.5,
                }
            ],
            index=rt_idx,
        )
        bl = {
            "002241.SZ": rt.SymbolDiskBaseline(
                symbol="002241.SZ",
                is_index=False,
                last_close_qlib=260.0,
                last_factor=10.0,
                last_adjclose=260.0,
                last_free_share=300000.0,
                last_float_share=300000.0,
                last_total_share=340000.0,
                last_total_mv=8840000.0,
                last_circ_mv=7800000.0,
                last_pe_ttm=21.0,
                last_pb=2.5,
                last_ps_ttm=1.1,
                last_dv_ttm=0.8,
                last_dv_ratio=0.8,
                last_his_low_qlib=float("nan"),
                last_his_high_qlib=float("nan"),
                mean_5d_vol_shares=32_000_000.0,
                tails={"pe_ttm": np.array([20.0, 21.0], dtype=np.float64)},
                ckpt=None,
            )
        }
        all_exprs = list(self.disk_df.columns)
        expr_df = pd.DataFrame(
            {e: rt.evaluate_expression_for_today(e, raw_df, bl) for e in all_exprs},
            index=rt_idx,
        )
        self.overlay = rt.RealtimeMemoryOverlay(
            trade_date="2026-12-21",
            updated_at="2026-12-21 10:35:00",
            quote_time="10:34:57",
            revision=1,
            stocks_count=1,
            indices_count=0,
            cyq_stocks_count=1,
            cyq_indices_count=0,
            servers_used=["14.17.75.71:7709"],
            healthy_servers_total=43,
            elapsed_sec=0.25,
            raw_df=raw_df,
            expr_df=expr_df,
            baselines=bl,
        )

    def test_overlay_extends_data_range_splices_ohlcv_and_chips_without_disk_mutation(self):
        self.assertEqual(self.provider.data_range, ("2026-12-17", "2026-12-18"))
        self.provider._realtime_overlay = self.overlay
        self.assertEqual(self.provider.disk_data_range, ("2026-12-17", "2026-12-18"))
        self.assertEqual(self.provider.data_range, ("2026-12-17", "2026-12-21"))

        with patch.object(server, "_get_provider", return_value=self.provider):
            client = server.app.test_client()
            resp = client.post(
                "/api/ohlcv/cn",
                json={
                    "instruments": ["002241.SZ"],
                    "start": "2026-12-17",
                    "end": "2026-12-21",
                    "adjustment": "qfq",
                    "pit_fields": ["pe_ma60"],
                },
            )
            self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
            payload = resp.get_json()
            rows = [dict(zip(payload["columns"], r)) for r in payload["data"]]
            self.assertEqual([r["date"] for r in rows], ["2026-12-17", "2026-12-18", "2026-12-21"])
            # QFQ anchor is now 2026-12-21 (factor=20), so 2026-12-18 nominal 26.0 becomes 13.0, and today is 14.3!
            self.assertAlmostEqual(rows[1]["close"], 13.0, places=6)
            self.assertAlmostEqual(rows[2]["close"], 14.3, places=6)
            self.assertAlmostEqual(rows[2]["weight_avg"], 13.0, places=6)
            self.assertAlmostEqual(rows[2]["winner_rate"], 88.5, places=6)
            self.assertAlmostEqual(rows[2]["pe_ma60"], (20.0 + 21.0 + 23.1) / 3.0, places=6)

            # Screening snapshot on realtime trade_date works purely from spliced memory + history
            snap_resp = client.get("/api/market_snapshot/cn?market=all&date=2026-12-21&screening=1&adjustment=qfq")
            self.assertEqual(snap_resp.status_code, 200, snap_resp.get_data(as_text=True))
            snap_rows = snap_resp.get_json()["data"]
            self.assertEqual(len(snap_rows), 1)
            self.assertAlmostEqual(snap_rows[0]["close"], 14.3, places=6)
            self.assertAlmostEqual(snap_rows[0]["winner_rate"], 88.5, places=6)
            self.assertAlmostEqual(snap_rows[0]["chip_avg_cost_bias"], (14.3 / 13.0 - 1.0) * 100.0, places=6)

        # Disk day.txt must remain strictly untouched
        self.assertEqual(
            (self.root / "calendars/day.txt").read_text(encoding="utf-8").strip().splitlines(),
            ["2026-12-17", "2026-12-18"],
        )

    def test_csi_index_bar_and_cyq_synthesis_from_constituents(self):
        # Verify non-TDX .CSI benchmark indices synthesize both real-time OHLCV and 19-field Index CYQ
        _, st_a = rt.advance_stock_multiscale_one_day(None, 19.0, 21.0, 20.5, 20.0, 0.10, 1.0)
        _, st_b = rt.advance_stock_multiscale_one_day(None, 9.5, 10.5, 10.2, 10.0, 0.10, 1.0)
        raw_rows = {
            "002241.SZ": {"open": 20.0, "high": 21.0, "low": 19.0, "close": 20.5, "pre_close": 20.0, "factor": 1.0, "volume": 1e6, "amount": 2e4},
            "600519.SH": {"open": 10.0, "high": 10.5, "low": 9.5, "close": 10.2, "pre_close": 10.0, "factor": 1.0, "volume": 2e6, "amount": 2e4},
        }
        bl_csi = rt.SymbolDiskBaseline(
            symbol="932000.CSI",
            is_index=True,
            last_close_qlib=2.59221,
            last_factor=0.001,
            last_adjclose=2.59221,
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
            last_his_low_qlib=1.500,
            last_his_high_qlib=2.800,
            mean_5d_vol_shares=3e6,
            tails={},
            ckpt=None,
        )
        synth_bar = rt.synthesize_index_bar_from_constituents(
            constituents=["002241.SZ", "600519.SH"],
            raw_rows=raw_rows,
            stock_free_sh_by_sym={"002241.SZ": 100.0, "600519.SH": 200.0},
            bl_idx=bl_csi,
        )
        self.assertIsNotNone(synth_bar)
        # Pre-mv = 100*20 + 200*10 = 4000; Close-mv = 100*20.5 + 200*10.2 = 4090 -> +2.25%
        self.assertAlmostEqual(synth_bar["close"], 2592.21 * (4090.0 / 4000.0), places=6)
        q_row = rt._build_index_qlib_row(
            open_nom=synth_bar["open"],
            high_nom=synth_bar["high"],
            low_nom=synth_bar["low"],
            close_nom=synth_bar["close"],
            pre_nom=synth_bar["pre_close"],
            vol_shares=synth_bar["vol_shares"],
            amount_yuan=synth_bar["amount_yuan"],
            el_mins=240.0,
            bl_idx=bl_csi,
        )
        self.assertAlmostEqual(q_row["pct_chg"], 2.25, places=6)
        self.assertAlmostEqual(q_row["factor"], 0.001, places=9)
        idx_cyq = rt.synthesize_index_cyq_one_day(
            constituents=["002241.SZ", "600519.SH"],
            stock_states_by_sym={"002241.SZ": st_a, "600519.SH": st_b},
            stock_close_hfq_by_sym={"002241.SZ": 20.5, "600519.SH": 10.2},
            stock_free_mv_by_sym={"002241.SZ": 2050.0, "600519.SH": 2040.0},
            index_close_qlib=q_row["close"],
            index_his_low_qlib=min(bl_csi.last_his_low_qlib, q_row["low"]),
            index_his_high_qlib=max(bl_csi.last_his_high_qlib, q_row["high"]),
        )
        self.assertTrue(np.isfinite(idx_cyq["winner_rate"]))
        self.assertTrue(np.isfinite(idx_cyq["cost_50pct"]))

        # Verify index turnover synthesis (total-float fraction & free-float %, including suspended constituent denominator)
        bl_map = {
            "600000.SH": rt.SymbolDiskBaseline(
                symbol="600000.SH",
                is_index=False,
                last_close_qlib=10.0,
                last_factor=1.0,
                last_adjclose=10.0,
                last_free_share=100.0,  # 100 万股 (suspended today -> 0 vol, still in denominator!)
                last_float_share=200.0,  # 200 万股
                last_total_share=200.0,
                last_total_mv=2000.0,
                last_circ_mv=2000.0,
                last_pe_ttm=8.0,
                last_pb=0.6,
                last_ps_ttm=1.5,
                last_dv_ttm=4.0,
                last_dv_ratio=4.0,
                last_his_low_qlib=float("nan"),
                last_his_high_qlib=float("nan"),
                mean_5d_vol_shares=1e6,
                tails={},
                ckpt=None,
            )
        }
        idx_turn = rt.synthesize_index_turnover_one_day(
            constituents=["002241.SZ", "600519.SH", "600000.SH", "900901.SH"],
            raw_rows=raw_rows,
            stock_float_sh_by_sym={"002241.SZ": 300.0, "600519.SH": 500.0},
            stock_free_sh_by_sym={"002241.SZ": 100.0, "600519.SH": 200.0},
            baselines=bl_map,
        )
        # Traded vol_shares = 1e6 + 2e6 = 3e6; total float = (300+500+200)*1e4 = 1e7; total free = (100+200+100)*1e4 = 4e6
        self.assertAlmostEqual(idx_turn["turnover"], 3e6 / 1e7, places=9)
        self.assertAlmostEqual(idx_turn["turnover_rate_f"], (3e6 / 4e6) * 100.0, places=9)

    def test_modular_package_layout_failfast_date_probe_and_atomic_view_publication(self):
        # 1. Verify 10-submodule realtime/ package layout & deletion of legacy monolith
        pkg_dir = Path(rt.__file__).resolve().parent
        self.assertEqual(pkg_dir.name, "realtime")
        self.assertFalse((pkg_dir.parent / "realtime.py").exists())
        expected_modules = (
            "models",
            "tdx_provider",
            "calendar",
            "baseline",
            "adjustment",
            "equity_cyq",
            "index_cyq",
            "expressions",
            "overlay",
            "service",
        )
        for mod_name in expected_modules:
            self.assertTrue((pkg_dir / f"{mod_name}.py").is_file(), f"Missing realtime/{mod_name}.py")

        # 2. Verify detect_tdx_trade_date fails fast instead of silently degrading to disk_last_date
        from rdagent.log.server.realtime.calendar import detect_tdx_trade_date

        broken_client = Mock()
        broken_client.bars.get.side_effect = OSError("socket reset")
        broken_client.session.heartbeat.side_effect = TimeoutError("heartbeat timeout")
        with self.assertRaises(RuntimeError):
            detect_tdx_trade_date(broken_client, "2026-12-18", {}, {})

        # 3. Verify atomic versioned view publication: an in-flight request pinned to Generation K
        # keeps consistent overlay + QFQ price anchors + screening cache even when Generation K+1
        # is concurrently published with a different adjustment factor & price!
        self.provider.publish_realtime_overlay(self.overlay)  # Generation with factor=20.0, close=14.3
        gen1 = self.provider.current_view()
        self.assertEqual(gen1.data_range, ("2026-12-17", "2026-12-21"))

        # Build a second overlay (revision 2, factor jumps to 40.0 after another 2-for-1 test event, close=7.5)
        rt_idx2 = pd.MultiIndex.from_tuples([(pd.Timestamp("2026-12-21"), "002241.SZ")], names=["date", "instrument"])
        raw_df2 = pd.DataFrame(
            [
                {
                    "open": 7.0 * 40.0,
                    "high": 7.6 * 40.0,
                    "low": 6.9 * 40.0,
                    "close": 7.5 * 40.0,
                    "factor": 40.0,
                    "adjclose": 300.0,
                    "volume": 50_000_000.0 / 40.0,
                    "pct_chg": 15.38,
                    "pe_ttm": 24.0,
                    "weight_avg": 6.5 * 40.0,
                    "cost_15pct": 5.8 * 40.0,
                    "cost_85pct": 7.1 * 40.0,
                    "winner_rate": 92.0,
                }
            ],
            index=rt_idx2,
        )
        expr_df2 = pd.DataFrame(
            {e: rt.evaluate_expression_for_today(e, raw_df2, self.overlay.baselines) for e in self.disk_df.columns},
            index=rt_idx2,
        )
        overlay2 = rt.RealtimeMemoryOverlay(
            trade_date="2026-12-21",
            updated_at="2026-12-21 11:00:00",
            quote_time="11:00:00",
            revision=2,
            stocks_count=1,
            indices_count=0,
            cyq_stocks_count=1,
            cyq_indices_count=0,
            servers_used=["119.147.212.81:7709"],
            healthy_servers_total=43,
            elapsed_sec=0.20,
            raw_df=raw_df2,
            expr_df=expr_df2,
            baselines=self.overlay.baselines,
        )

        with self.provider.pin_current_view() as pinned_v1:
            self.assertEqual(pinned_v1.generation, gen1.generation)
            # Concurrently publish Generation K+1 BEFORE querying or adjusting prices in the pinned request!
            published_v2 = self.provider.publish_realtime_overlay(overlay2)
            self.assertGreater(published_v2.generation, pinned_v1.generation)

            # Inside pinned_v1 context, query + QFQ anchor resolution + screening MUST still observe rev 1 (factor=20 -> 2026-12-18 QFQ close=13.0, today=14.3)!
            df_v1 = self.provider.query(
                ["002241.SZ"], ["$close/$factor", "$factor"], "2026-12-18", "2026-12-21"
            )
            adj_v1, anchors_v1 = self.provider.adjust_prices(df_v1, "qfq", ["$close/$factor"])
            self.assertEqual(anchors_v1["002241.SZ"]["factor"], 20.0)
            self.assertAlmostEqual(float(adj_v1.loc[(pd.Timestamp("2026-12-18"), "002241.SZ"), "$close/$factor"]), 13.0, places=6)
            self.assertAlmostEqual(float(adj_v1.loc[(pd.Timestamp("2026-12-21"), "002241.SZ"), "$close/$factor"]), 14.3, places=6)

        # Outside the pinned context, new requests immediately observe rev 2 atomically (factor=40 -> 2026-12-18 QFQ close=6.5, today=7.5)!
        df_v2 = self.provider.query(
            ["002241.SZ"], ["$close/$factor", "$factor"], "2026-12-18", "2026-12-21"
        )
        adj_v2, anchors_v2 = self.provider.adjust_prices(df_v2, "qfq", ["$close/$factor"])
        self.assertEqual(anchors_v2["002241.SZ"]["factor"], 40.0)
        self.assertAlmostEqual(float(adj_v2.loc[(pd.Timestamp("2026-12-18"), "002241.SZ"), "$close/$factor"]), 6.5, places=6)
        self.assertAlmostEqual(float(adj_v2.loc[(pd.Timestamp("2026-12-21"), "002241.SZ"), "$close/$factor"]), 7.5, places=6)


class RealtimeAuditAndIntegrityTests(unittest.TestCase):
    def _make_valid_ckpt(self, symbol: str = "000725.SZ", last_date: str = "2026-12-18") -> rt.StockCheckpoint:
        _, states = rt.advance_stock_multiscale_one_day(
            ckpt=None,
            low_qlib=4.0,
            high_qlib=5.0,
            close_qlib=4.2,
            vwap_qlib=4.5,
            turnover_frac=0.25,
            scale_K=10.0,
        )
        return rt.StockCheckpoint(
            symbol=symbol,
            last_date=last_date,
            scale_K=10.0,
            last_free_share=2_800_000.0,
            last_float_share=3_500_000.0,
            last_total_share=3_670_000.0,
            last_share_factor=1.0,
            scales=states,
            version=rt.CHECKPOINT_VERSION,
            config_hash=rt.expected_cyq_config_hash("cn"),
            region="cn",
            last_cal_pos=1,
            last_traded_pos=1,
        )

    def _make_stock_baseline(
        self,
        symbol: str = "000725.SZ",
        ckpt: rt.StockCheckpoint | None = None,
        ckpt_path: Path | None = None,
    ) -> rt.SymbolDiskBaseline:
        return rt.SymbolDiskBaseline(
            symbol=symbol,
            is_index=False,
            last_close_qlib=20.0,
            last_factor=1.0,
            last_adjclose=200.0,
            last_free_share=2_800_000.0,
            last_float_share=3_500_000.0,
            last_total_share=3_670_000.0,
            last_total_mv=73_400_000.0,
            last_circ_mv=70_000_000.0,
            last_pe_ttm=15.0,
            last_pb=1.2,
            last_ps_ttm=1.8,
            last_dv_ttm=2.0,
            last_dv_ratio=2.0,
            last_his_low_qlib=float("nan"),
            last_his_high_qlib=float("nan"),
            mean_5d_vol_shares=240_000_000.0,
            tails={},
            ckpt=ckpt,
            last_traded_cal_pos=1,
            last_traded_date="2026-12-18",
            loaded_tail_lens={},
            ckpt_path=ckpt_path,
        )

    def test_tdx_live_share_capital_eliminates_manual_post_xd_estimation(self):
        bl = self._make_stock_baseline("002241.SZ", ckpt=self._make_valid_ckpt("002241.SZ"))
        # Case 1: Cash dividend (prev_nom=20.0, pre_nom=19.0 -> ex_ratio=20/19 > 1.0, share counts stay unchanged!)
        # Without TDX live share capital on an ex-date, system MUST refuse to guess post-XD shares:
        with self.assertRaises(rt.RealtimeDataIntegrityError):
            rt.resolve_equity_adjustment_and_shares(
                close_nom=19.5,
                pre_nom=19.0,
                vol_shares=28_000_000.0,
                bl=bl,
                tdx_shares=None,
                symbol="002241.SZ",
            )

        # With TDX live share capital, exact TDX share counts (NOT last_float_share * 20/19!) are used directly:
        tdx_sh = rt.TDXShareCapitalRecord(
            total_share_wan=356_938.59,
            float_share_wan=316_282.53,
            free_share_wan=245_706.98,
            share_source="finance_snapshot+tdx_stats",
        )
        adj = rt.resolve_equity_adjustment_and_shares(
            close_nom=19.5,
            pre_nom=19.0,
            vol_shares=24_570_698.0,
            bl=bl,
            tdx_shares=tdx_sh,
            symbol="002241.SZ",
        )
        self.assertAlmostEqual(adj.ex_ratio, 20.0 / 19.0, places=9)
        self.assertAlmostEqual(adj.eff_total_share, 356_938.59, places=6)
        self.assertAlmostEqual(adj.eff_float_share, 316_282.53, places=6)
        self.assertAlmostEqual(adj.eff_free_share, 245_706.98, places=6)
        self.assertAlmostEqual(adj.turnover_free_frac, 0.01, places=9)

        row = rt.build_equity_qlib_row(
            open_nom=19.1,
            high_nom=19.8,
            low_nom=18.9,
            close_nom=19.5,
            pre_nom=19.0,
            vol_shares=24_570_698.0,
            amount_yuan=4.8e8,
            el_mins=120.0,
            adj=adj,
            bl=bl,
        )
        self.assertAlmostEqual(row["total_share"], 356_938.59, places=6)
        self.assertAlmostEqual(row["float_share"], 316_282.53, places=6)
        self.assertAlmostEqual(row["free_share"], 245_706.98, places=6)
        self.assertAlmostEqual(row["total_mv"], 356_938.59 * 19.5, places=4)
        self.assertAlmostEqual(row["circ_mv"], 316_282.53 * 19.5, places=4)

    def test_index_never_undergoes_hfq_or_qfq_distortion(self):
        bl_idx = rt.SymbolDiskBaseline(
            symbol="000300.SH",
            is_index=True,
            last_close_qlib=3990.70 * 0.0007596,
            last_factor=0.0007596,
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
            last_his_low_qlib=2.1,
            last_his_high_qlib=4.4,
            mean_5d_vol_shares=1.5e10,
        )
        idx_row = rt.build_index_qlib_row(
            open_nom=3989.07,
            high_nom=4007.47,
            low_nom=3984.25,
            close_nom=3987.46,
            pre_nom=3990.70,
            vol_shares=1.6e10,
            amount_yuan=3.2e11,
            el_mins=240.0,
            bl_idx=bl_idx,
        )
        # adjclose on index MUST be unnormalized raw index points so $factor*$adjclose/$close == 1.0
        self.assertAlmostEqual(idx_row["adjclose"], 3987.46, places=6)
        self.assertAlmostEqual((idx_row["factor"] * idx_row["adjclose"]) / idx_row["close"], 1.0, places=12)

        idx_multi = pd.MultiIndex.from_tuples([(pd.Timestamp("2026-12-21"), "000300.SH")], names=["date", "instrument"])
        raw_df = pd.DataFrame([idx_row], index=idx_multi, dtype=np.float64)
        expr_df = rt.evaluate_expression_frame(
            ["$open/$factor", "$high/$factor", "$low/$factor", "$close/$factor", "$weight_avg/$factor"],
            raw_df.assign(weight_avg=3950.0 * 0.0007596),
            {"000300.SH": bl_idx},
        )
        prov = server.QlibDataProvider.__new__(server.QlibDataProvider)
        prov.region = "cn"
        prov.symbols_path = ""
        prov._cached_benchmark_index_syms = {"000300.SH"}
        prov.chips = {"price_adjustment": "none"}

        for mode in ("none", "qfq", "hfq"):
            adj_df, _ = prov.adjust_prices(
                expr_df, mode, ["$open/$factor", "$high/$factor", "$low/$factor", "$close/$factor"]
            )
            self.assertAlmostEqual(float(adj_df["$close/$factor"].iloc[0]), 3987.46, places=6, msg=f"mode={mode}")
            self.assertAlmostEqual(float(adj_df["$high/$factor"].iloc[0]), 4007.47, places=6, msg=f"mode={mode}")
            chip_df, _ = prov.adjust_chip_prices(expr_df, mode, {"weight_avg": "$weight_avg/$factor"})
            self.assertAlmostEqual(float(chip_df["$weight_avg/$factor"].iloc[0]), 3950.0, places=6, msg=f"chip mode={mode}")

    def test_synthesized_index_bar_preserves_synchronous_1m_intraday_amplitude(self):
        bl_csi = rt.SymbolDiskBaseline(
            symbol="000955.CSI",
            is_index=True,
            last_close_qlib=1.400,
            last_factor=0.001,  # prev_idx_nom = 1400.0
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
            last_his_low_qlib=1.1,
            last_his_high_qlib=1.6,
            mean_5d_vol_shares=5e7,
        )
        # Equal pre-close free-float MV: A (100 * 20 = 2000), B (200 * 10 = 2000), den_pre = 4000
        # Open flat at 1400.0, close flat at 1400.0, BUT intraday surges at 10:00 and dips at 14:00!
        samples = {
            "002241.SZ": rt.ConstituentRealtimeSample(
                symbol="002241.SZ",
                traded=True,
                open_nom=20.0,
                close_nom=20.0,
                pre_close_nom=20.0,
                vol_shares=1e6,
                amount_yuan=2e7,
                eff_free_share=100.0,
            ),
            "600519.SH": rt.ConstituentRealtimeSample(
                symbol="600519.SH",
                traded=True,
                open_nom=10.0,
                close_nom=10.0,
                pre_close_nom=10.0,
                vol_shares=2e6,
                amount_yuan=2e7,
                eff_free_share=200.0,
            ),
        }
        intraday_1m = {
            "002241.SZ": [("09:31", 20.0, 20.2), ("10:00", 20.8, 21.2), ("14:00", 19.4, 19.0), ("15:00", 19.9, 20.0)],
            "600519.SH": [("09:31", 10.0, 10.1), ("10:00", 10.3, 10.4), ("14:00", 9.8, 9.6), ("15:00", 9.95, 10.0)],
        }
        bar = rt.synthesize_index_bar_from_samples(
            constituents=["002241.SZ", "600519.SH"],
            samples_by_sym=samples,
            bl_idx=bl_csi,
            intraday_1m_by_sym=intraday_1m,
            require_intraday_1m=True,
        )
        self.assertIsNotNone(bar)
        self.assertAlmostEqual(bar["open"], 1400.0, places=6)
        self.assertAlmostEqual(bar["close"], 1400.0, places=6)
        # At 10:00 close: (100*21.2 + 200*10.4)/4000 = 4200/4000 = 1.05 -> 1470.0 (> 1400.0!)
        # At 14:00 close: (100*19.0 + 200*9.6)/4000  = 3820/4000 = 0.955 -> 1337.0 (< 1400.0!)
        self.assertAlmostEqual(bar["high"], 1470.0, places=6)
        self.assertAlmostEqual(bar["low"], 1337.0, places=6)

        # When require_intraday_1m=True and minute curves are missing, fail fast instead of losing amplitude!
        with self.assertRaises(rt.RealtimeDataIntegrityError):
            rt.synthesize_index_bar_from_samples(
                constituents=["002241.SZ", "600519.SH"],
                samples_by_sym=samples,
                bl_idx=bl_csi,
                intraday_1m_by_sym={},
                require_intraday_1m=True,
            )

    def test_dynamic_unpreloaded_ma_loads_disk_tail_or_fails_fast_never_returning_today_price(self):
        with tempfile.TemporaryDirectory() as tmp:
            mkt_dir = Path(tmp)
            fdir = mkt_dir / "features" / "002241.sz"
            fdir.mkdir(parents=True)
            # Write Qlib .day.bin: header start_pos=0.0 (<f4) + 4 historical daily closes [10.0, 12.0, 14.0, 16.0]
            bin_arr = np.array([0.0, 10.0, 12.0, 14.0, 16.0], dtype="<f4")
            (fdir / "close.day.bin").write_bytes(bin_arr.tobytes())

            bl_item = self._make_stock_baseline("002241.SZ", ckpt=self._make_valid_ckpt("002241.SZ"))
            # Intentionally do NOT preload "close" in bl_item.tails!
            self.assertNotIn("close", bl_item.tails)
            baselines = {"002241.SZ": bl_item}

            idx_m = pd.MultiIndex.from_tuples([(pd.Timestamp("2026-12-21"), "002241.SZ")], names=["date", "instrument"])
            raw_df = pd.DataFrame([{"close": 38.0, "factor": 1.0, "adjclose": 38.0}], index=idx_m, dtype=np.float64)

            # 1. Calling evaluate_expression_for_today directly without loading disk tail MUST raise error
            #    instead of returning today's price (38.0)!
            with self.assertRaises(rt.RealtimeDataIntegrityError):
                rt.evaluate_expression_for_today("Mean($close, 5)", raw_df, baselines, cal_len=4)

            # 2. Selecting dynamically through RealtimeMemoryOverlay backfills the authoritative disk .day.bin
            #    and computes (10 + 12 + 14 + 16 + 38) / 5 = 18.0 (NOT 38.0!)
            expr_df = rt.evaluate_expression_frame(["$close"], raw_df, baselines, cal_len=4)
            ov = rt.RealtimeMemoryOverlay(
                trade_date="2026-12-21",
                updated_at="2026-12-21 10:30:00",
                quote_time="10:30:00",
                revision=1,
                stocks_count=1,
                indices_count=0,
                cyq_stocks_count=1,
                cyq_indices_count=0,
                servers_used=["14.17.75.71:7709"],
                healthy_servers_total=10,
                elapsed_sec=0.1,
                raw_df=raw_df,
                expr_df=expr_df,
                baselines=baselines,
                mkt_dir=mkt_dir,
                cal_len=4,
            )
            res = ov.select(["002241.SZ"], ["Mean($close, 5)", "Ref($close, 2)"])
            self.assertAlmostEqual(float(res["Mean($close, 5)"].iloc[0]), 18.0, places=6)
            self.assertAlmostEqual(float(res["Ref($close, 2)"].iloc[0]), 14.0, places=6)

            # 3. Requesting a rolling expression on a column missing on disk fails fast with error:
            raw_df_extra = raw_df.assign(unpersisted_col=99.0)
            ov2 = rt.RealtimeMemoryOverlay(
                trade_date="2026-12-21",
                updated_at="2026-12-21 10:30:00",
                quote_time="10:30:00",
                revision=2,
                stocks_count=1,
                indices_count=0,
                cyq_stocks_count=1,
                cyq_indices_count=0,
                servers_used=["14.17.75.71:7709"],
                healthy_servers_total=10,
                elapsed_sec=0.1,
                raw_df=raw_df_extra,
                expr_df=expr_df,
                baselines={"002241.SZ": self._make_stock_baseline("002241.SZ", ckpt=self._make_valid_ckpt("002241.SZ"))},
                mkt_dir=mkt_dir,
                cal_len=4,
            )
            with self.assertRaises(rt.RealtimeDataIntegrityError):
                ov2.select(["002241.SZ"], ["Mean($unpersisted_col, 5)"])

    def test_volume_ratio_uses_quote_clock_when_equal_to_initial_clock_never_local_wall_clock(self):
        from datetime import time as dt_time
        from rdagent.log.server.realtime.service import _process_tdx_snapshots

        # Snapshot quote_time == initial_quote_clock == 10:30:00 (60 elapsed trading mins),
        # while local wall clock is 23:15:00 (which would wrongly yield 240 mins if used!).
        ckpt = self._make_valid_ckpt("000725.SZ")
        bl_eq = self._make_stock_baseline("000725.SZ", ckpt=ckpt)
        bl_idx = rt.SymbolDiskBaseline(
            symbol="000300.SH",
            is_index=True,
            last_close_qlib=4.0,
            last_factor=0.001,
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
            last_his_low_qlib=3.0,
            last_his_high_qlib=4.5,
            mean_5d_vol_shares=240_000_000.0,
        )
        baseline = rt.DiskBaselineSnapshot(
            disk_last_date="2026-12-18",
            cal_len=2,
            day_txt_mtime_ns=1,
            data_root=Path("/tmp"),
            baselines={"000725.SZ": bl_eq, "000300.SH": bl_idx},
            index_pools={},
            expected_config_hash=rt.expected_cyq_config_hash("cn"),
        )
        snap_eq = Mock(
            open_price=20.0,
            high_price=20.5,
            low_price=19.8,
            last_price=20.2,
            pre_close_price=20.0,
            total_hand=600_000,  # 60,000,000 shares in 60 mins -> 1,000,000/min == 5d avg -> volume_ratio == 1.0!
            amount=1.2e9,
            quote_time=dt_time(10, 30, 0),
        )
        snap_idx = Mock(
            open_price=4000.0,
            high_price=4010.0,
            low_price=3990.0,
            last_price=4005.0,
            pre_close_price=4000.0,
            total_hand=1_200_000,  # 120,000,000 shares in 60 mins -> 2,000,000/min == 2x 5d avg -> volume_ratio == 2.0!
            amount=5.0e10,
            quote_time=dt_time(14, 36, 40),  # TDX index raw time quirk must be ignored in favor of session clock 10:30!
        )
        shares = {
            "000725.SZ": rt.TDXShareCapitalRecord(
                total_share_wan=3_670_000.0,
                float_share_wan=3_500_000.0,
                free_share_wan=2_800_000.0,
            )
        }
        raw_rows, _, _, _, _, qt_str, el_mins = _process_tdx_snapshots(
            snaps_by_sym={"000725.SZ": snap_eq, "000300.SH": snap_idx},
            shares_by_sym=shares,
            baseline=baseline,
            index_symbols={"000300.SH"},
            initial_quote_clock="10:30:00",
            require_tdx_shares=True,
        )
        self.assertEqual(qt_str, "10:30:00")
        self.assertAlmostEqual(el_mins, 60.0, places=9)
        self.assertAlmostEqual(raw_rows["000725.SZ"]["volume_ratio"], 1.0, places=9)
        self.assertAlmostEqual(raw_rows["000300.SH"]["volume_ratio"], 2.0, places=9)

        # Missing quote timestamp must fail fast instead of using local machine time
        with self.assertRaises(rt.RealtimeDataIntegrityError):
            rt.elapsed_trading_minutes(None)

    def test_missing_or_corrupt_checkpoint_fails_fast_never_initializes_old_stock_from_today_bar(self):
        from dataclasses import replace
        from rdagent.log.server.realtime.service import _process_tdx_snapshots

        with tempfile.TemporaryDirectory() as tmp:
            ckpt_file = Path(tmp) / "000725.SZ.npz"
            ckpt_file.write_bytes(b"placeholder")
            valid_ckpt = self._make_valid_ckpt("000725.SZ", last_date="2026-12-18")

            # 1. Valid checkpoint passes
            ok, reason = rt.validate_stock_checkpoint(
                valid_ckpt,
                expected_symbol="000725.SZ",
                disk_last_date="2026-12-18",
                last_traded_date="2026-12-18",
                last_traded_cal_pos=1,
                expected_config_hash=rt.expected_cyq_config_hash("cn"),
            )
            self.assertTrue(ok, reason)

            # 2. Missing checkpoint (simulated removal of 000725.SZ.npz), wrong symbol, wrong version,
            #    wrong config_hash, stale date, and missing scale MUST ALL fail fast!
            bad_cases = [
                None,
                replace(valid_ckpt, symbol="000001.SZ"),
                replace(valid_ckpt, version=rt.CHECKPOINT_VERSION - 1),
                replace(valid_ckpt, config_hash="deadbeef00000000"),
                replace(valid_ckpt, last_date="2026-12-17"),
                replace(valid_ckpt, last_traded_pos=0),
                replace(valid_ckpt, scales={"main": valid_ckpt.scales["main"], "slow": valid_ckpt.scales["slow"]}),
            ]
            for bad_ckpt in bad_cases:
                bl = self._make_stock_baseline("000725.SZ", ckpt=bad_ckpt, ckpt_path=ckpt_file)
                baseline = rt.DiskBaselineSnapshot(
                    disk_last_date="2026-12-18",
                    cal_len=2,
                    day_txt_mtime_ns=1,
                    data_root=Path(tmp),
                    baselines={"000725.SZ": bl},
                    index_pools={},
                    expected_config_hash=rt.expected_cyq_config_hash("cn"),
                )
                with self.assertRaises(rt.RealtimeDataIntegrityError):
                    rt.verify_all_equity_checkpoints(baseline)

            # 3. Simulated deletion of 000725.SZ.npz AFTER baseline was cached in memory MUST STILL raise error
            #    during _process_tdx_snapshots / verify_all_equity_checkpoints (never jumping winner_rate to 66.31%!)
            bl_live = self._make_stock_baseline("000725.SZ", ckpt=valid_ckpt, ckpt_path=ckpt_file)
            baseline_live = rt.DiskBaselineSnapshot(
                disk_last_date="2026-12-18",
                cal_len=2,
                day_txt_mtime_ns=1,
                data_root=Path(tmp),
                baselines={"000725.SZ": bl_live},
                index_pools={},
                expected_config_hash=rt.expected_cyq_config_hash("cn"),
            )
            ckpt_file.unlink()  # remove 000725.SZ.npz!
            with self.assertRaises(rt.RealtimeDataIntegrityError):
                rt.verify_all_equity_checkpoints(baseline_live)

            from datetime import time as dt_time

            snap = Mock(
                open_price=4.1,
                high_price=4.3,
                low_price=4.0,
                last_price=4.25,
                pre_close_price=4.1,
                total_hand=500_000,
                amount=2.1e8,
                quote_time=dt_time(11, 0, 0),
            )
            with self.assertRaises(rt.RealtimeDataIntegrityError):
                _process_tdx_snapshots(
                    snaps_by_sym={"000725.SZ": snap},
                    shares_by_sym={
                        "000725.SZ": rt.TDXShareCapitalRecord(3_670_000.0, 3_500_000.0, 2_800_000.0)
                    },
                    baseline=baseline_live,
                    index_symbols=set(),
                    initial_quote_clock="11:00:00",
                    require_tdx_shares=True,
                )

    def test_sunday_heartbeat_rejected_and_two_day_lag_continuity_enforced(self):
        from datetime import date, datetime

        # Scenario 5A-1: Daily bar request fails while heartbeat returns Sunday 2026-12-20 -> MUST raise RuntimeError
        # (never misidentifying Sunday heartbeat date as a trading day!)
        sunday_fail_client = Mock()
        sunday_fail_client.bars.get.side_effect = TimeoutError("bars timeout")
        sunday_fail_client.session.heartbeat.return_value = Mock(server_date=date(2026, 12, 20))
        with self.assertRaises(RuntimeError):
            rt.detect_tdx_trade_date(sunday_fail_client, "2026-12-18", {}, {})

        # Scenario 5A-2: On Sunday 2026-12-20, index daily bars end on Friday 2026-12-18 == disk_last_date
        # while heartbeat is Sunday 2026-12-20 -> MUST return Friday 2026-12-18 (up_to_date), never Sunday!
        sunday_ok_client = Mock()
        sunday_ok_client.bars.get.return_value = Mock(
            bars=[
                Mock(time=datetime(2026, 12, 17, 15, 0)),
                Mock(time=datetime(2026, 12, 18, 15, 0)),
            ]
        )
        sunday_ok_client.session.heartbeat.return_value = Mock(server_date=date(2026, 12, 20))
        td, _ = rt.detect_tdx_trade_date(sunday_ok_client, "2026-12-18", {}, {})
        self.assertEqual(td, "2026-12-18")

        # Scenario 5B: Local disk lags by 2 trading days (disk_last_date = 2026-12-16, TDX has 2026-12-17 and 2026-12-18)
        # -> MUST fail fast with RealtimeDataContinuityError citing missing 2026-12-17 (never advancing CYQ across gap!)
        lag_client = Mock()
        lag_client.bars.get.return_value = Mock(
            bars=[
                Mock(time=datetime(2026, 12, 16, 15, 0)),
                Mock(time=datetime(2026, 12, 17, 15, 0)),
                Mock(time=datetime(2026, 12, 18, 15, 0)),
            ]
        )
        with self.assertRaises(rt.RealtimeDataContinuityError) as ctx:
            rt.detect_tdx_trade_date(lag_client, "2026-12-16", {}, {})
        self.assertIn("2026-12-17", str(ctx.exception))

    def test_outlier_1500_quote_time_rejected_in_1000_session_and_tdx_vol_ratio_base_used(self):
        from datetime import time as dt_time
        from rdagent.log.server.realtime.service import _process_tdx_snapshots

        # Reproduce: 10:00 AM session (30 elapsed trading mins) with 9 equities at 10:00:00
        # and 1 rogue equity carrying a residual 15:00:00 timestamp.
        # CSI 300 5d average daily volume = 240,000,000 shares (1,000,000 shares/min);
        # today's 10:00 volume = 27,360,000 shares -> true volume_ratio = 27.36M / (30 * 1.0M) = 0.912 (NOT 0.114!).
        baselines: dict[str, rt.SymbolDiskBaseline] = {}
        snaps: dict[str, Mock] = {}
        shares: dict[str, rt.TDXShareCapitalRecord] = {}
        for i in range(10):
            sym = f"0000{i + 10:02d}.SZ"
            ckpt = self._make_valid_ckpt(sym)
            baselines[sym] = self._make_stock_baseline(sym, ckpt=ckpt)
            qt = dt_time(15, 0, 0) if i == 9 else dt_time(10, 0, 0)
            snaps[sym] = Mock(
                open_price=10.0,
                high_price=10.3,
                low_price=9.9,
                last_price=10.1,
                pre_close_price=10.0,
                total_hand=90_000,  # 3,000 hands/min over 30 mins -> with vol_ratio_base=1,500 hands/min => 2.0!
                amount=9.0e7,
                quote_time=qt,
            )
            shares[sym] = rt.TDXShareCapitalRecord(
                total_share_wan=100_000.0,
                float_share_wan=90_000.0,
                free_share_wan=80_000.0,
                vol_ratio_base_hand_per_min=1500.0,
            )

        baselines["000300.SH"] = rt.SymbolDiskBaseline(
            symbol="000300.SH",
            is_index=True,
            last_close_qlib=4.0,
            last_factor=0.001,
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
            last_his_low_qlib=3.0,
            last_his_high_qlib=4.5,
            mean_5d_vol_shares=240_000_000.0,
        )
        snaps["000300.SH"] = Mock(
            open_price=4000.0,
            high_price=4010.0,
            low_price=3990.0,
            last_price=4005.0,
            pre_close_price=4000.0,
            total_hand=273_600,  # 27,360,000 shares
            amount=3.5e10,
            quote_time=dt_time(10, 0, 0),
        )
        baseline = rt.DiskBaselineSnapshot(
            disk_last_date="2026-12-18",
            cal_len=2,
            day_txt_mtime_ns=1,
            data_root=Path("/tmp"),
            baselines=baselines,
            index_pools={},
            expected_config_hash=rt.expected_cyq_config_hash("cn"),
        )
        raw_rows, _, _, _, _, qt_str, el_mins = _process_tdx_snapshots(
            snaps_by_sym=snaps,
            shares_by_sym=shares,
            baseline=baseline,
            index_symbols={"000300.SH"},
            initial_quote_clock="10:00:00",
            require_tdx_shares=True,
        )
        self.assertEqual(qt_str, "10:00:00")
        self.assertAlmostEqual(el_mins, 30.0, places=9)
        self.assertAlmostEqual(raw_rows["000300.SH"]["volume_ratio"], 0.912, places=6)
        # Both normal 10:00 stocks and the clamped 15:00 outlier stock use TDX vol_ratio_base over 30 mins -> 2.0
        self.assertAlmostEqual(raw_rows["000010.SZ"]["volume_ratio"], 2.0, places=6)
        self.assertAlmostEqual(raw_rows["000019.SZ"]["volume_ratio"], 2.0, places=6)

    def test_tdx_direct_pe_pb_and_strict_last_slot_prevent_stale_pe_resurrection(self):
        # 1. Verify disk baseline loader NEVER resurrects stale positive PE from 60 days ago when latest slot is NaN!
        with tempfile.TemporaryDirectory() as tmp:
            mkt_dir = Path(tmp)
            (mkt_dir / "calendars").mkdir()
            (mkt_dir / "calendars/day.txt").write_text(
                "2026-12-16\n2026-12-17\n2026-12-18\n2026-12-21\n", encoding="utf-8"
            )
            fdir = mkt_dir / "features" / "000159.sz"
            fdir.mkdir(parents=True)
            (fdir / "close.day.bin").write_bytes(np.array([0.0, 4.0, 4.1, 4.0, 3.95], dtype="<f4").tobytes())
            (fdir / "factor.day.bin").write_bytes(np.array([0.0, 1.0, 1.0, 1.0, 1.0], dtype="<f4").tobytes())
            (fdir / "adjclose.day.bin").write_bytes(np.array([0.0, 4.0, 4.1, 4.0, 3.95], dtype="<f4").tobytes())
            # Old positive PE in Q2 (days 0..1), followed by loss-making NaN on days 2..3!
            (fdir / "pe_ttm.day.bin").write_bytes(
                np.array([0.0, 28.5, 29.2, np.nan, np.nan], dtype="<f4").tobytes()
            )
            snap_bl = rt.load_disk_baseline_snapshot(
                provider_uri=str(mkt_dir),
                symbols_path=str(mkt_dir),
                region="cn",
                all_symbols=["000159.SZ"],
                index_symbols=set(),
                configured_expressions=["Mean($pe_ttm, 120)"],
                read_pool_constituents_fn=lambda _: [],
            )
            self.assertTrue(np.isnan(snap_bl.baselines["000159.SZ"].last_pe_ttm))

        # 2. Verify TDX direct negative pe_ttm_prev (-19.89) produces NaN PE, while common-equity bps_yuan
        #    (FINANCE(34) mei_gu_jing_zi_chan, excluding perpetual bonds & preferred stock) computes exact PB!
        from rdagent.log.server.realtime.tdx_provider import _fetch_daily_shares_on_client

        fake_cli = Mock()
        fake_cli.helpers.daily_share_capital.return_value = Mock(
            rows=[
                Mock(
                    full_code="sh600115",
                    total_shares=22_088_000_000.0,
                    circulating_shares=18_871_000_000.0,
                    free_float_shares=7_200_000_000.0,
                    share_source="tdx",
                )
            ]
        )
        # 600115.SH has 354.12B total parent equity (255.91B perpetual bonds), but common-equity BPS is 0.445 元/股!
        fake_cli.helpers._finance_cache = {
            "g0": [
                Mock(
                    full_code="sh600115",
                    jing_zi_chan_raw_float=35_412_000.0,  # includes 255.91B perpetual bonds -> MUST NOT be used!
                    mei_gu_jing_zi_chan_raw_float=0.445,
                )
            ]
        }
        fake_stat_res = Mock()
        fake_stat_res.row.return_value = (Mock(pe_ttm=-19.89), None)
        fake_cli.helpers._shortline = Mock(_stats_cache={"zhb.zip": fake_stat_res})

        fetched = _fetch_daily_shares_on_client(fake_cli, ["sh600115"], {"sh600115": "600115.SH"})
        tdx_ceair = fetched["600115.SH"]
        self.assertAlmostEqual(tdx_ceair.bps_yuan, 0.445, places=6)

        bl = self._make_stock_baseline("600115.SH", ckpt=self._make_valid_ckpt("600115.SH"))
        bl.last_pe_ttm = 99.0  # even if disk had an old number, TDX direct negative PE overrides it to NaN!
        adj_ceair = rt.resolve_equity_adjustment_and_shares(
            close_nom=3.62, pre_nom=3.60, vol_shares=1e7, bl=bl, tdx_shares=tdx_ceair, symbol="600115.SH"
        )
        row_ceair = rt.build_equity_qlib_row(
            open_nom=3.60,
            high_nom=3.65,
            low_nom=3.58,
            close_nom=3.62,
            pre_nom=3.60,
            vol_shares=1e7,
            amount_yuan=3.62e7,
            el_mins=60.0,
            adj=adj_ceair,
            bl=bl,
            tdx_shares=tdx_ceair,
        )
        self.assertTrue(np.isnan(row_ceair["pe_ttm"]))
        # 3.62 / 0.445 = 8.134831 (NOT 2.2579 from unadjusted jing_zi_chan!)
        self.assertAlmostEqual(row_ceair["pb"], 3.62 / 0.445, places=6)

        # 3. Insolvent ST stock with bps_yuan <= 0 MUST return NaN PB (never resurrecting old positive bl.last_pb)!
        bl.last_pb = 4.5
        tdx_neg_bps = rt.TDXShareCapitalRecord(
            total_share_wan=50_000.0,
            float_share_wan=50_000.0,
            free_share_wan=37_095.96,
            pe_ttm_prev=-5.0,
            bps_yuan=-0.82,
        )
        row_neg = rt.build_equity_qlib_row(
            open_nom=4.0,
            high_nom=4.1,
            low_nom=3.9,
            close_nom=4.0,
            pre_nom=4.0,
            vol_shares=1e6,
            amount_yuan=4e6,
            el_mins=60.0,
            adj=adj_ceair,
            bl=bl,
            tdx_shares=tdx_neg_bps,
        )
        self.assertTrue(np.isnan(row_neg["pb"]))

    def test_omitted_snapshot_rejected_while_zero_volume_snapshot_treated_as_suspended(self):
        from datetime import time as dt_time
        from rdagent.log.server.realtime.service import _process_tdx_snapshots

        bl_active = self._make_stock_baseline("000725.SZ", ckpt=self._make_valid_ckpt("000725.SZ"))
        bl_susp = self._make_stock_baseline("688311.SH", ckpt=self._make_valid_ckpt("688311.SH"))
        baseline = rt.DiskBaselineSnapshot(
            disk_last_date="2026-12-21",
            cal_len=2,
            day_txt_mtime_ns=1,
            data_root=Path("/tmp"),
            baselines={"000725.SZ": bl_active, "688311.SH": bl_susp},
            index_pools={},
            expected_config_hash=rt.expected_cyq_config_hash("cn"),
        )
        snap_active = Mock(
            open_price=4.35,
            high_price=4.42,
            low_price=4.33,
            last_price=4.40,
            pre_close_price=4.37,
            total_hand=800_000,
            amount=3.5e8,
            quote_time=dt_time(10, 15, 0),
        )
        shares = {
            "000725.SZ": rt.TDXShareCapitalRecord(3_672_458.0, 3_517_630.0, 2_925_400.66),
            "688311.SH": rt.TDXShareCapitalRecord(20_000.0, 20_000.0, 12_000.0),
        }

        # 1. Omitted snapshot for 688311.SH MUST raise error instead of silently treating it as suspended!
        with self.assertRaises(rt.RealtimeDataIntegrityError):
            _process_tdx_snapshots(
                snaps_by_sym={"000725.SZ": snap_active},
                shares_by_sym=shares,
                baseline=baseline,
                index_symbols=set(),
                initial_quote_clock="10:15:00",
                require_tdx_shares=True,
                expected_equity_syms=frozenset({"000725.SZ", "688311.SH"}),
            )

        # 2. Explicit TDX suspended snapshot (total_hand=0, last_price=0.0, pre_close_price=23.4) succeeds
        #    and registers 688311.SH as traded=False with TDX live shares in samples_by_sym!
        snap_susp = Mock(
            open_price=0.0,
            high_price=0.0,
            low_price=0.0,
            last_price=0.0,
            pre_close_price=23.4,
            total_hand=0,
            amount=0.0,
            quote_time=dt_time(9, 27, 0),
        )
        raw_rows, samples, stocks_cnt, _, _, _, _ = _process_tdx_snapshots(
            snaps_by_sym={"000725.SZ": snap_active, "688311.SH": snap_susp},
            shares_by_sym=shares,
            baseline=baseline,
            index_symbols=set(),
            initial_quote_clock="10:15:00",
            require_tdx_shares=True,
            expected_equity_syms=frozenset({"000725.SZ", "688311.SH"}),
        )
        self.assertEqual(stocks_cnt, 1)
        self.assertNotIn("688311.SH", raw_rows)
        self.assertFalse(samples["688311.SH"].traded)
        self.assertAlmostEqual(samples["688311.SH"].eff_free_share, 12_000.0, places=6)

    def test_invalid_share_capital_not_cached_and_monday_auction_missing_friday_caught(self):
        from datetime import date, datetime, time as dt_time

        # 1. Incomplete share capital (free_share_wan=NaN) must NOT be cached so same-day retry recovers!
        rot = rt.TDXServerRotator(window_size=2)
        bad_rec = rt.TDXShareCapitalRecord(356_938.0, 316_282.0, float("nan"))
        good_rec = rt.TDXShareCapitalRecord(3_672_458.0, 3_517_630.0, 2_925_400.66)
        rot.put_cached_daily_shares("2026-12-22", {"002241.SZ": bad_rec, "000725.SZ": good_rec})
        cached = rot.get_cached_daily_shares("2026-12-22")
        self.assertNotIn("002241.SZ", cached)
        self.assertIn("000725.SZ", cached)
        # Once upstream recovers later on 2026-12-22, caching valid 002241.SZ succeeds:
        rot.put_cached_daily_shares("2026-12-22", {"002241.SZ": rt.TDXShareCapitalRecord(356_938.0, 316_282.0, 245_706.98)})
        self.assertIn("002241.SZ", rot.get_cached_daily_shares("2026-12-22"))

        # 2. Non-trading day (Sunday 2026-12-20) when local disk missed Friday 2026-12-18 (disk_last=2026-12-17):
        #    MUST raise RealtimeDataContinuityError instead of treating Friday's closed bar as Sunday realtime!
        sun_lag_cli = Mock()
        sun_lag_cli.bars.get.return_value = Mock(
            bars=[
                Mock(time=datetime(2026, 12, 17, 15, 0)),
                Mock(time=datetime(2026, 12, 18, 15, 0)),
            ]
        )
        sun_lag_cli.session.heartbeat.return_value = Mock(server_date=date(2026, 12, 20))
        with self.assertRaises(rt.RealtimeDataContinuityError):
            rt.detect_tdx_trade_date(sun_lag_cli, "2026-12-17", {}, {})

        # 3. Monday 09:26 call auction (2026-12-21) when local disk only has Thursday 2026-12-17
        #    and TDX sh000001 daily bars end on Friday 2026-12-18:
        #    MUST detect Monday 2026-12-21 as today's auction session and raise RealtimeDataContinuityError
        #    citing missing Friday 2026-12-18 (NEVER assigning Monday's auction quotes to Friday!).
        mon_auction_cli = Mock()
        mon_auction_cli.bars.get.return_value = Mock(
            bars=[
                Mock(time=datetime(2026, 12, 17, 15, 0)),
                Mock(time=datetime(2026, 12, 18, 15, 0)),
            ]
        )
        mon_auction_cli.session.heartbeat.return_value = Mock(server_date=date(2026, 12, 21))
        auction_snaps = {
            "000001.SZ": Mock(open_price=11.5, pre_close_price=11.4, total_hand=25_000, quote_time=dt_time(9, 26, 0)),
            "600519.SH": Mock(open_price=1520.0, pre_close_price=1510.0, total_hand=1_200, quote_time=dt_time(9, 26, 0)),
        }
        with self.assertRaises(rt.RealtimeDataContinuityError) as ctx_mon:
            rt.detect_tdx_trade_date(mon_auction_cli, "2026-12-17", auction_snaps, {})
        self.assertIn("2026-12-18", str(ctx_mon.exception))

    def test_official_daily_handoff_multi_region_isolation_and_index_missing_volume_retention(self):
        with tempfile.TemporaryDirectory() as tmp1, tempfile.TemporaryDirectory() as tmp2:
            cn_root = Path(tmp1)
            us_root = Path(tmp2)
            (cn_root / "calendars").mkdir()
            (us_root / "calendars").mkdir()
            (cn_root / "calendars/day.txt").write_text("2026-12-18\n", encoding="utf-8")
            (us_root / "calendars/day.txt").write_text("2026-12-18\n", encoding="utf-8")

            active_uri = {"uri": ""}
            init_calls: list[str] = []

            def fake_qlib_init(provider_uri=None, **kwargs):
                resolved = str(Path(provider_uri).resolve())
                active_uri["uri"] = resolved
                init_calls.append(resolved)

            def fake_features(instruments, fields, start_time, end_time, freq="day"):
                cur_uri = active_uri["uri"]
                cal_days = [
                    ln.strip()
                    for ln in (Path(cur_uri) / "calendars/day.txt").read_text(encoding="utf-8").splitlines()
                    if ln.strip()
                ]
                s_s = pd.Timestamp(start_time).strftime("%Y-%m-%d")
                e_s = pd.Timestamp(end_time).strftime("%Y-%m-%d")
                matched_days = [d for d in cal_days if s_s <= d <= e_s]
                if not matched_days:
                    return pd.DataFrame()
                price_base = 100.0 if cur_uri == str(cn_root.resolve()) else 999.0
                rows = []
                idx_tuples = []
                for inst in instruments:
                    for d in matched_days:
                        idx_tuples.append((inst, pd.Timestamp(d)))
                        rows.append({f: (1.0 if f == "$factor" else price_base) for f in fields})
                return pd.DataFrame(rows, index=pd.MultiIndex.from_tuples(idx_tuples, names=["instrument", "datetime"]))

            mock_qlib = Mock(init=Mock(side_effect=fake_qlib_init))
            mock_D = Mock(features=Mock(side_effect=fake_features))

            from collections import OrderedDict
            import threading

            def make_provider(region: str, root: Path):
                p = server.QlibDataProvider.__new__(server.QlibDataProvider)
                p.region = region
                p.provider_uri = str(root)
                p.symbols_path = ""
                p.price_adjustment = "none"
                p._cached_benchmark_index_syms = {"000955.CSI"} if region == "cn" else set()
                p._disk_batch_cache = OrderedDict()
                p._disk_batch_lock = threading.Lock()
                p.ohlcv_fields = {k: f"${k}/$factor" for k in ("open", "high", "low", "close")}
                p.tech_fields = {"volume": "$volume*$factor"}
                p.pit_factors = {}
                p.pit_overlay_fields = []
                p.chips = {"price_adjustment": "none", "price_fields": {"weight_avg": "$weight_avg/$factor"}, "rate_fields": {"winner_rate": "$winner_rate"}}
                p.D = mock_D
                p._qlib_initialized = True
                _, _, mt = p._read_disk_calendar_state()
                p._qlib_loaded_cal_mtime_ns = mt
                return p

            cn_prov = make_provider("cn", cn_root)
            us_prov = make_provider("us", us_root)

            # Attach CN realtime overlay for 2026-12-21 including 000955.CSI with NaN volume
            rt_idx = pd.MultiIndex.from_tuples(
                [(pd.Timestamp("2026-12-21"), "002241.SZ"), (pd.Timestamp("2026-12-21"), "000955.CSI")],
                names=["date", "instrument"],
            )
            raw_df = pd.DataFrame(
                [
                    {"open": 23.0, "high": 24.0, "low": 22.8, "close": 23.5, "factor": 1.0, "adjclose": 23.5, "volume": 1e6, "weight_avg": 22.0, "winner_rate": 75.0},
                    {"open": 1415.0, "high": 1425.0, "low": 1410.0, "close": 1420.0, "factor": 1.0, "adjclose": 1420.0, "volume": float("nan"), "weight_avg": 1390.0, "winner_rate": 62.0},
                ],
                index=rt_idx,
                dtype=np.float64,
            )
            expr_df = rt.evaluate_expression_frame(
                ["$open/$factor", "$high/$factor", "$low/$factor", "$close/$factor", "$volume*$factor", "$weight_avg/$factor", "$winner_rate"],
                raw_df,
                {},
            )
            ov = rt.RealtimeMemoryOverlay(
                trade_date="2026-12-21",
                updated_at="2026-12-21 10:30:00",
                quote_time="10:30:00",
                revision=1,
                stocks_count=1,
                indices_count=1,
                cyq_stocks_count=1,
                cyq_indices_count=1,
                servers_used=["14.17.75.71:7709"],
                healthy_servers_total=10,
                elapsed_sec=0.1,
                raw_df=raw_df,
                expr_df=expr_df,
                baselines={},
            )
            cn_prov.publish_realtime_overlay(ov)

            with patch.dict("sys.modules", {"qlib": mock_qlib, "qlib.data": Mock(D=mock_D)}):
                # A) Query US first (switches global active_uri to us_root = 999.0), then query CN:
                #    CN MUST re-activate cn_root (100.0) before D.features, never mixing US 999.0 history with CN 23.5 realtime!
                _ = us_prov.query(["AAPL"], ["$close/$factor"], "2026-12-18", "2026-12-18")
                self.assertEqual(active_uri["uri"], str(us_root.resolve()))
                cn_df = cn_prov.query(["002241.SZ"], ["$close/$factor"], "2026-12-18", "2026-12-21")
                self.assertEqual(active_uri["uri"], str(cn_root.resolve()))
                self.assertAlmostEqual(float(cn_df.loc[(pd.Timestamp("2026-12-18"), "002241.SZ"), "$close/$factor"]), 100.0)
                self.assertAlmostEqual(float(cn_df.loc[(pd.Timestamp("2026-12-21"), "002241.SZ"), "$close/$factor"]), 23.5)

                # B) Benchmark index 000955.CSI with volume=NaN MUST NOT vanish in /api/ohlcv/cn!
                with patch.object(server, "_get_provider", return_value=cn_prov):
                    resp_idx = server.app.test_client().post(
                        "/api/ohlcv/cn",
                        json={"instruments": ["000955.CSI"], "start": "2026-12-21", "end": "2026-12-21", "adjustment": "none"},
                    )
                    self.assertEqual(resp_idx.status_code, 200, resp_idx.get_data(as_text=True))
                    idx_payload = resp_idx.get_json()
                    self.assertEqual(len(idx_payload["data"]), 1)
                    idx_rec = dict(zip(idx_payload["columns"], idx_payload["data"][0]))
                    self.assertAlmostEqual(idx_rec["close"], 1420.0)
                    self.assertAlmostEqual(idx_rec["winner_rate"], 62.0)

                # C) Official daily update writes 2026-12-21 to disk day.txt -> overlay is auto-retired AND
                #    qlib.init is auto-triggered on the very next query so 2026-12-21 disk row (100.0) returns immediately!
                import os

                (cn_root / "calendars/day.txt").write_text("2026-12-18\n2026-12-21\n", encoding="utf-8")
                st = (cn_root / "calendars/day.txt").stat()
                os.utime(cn_root / "calendars/day.txt", ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))

                handoff_df = cn_prov.query(["002241.SZ"], ["$close/$factor"], "2026-12-21", "2026-12-21")
                self.assertFalse(handoff_df.empty)
                self.assertAlmostEqual(float(handoff_df.loc[(pd.Timestamp("2026-12-21"), "002241.SZ"), "$close/$factor"]), 100.0)

    def test_csindex_gzip_decompression_client_pool_reuse_and_incremental_1m_cache(self):
        from datetime import datetime
        import gzip
        import json
        from rdagent.log.server.realtime.tdx_provider import _resolve_1m_request_count

        # 1. Verify fetch_csindex_realtime_quote sends Accept-Encoding: gzip and decompresses gzipped JSON
        cs_payload = {
            "code": 200,
            "data": {
                "intraDayHeader": {
                    "indexCode": "932000",
                    "tradeDate": "2026-12-28",
                    "tradeTime": "14:35:00",
                    "openToday": 2463.93,
                    "closePre": 2479.69,
                    "current": 2467.33,
                    "tradingVol": 20630982111.0,
                    "tradingValue": 2267.84,
                },
                "intraDayPerfList": [
                    {"high": 2506.08, "low": 2454.33},
                    {"high": 2480.00, "low": 2460.00},
                ],
            },
        }
        gz_bytes = gzip.compress(json.dumps(cs_payload).encode("utf-8"))
        seen_headers: dict[str, str] = {}

        class _FakeResp:
            headers = {"Content-Encoding": "gzip"}

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return gz_bytes

        def _fake_urlopen(req, timeout=3.0):
            seen_headers.update({k.lower(): v for k, v in req.header_items()})
            return _FakeResp()

        with patch("urllib.request.urlopen", side_effect=_fake_urlopen):
            q = rt.fetch_csindex_realtime_quote("932000", "2026-12-28")
        self.assertIsNotNone(q)
        self.assertEqual(seen_headers.get("accept-encoding"), "gzip")
        self.assertAlmostEqual(q["high"], 2506.08, places=6)
        self.assertAlmostEqual(q["low"], 2454.33, places=6)
        self.assertAlmostEqual(q["close"], 2467.33, places=6)
        self.assertAlmostEqual(q["vol_shares"], 20630982111.0, places=2)

        # 2. Verify warm client pool reuse, decimal pre-seeding, LRU eviction, and cooldown eviction
        created_clients: list[Mock] = []

        def _fake_from_hosts(hosts, **kwargs):
            cli = Mock()
            cli.hosts = tuple(hosts)
            cli._decimal_cache = {}
            cli._decimal_markets = set()
            cli._cache_security_rows = Mock(
                side_effect=lambda rows: cli._decimal_cache.update(
                    {r.full_code: r.decimal for r in rows}
                )
            )
            created_clients.append(cli)
            return cli

        rot = rt.TDXServerRotator(window_size=4, max_pooled_clients=4)
        fake_code_client = Mock()
        fake_code_client.codes.all_markets.return_value = [
            Mock(full_code="sz000001", decimal=2, volume_ratio_base=1200.0),
            Mock(full_code="sh600519", decimal=2, volume_ratio_base=300.0),
        ]
        filtered, vbase = rot.filter_live_codes_with_vol_base(fake_code_client, ["sz000001", "sh600519", "bj999999"])
        self.assertEqual(filtered, ["sz000001", "sh600519"])
        self.assertAlmostEqual(vbase["sz000001"], 1200.0)

        with patch("eltdx.TdxClient.from_hosts", side_effect=_fake_from_hosts):
            c1, reused1 = rot.acquire_host_client("10.0.0.1:7709", connections_per_server=3)
            self.assertFalse(reused1)
            self.assertEqual(c1._decimal_cache["sz000001"], 2)
            self.assertEqual(c1._decimal_markets, {"sh", "sz", "bj"})

            c1_again, reused2 = rot.acquire_host_client("10.0.0.1:7709", connections_per_server=3)
            self.assertTrue(reused2)
            self.assertIs(c1_again, c1)
            self.assertEqual(len(created_clients), 1)

            # Cooling down a host immediately evicts and closes its pooled client
            rot.mark_cooldown(["10.0.0.1:7709"], seconds=60.0)
            c1.close.assert_called_once()
            rot.close_all_clients()

        # 3. Verify incremental same-day 1m bar merge & tail count resolution
        t_1000 = datetime(2026, 12, 28, 10, 0)
        t_1001 = datetime(2026, 12, 28, 10, 1)
        t_1002 = datetime(2026, 12, 28, 10, 2)
        rot.merge_cached_intraday_1m(
            "2026-12-28",
            {"000001.SZ": [(t_1000, 12.0, 12.05), (t_1001, 12.05, 12.06)]},
            session_el_mins=31.0,
        )
        # Incremental update overwrites partial 10:01 bar with finalized close 12.10 and appends 10:02
        merged = rot.merge_cached_intraday_1m(
            "2026-12-28",
            {"000001.SZ": [(t_1001, 12.05, 12.10), (t_1002, 12.10, 12.12)]},
            session_el_mins=32.0,
        )
        self.assertEqual(
            merged["000001.SZ"],
            [(t_1000, 12.0, 12.05), (t_1001, 12.05, 12.10), (t_1002, 12.10, 12.12)],
        )
        cached_map, fetched_el = rot.get_cached_intraday_1m("2026-12-28", ["000001.SZ", "600519.SH"])
        uncached_s, cached_s, full_cnt, tail_cnt = _resolve_1m_request_count(
            cached_map, fetched_el, ["000001.SZ", "600519.SH"], session_el_mins=37.0
        )
        self.assertEqual(uncached_s, ["600519.SH"])
        self.assertEqual(cached_s, ["000001.SZ"])
        self.assertEqual(full_cnt, 45)
        self.assertEqual(tail_cnt, 13)
        # Post-close second refresh short-circuits completely when session_el_mins == 240 was already fetched
        rot.merge_cached_intraday_1m("2026-12-28", {"000001.SZ": [(t_1002, 12.10, 12.12)]}, session_el_mins=240.0)
        cm_eod, fe_eod = rot.get_cached_intraday_1m("2026-12-28", ["000001.SZ"])
        self.assertEqual(_resolve_1m_request_count(cm_eod, fe_eod, ["000001.SZ"], session_el_mins=240.0)[:2], ([], []))
        # Next trading day invalidates previous day's 1m cache
        self.assertEqual(rot.get_cached_intraday_1m("2026-12-29", ["000001.SZ"]), ({}, {}))

    def test_reload_inherits_unchanged_disk_baseline_and_refresh_elapsed_includes_baseline_wait(self):
        import os
        import time as time_mod

        with tempfile.TemporaryDirectory() as tmp:
            mkt_dir = Path(tmp).resolve()
            (mkt_dir / "calendars").mkdir()
            cal_file = mkt_dir / "calendars/day.txt"
            cal_file.write_text("2026-12-18\n", encoding="utf-8")
            (mkt_dir / "instruments").mkdir()
            (mkt_dir / "instruments/all.txt").write_text("002241.SZ\t2010-01-01\t2026-12-18\n", encoding="utf-8")
            fdir = mkt_dir / "features" / "002241.sz"
            fdir.mkdir(parents=True)
            (fdir / "close.day.bin").write_bytes(np.array([0.0, 26.0], dtype="<f4").tobytes())

            bl_obj = self._make_stock_baseline("002241.SZ", ckpt=self._make_valid_ckpt("002241.SZ"))
            bl_obj.tails["close"] = np.array([26.0], dtype=np.float64)
            bl_obj.loaded_tail_lens["close"] = 1
            cached_bl = rt.DiskBaselineSnapshot(
                disk_last_date="2026-12-18",
                cal_len=1,
                day_txt_mtime_ns=cal_file.stat().st_mtime_ns,
                data_root=mkt_dir,
                baselines={"002241.SZ": bl_obj},
                index_pools={},
                mkt_dir=mkt_dir,
                ckpt_dir_mtime_ns=0,
                expected_config_hash=rt.expected_cyq_config_hash("cn"),
            )

            prov = server.QlibDataProvider.__new__(server.QlibDataProvider)
            prov.region = "cn"
            prov.provider_uri = str(mkt_dir)
            prov.symbols_path = str(mkt_dir)
            prov.ohlcv_fields = {"close": "$close/$factor"}
            prov.tech_fields = {}
            prov.pit_factors = {}
            prov.pit_overlay_fields = []
            prov.chips = {}
            prov._symbols = [{"symbol": "002241.SZ"}]
            prov._disk_baseline_cache = None

            # 1. Unchanged day.txt & ckpt_dir mtimes -> reload adopts inherited baseline immediately
            prov._try_adopt_inherited_baseline(cached_bl)
            self.assertIs(prov._disk_baseline_cache, cached_bl)

            # 2. Updated day.txt mtime -> reload rejects stale inherited baseline so fresh disk data loads
            st = cal_file.stat()
            os.utime(cal_file, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
            prov._disk_baseline_cache = None
            prov._try_adopt_inherited_baseline(cached_bl)
            self.assertIsNone(prov._disk_baseline_cache)

            # 3. refresh_realtime elapsed_sec MUST include _ensure_disk_baseline() wait duration
            def _slow_baseline():
                time_mod.sleep(0.12)
                return cached_bl

            rt_idx = pd.MultiIndex.from_tuples([(pd.Timestamp("2026-12-21"), "002241.SZ")], names=["date", "instrument"])
            raw_df = pd.DataFrame([{"close": 27.0, "factor": 1.0, "adjclose": 27.0}], index=rt_idx, dtype=np.float64)
            expr_df = rt.evaluate_expression_frame(["$close/$factor"], raw_df, {"002241.SZ": bl_obj})
            fake_ov = rt.RealtimeMemoryOverlay(
                trade_date="2026-12-21",
                updated_at="2026-12-21 10:30:00",
                quote_time="10:30:00",
                revision=1,
                stocks_count=1,
                indices_count=0,
                cyq_stocks_count=1,
                cyq_indices_count=0,
                servers_used=["14.17.75.71:7709"],
                healthy_servers_total=10,
                elapsed_sec=0.01,
                raw_df=raw_df,
                expr_df=expr_df,
                baselines={"002241.SZ": bl_obj},
            )
            fake_summary = {"status": "success", "region": "cn", "realtime_active": True, "elapsed_sec": 0.01}

            with (
                patch.object(prov, "_ensure_disk_baseline", side_effect=_slow_baseline),
                patch("rdagent.log.server.realtime.build_cn_realtime_overlay", return_value=(fake_ov, cached_bl, dict(fake_summary))),
            ):
                out = prov.refresh_realtime()

            self.assertGreaterEqual(out["baseline_wait_sec"], 0.11)
            self.assertGreaterEqual(out["elapsed_sec"], 0.11)
            self.assertEqual(out["realtime"]["elapsed_sec"], out["elapsed_sec"])
            self.assertEqual(fake_ov.elapsed_sec, out["elapsed_sec"])


if __name__ == "__main__":
    unittest.main()
