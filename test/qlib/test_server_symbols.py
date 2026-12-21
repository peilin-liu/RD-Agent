import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from rdagent.log.server import app as server


class SymbolsResponseTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.symbols_dir = Path(directory.name)

    def load_response(self):
        # Exercise CSV loading and the HTTP response without initializing Qlib.
        provider = server.QlibDataProvider.__new__(server.QlibDataProvider)
        provider.region = "cn"
        provider.symbols_path = str(self.symbols_dir)
        with patch(
            "rdagent.core.region_config.get_region_config",
            return_value=SimpleNamespace(industry_csv_path=""),
        ):
            provider._load_symbols()
        with patch.object(server, "_get_provider", return_value=provider):
            response = server.app.test_client().get("/api/symbols/cn")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.mimetype, "application/json")
        return json.loads(response.get_data(as_text=True), parse_constant=self.reject_nonfinite)

    @staticmethod
    def reject_nonfinite(value):
        raise ValueError(f"Invalid JSON constant: {value}")

    def test_missing_csv_values_serialize_as_null(self):
        (self.symbols_dir / "cn_symbols.csv").write_text(
            "symbol,name,listing_date,delist_date,score\n"
            "000001.SZ,平安银行,1991-04-03,,1.5\n"
            "000002.SZ,万科A,,,\n",
            encoding="utf-8",
        )

        symbols = self.load_response()

        self.assertEqual(len(symbols), 2)
        self.assertEqual(symbols[0]["symbol"], "000001.SZ")
        self.assertEqual(symbols[0]["name"], "平安银行")
        self.assertEqual(symbols[0]["listing_date"], "1991-04-03")
        self.assertEqual(symbols[0]["score"], 1.5)
        self.assertIsNone(symbols[0]["delist_date"])
        self.assertIsNone(symbols[1]["listing_date"])
        self.assertIsNone(symbols[1]["delist_date"])
        self.assertIsNone(symbols[1]["score"])

    def test_missing_symbols_csv_returns_empty_list(self):
        self.assertEqual(self.load_response(), [])


class InstrumentSnapshotTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        (self.root / "calendars").mkdir()
        (self.root / "calendars/day.txt").write_text("2026-10-22\n2026-10-23\n2026-10-26\n")
        (self.root / "instruments").mkdir()
        self.provider = server.QlibDataProvider.__new__(server.QlibDataProvider)
        self.provider.provider_uri = str(self.root)
        self.provider._symbols_meta = {"000001.SZ": {"name": "测试股票", "industry_name": "银行"}}

    def write_pool(self, rows, market="csi500"):
        (self.root / "instruments" / f"{market}.txt").write_text("\n".join(rows))

    def test_lagging_index_keeps_latest_members_but_excludes_older_removals(self):
        self.write_pool([
            "000001.SZ\t2020-01-01\t2026-10-23",
            "000002.SZ\t2020-01-01\t2026-10-22",
            "000003.SZ\t2020-01-01\t2026-10-23",
        ])
        rows, date = self.provider.instrument_snapshot("csi500")
        self.assertEqual(date, "2026-10-23")
        self.assertEqual([row["symbol"] for row in rows], ["000001.SZ", "000003.SZ"])
        self.assertEqual(rows[0]["name"], "测试股票")
        self.assertEqual(self.provider._read_instruments("csi500"), rows)

    def test_current_all_pool_still_excludes_delisted_symbols(self):
        self.write_pool(["000001.SZ\t2020-01-01\t2026-10-26", "000002.SZ\t2020-01-01\t2024-01-01"], "all")
        rows, date = self.provider.instrument_snapshot("all")
        self.assertEqual(date, "2026-10-26")
        self.assertEqual([row["symbol"] for row in rows], ["000001.SZ"])

    def test_future_membership_does_not_advance_snapshot_or_add_duplicates(self):
        self.write_pool([
            "000001.SZ\t2020-01-01\t2026-10-23",
            "000001.SZ\t2021-01-01\t2026-10-23",
            "000002.SZ\t2026-11-01\t2026-12-31",
        ])
        rows, date = self.provider.instrument_snapshot("csi500")
        self.assertEqual(date, "2026-10-23")
        self.assertEqual([row["symbol"] for row in rows], ["000001.SZ"])

    def test_open_or_future_end_is_clamped_to_latest_price_date(self):
        for record in ["000001.SZ", "000001.SZ\t2020-01-01\t2099-12-31"]:
            self.write_pool([record])
            rows, date = self.provider.instrument_snapshot("csi500")
            self.assertEqual(date, "2026-10-26")
            self.assertEqual(len(rows), 1)

    def test_empty_missing_or_future_only_pool_is_empty(self):
        self.assertEqual(self.provider.instrument_snapshot("missing"), ([], ""))
        for rows in [[], ["000001.SZ\t2026-11-01\t2026-12-31"]]:
            self.write_pool(rows)
            self.assertEqual(self.provider.instrument_snapshot("csi500"), ([], ""))

    def test_api_exposes_membership_date(self):
        self.write_pool(["000001.SZ\t2020-01-01\t2026-10-23"])
        with patch.object(server, "_get_provider", return_value=self.provider):
            response = server.app.test_client().get("/api/instruments/cn?market=csi500")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["constituents_date"], "2026-10-23")
        self.assertEqual(len(response.get_json()["instruments"]), 1)

    def test_index_catalog_and_constituent_pool_are_distinct(self):
        self.provider.region = "cn"
        self.provider.symbols_path = str(self.root)
        (self.root / "cn_benchmarks.csv").write_text(
            "symbol,name,listing_date\n"
            "000001.SH,上证综指,1990-12-19\n"
            "932000.CSI,中证2000,\n"
            "000001.SH,上证综指,1990-12-19\n"
        )
        self.write_pool(["000001.SZ\t1991-04-03\t2026-10-26"], "csi300")
        with patch.object(server, "_get_provider", return_value=self.provider):
            client = server.app.test_client()
            indices = client.get("/api/instruments/cn?market=indices").get_json()["instruments"]
            stocks = client.get("/api/instruments/cn?market=csi300").get_json()["instruments"]
        self.assertEqual([(r["symbol"], r["name"]) for r in indices], [
            ("000001.SH", "上证综指"), ("932000.CSI", "中证2000"),
        ])
        self.assertEqual([r["listing_date"] for r in indices], ["1990-12-19", ""])
        self.assertEqual([(r["symbol"], r["name"]) for r in stocks], [("000001.SZ", "测试股票")])

    def test_explorer_offers_indices_when_the_cn_catalog_has_members(self):
        symbols_file = self.root / "cn_symbols.csv"
        symbols_file.touch()
        config = SimpleNamespace(symbols_path=str(symbols_file), qlib_data_path=str(self.root))
        client = server.app.test_client()
        with patch("rdagent.core.region_config.get_region_config", return_value=config), patch(
            "rdagent.core.region_config.get_cached_markets", side_effect=lambda region: ["all", "csi300"],
        ):
            url = "/api/markets?region=cn&include_indices=1"
            self.assertNotIn("indices", client.get(url).get_json()["markets"])
            (self.root / "cn_benchmarks.csv").touch()
            self.assertEqual(client.get(url).get_json()["labels"], {})
            self.assertNotIn("indices", client.get(url).get_json()["markets"])
            (self.root / "cn_benchmarks.csv").write_text("symbol,name\n000300.SH,沪深300\n")
            self.assertIn("indices", client.get(url).get_json()["markets"])
            self.assertEqual(client.get(url).get_json()["labels"], {})
            self.assertNotIn("indices", client.get("/api/markets?region=cn").get_json()["markets"])
            self.assertNotIn("indices", client.get("/api/markets?region=us&include_indices=1").get_json()["markets"])

    def test_explorer_pool_names_track_the_index_list_and_new_pool_files(self):
        self.provider.region = "cn"
        self.provider.symbols_path = str(self.root)
        config = SimpleNamespace(symbols_path=str(self.root), qlib_data_path=str(self.root))
        catalog = self.root / "cn_benchmarks.csv"
        initial = ("symbol,name,listing_date,pool\n"
                   "000955.CSI,中证国企,2009-06-30,csi_state_owned\n"
                   "000926.CSI,中证央企,,csi_soe\n"
                   "000824.CSI,国企红利,,csi_state_owned_dividend\n"
                   ",无代码,,unmapped\n")
        catalog.write_text(initial, encoding="utf-8")
        self.write_pool(["600000.SH"], "all")
        self.write_pool(["600000.SH"], "csi_soe")
        self.write_pool(["600000.SH"], "unmapped")
        url = "/api/markets?region=cn&include_indices=1"
        client = server.app.test_client()
        with patch("rdagent.core.region_config.get_region_config", return_value=config), patch(
            "rdagent.core.region_config.get_cached_markets", return_value=["all", "csi_soe"],
        ), patch.object(server, "_get_provider", return_value=self.provider):
            self.assertEqual(client.get(url).get_json()["labels"], {"csi_soe": "中证央企"})
            self.write_pool(["600000.SH"], "csi_state_owned")
            catalog.write_text(initial.replace("中证国企", "国企指数新名称"), encoding="utf-8")
            options = client.get(url).get_json()
            names = client.get("/api/instruments/cn?market=indices").get_json()["instruments"]
            self.assertEqual(options["markets"], ["all", "indices", "csi_soe", "csi_state_owned", "unmapped"])
            self.assertEqual(names[0]["symbol"], "000955.CSI")
            self.assertEqual(names[0]["name"], "国企指数新名称")
            self.assertNotIn("pool", names[0])
            self.assertEqual(options["labels"], {"csi_soe": "中证央企", "csi_state_owned": names[0]["name"]})
            self.assertEqual(client.get("/api/markets?region=cn").get_json(),
                             {"region": "cn", "markets": ["all", "csi_soe"]})


class PredictionPoolTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        (self.root / "calendars").mkdir()
        (self.root / "calendars/day.txt").write_text("2026-12-10\n2026-12-11\n")
        (self.root / "instruments").mkdir()
        (self.root / "instruments/all.txt").write_text("688205.SH\t2020-01-01\t2026-12-11\n")
        self.pred_root = self.root / "symbols_predictions"
        self.pred_root.mkdir()
        self.provider = server.QlibDataProvider.__new__(server.QlibDataProvider)
        self.provider.region = "cn"
        self.provider.provider_uri = str(self.root)
        self.provider.symbols_path = str(self.root)
        self.provider.prediction_pools_dir = str(self.pred_root)
        self.provider.prediction_dirs = {}
        self.provider.price_adjustment = "qfq"
        self.provider.ohlcv_fields = {"close": "$close"}
        self.provider.tech_fields = {"turnover": "$turnover"}
        self.provider.chips = {}
        self.provider._prediction_pool_cache = {}
        self.provider._symbols_meta = {
            "920593.BJ": {"name": "鼎智科技", "listing_date": "2023-04-13", "industry_code": "801078.SI", "industry_name": "机械设备"},
            "688205.SH": {"name": "德科立", "listing_date": "2022-08-09", "industry_code": "801102.SI", "industry_name": "通信"},
            "000001.SZ": {"name": "平安银行", "listing_date": "1991-04-03", "industry_code": "801784.SI", "industry_name": "银行"},
        }

    def test_explorer_markets_discovers_valid_prediction_pools_dynamically(self):
        pool_a = self.pred_root / "all_valueback"
        pool_a.mkdir()
        (pool_a / "predictions_2026-12-10.csv").write_text("date,rank,code,name,score,action\n2026-12-10,1,688205.SH,德科立,0.98,BUY\n")
        (pool_a / "predictions_2026-12-11-dev.csv").write_text("date,rank,code\n2026-12-11,1,000001.SZ\n")
        (pool_a / "predictions_2026-12-11.manifest.yaml").write_text("k: v\n")
        (self.pred_root / "empty_dir").mkdir()
        (self.pred_root / ".hidden_dir").mkdir()
        (self.pred_root / ".hidden_dir/2026-12-11.csv").write_text("code\n000001.SZ\n")

        config = SimpleNamespace(
            symbols_path=str(self.root),
            qlib_data_path=str(self.root),
            prediction_pools_dir=str(self.pred_root),
        )
        client = server.app.test_client()
        with patch("rdagent.core.region_config.get_region_config", return_value=config):
            first = client.get("/api/markets?region=cn&include_indices=1").get_json()
            self.assertIn("pred:all_valueback", first["markets"])
            self.assertNotIn("pred:empty_dir", first["markets"])
            self.assertNotIn("pred:.hidden_dir", first["markets"])
            self.assertEqual(first["labels"]["pred:all_valueback"], "预测 · all_valueback")

            # Newly created subdirectory with date-only CSV is discovered live.
            pool_b = self.pred_root / "custom_rank"
            pool_b.mkdir()
            (pool_b / "2026-12-11.csv").write_text("symbol,score\n000001.SZ,0.5\n")
            second = client.get("/api/markets?region=cn&include_indices=1").get_json()
            self.assertIn("pred:custom_rank", second["markets"])
            self.assertEqual(second["labels"]["pred:custom_rank"], "预测 · custom_rank")

    def test_instruments_preserves_csv_order_and_switches_prediction_dates(self):
        pool = self.pred_root / "all_valueback"
        pool.mkdir()
        (pool / "predictions_2026-12-10.csv").write_text(
            "date,rank,code,name,score,action\n"
            "2026-12-10,1,000001.SZ,平安银行,0.95,BUY\n"
            "2026-12-10,2,688205.SH,德科立,0.90,HOLD\n",
            encoding="utf-8",
        )
        (pool / "predictions_2026-12-11.csv").write_text(
            "date,rank,code,name,industry_code,score,action\n"
            "2026-12-11,1,920593.BJ,鼎智科技,801078.SI,0.9980,BUY\n"
            "2026-12-11,2,688205.SH,德科立,801102.SI,0.9781,BUY\n"
            "2026-12-11,3,920593.BJ,重复行,801078.SI,0.9000,HOLD\n"
            "2026-12-11,4,300999.SZ,金龙鱼,801012.SI,0.8500,SELL\n",
            encoding="utf-8",
        )
        # Non-canonical temp files must be ignored.
        (pool / "predictions_2026-12-12_cp.csv").write_text("code\n000001.SZ\n", encoding="utf-8")

        with patch.object(server, "_get_provider", return_value=self.provider):
            client = server.app.test_client()
            latest = client.get("/api/instruments/cn?market=pred:all_valueback").get_json()
            self.assertEqual(latest["constituents_date"], "2026-12-11")
            self.assertEqual(latest["prediction_pool"], {
                "name": "all_valueback",
                "date": "2026-12-11",
                "available_dates": ["2026-12-11", "2026-12-10"],
            })
            self.assertEqual(
                [item["symbol"] for item in latest["instruments"]],
                ["920593.BJ", "688205.SH", "300999.SZ"],
            )
            self.assertEqual([item["pred_order"] for item in latest["instruments"]], [1, 2, 3])
            self.assertEqual(latest["instruments"][0]["industry_name"], "机械设备")
            self.assertEqual(latest["instruments"][0]["pred_action"], "BUY")
            self.assertAlmostEqual(latest["instruments"][0]["pred_score"], 0.998)
            # Fallback to CSV fields when symbol is absent from _symbols_meta.
            self.assertEqual(latest["instruments"][2]["name"], "金龙鱼")
            self.assertEqual(latest["instruments"][2]["industry_code"], "801012.SI")

            older = client.get("/api/instruments/cn?market=pred:all_valueback&pred_date=2026-12-10").get_json()
            self.assertEqual(older["constituents_date"], "2026-12-10")
            self.assertEqual([item["symbol"] for item in older["instruments"]], ["000001.SZ", "688205.SH"])

            # Invalid pred_date rejected; traversal returns empty.
            self.assertEqual(
                client.get("/api/instruments/cn?market=pred:all_valueback&pred_date=bad-date").status_code,
                400,
            )
            traversal = client.get("/api/instruments/cn?market=pred:../instruments").get_json()
            self.assertEqual(traversal["instruments"], [])

    def test_market_snapshot_uses_prediction_pool_order_and_caches_per_pred_date(self):
        import pandas as pd
        from unittest.mock import Mock
        from rdagent.log.server.screening import ScreeningSnapshotCache

        pool = self.pred_root / "csi300_valueback"
        pool.mkdir()
        (pool / "predictions_2026-12-10.csv").write_text(
            "date,rank,code,name,score,action\n"
            "2026-12-10,1,000001.SZ,平安银行,0.95,BUY\n"
            "2026-12-10,2,688205.SH,德科立,0.88,HOLD\n",
            encoding="utf-8",
        )
        (pool / "predictions_2026-12-11.csv").write_text(
            "date,rank,code,name,score,action\n"
            "2026-12-11,1,688205.SH,德科立,0.99,BUY\n"
            "2026-12-11,2,000001.SZ,平安银行,0.80,SELL\n",
            encoding="utf-8",
        )
        self.provider._screening_cache = ScreeningSnapshotCache()

        def fake_query(symbols, exprs, start, end):
            # Return rows in reverse order of symbols to prove market_snapshot restores CSV order.
            idx = pd.MultiIndex.from_tuples(
                [(pd.Timestamp(end), sym) for sym in sorted(symbols)],
                names=["date", "instrument"],
            )
            return pd.DataFrame({"$close": [10.0] * len(symbols), "$turnover": [2.0] * len(symbols)}, index=idx)

        self.provider.query = Mock(side_effect=fake_query)
        self.provider.screening_metrics = Mock(return_value={})
        self.provider.chip_snapshot_metrics = Mock(return_value={})

        with patch.object(server, "_get_provider", return_value=self.provider):
            client = server.app.test_client()
            res_latest = client.get(
                "/api/market_snapshot/cn?market=pred:csi300_valueback&date=2026-12-11&screening=1&adjustment=qfq"
            ).get_json()
            self.assertEqual([r["symbol"] for r in res_latest["data"]], ["688205.SH", "000001.SZ"])
            self.assertEqual(res_latest["data"][0]["pred_action"], "BUY")
            self.assertEqual(res_latest["predictions"]["date"], "2026-12-11")
            self.assertEqual(res_latest["predictions"]["available_dates"], ["2026-12-11", "2026-12-10"])
            self.assertIn("pred_rank", res_latest["indicator_fields"])
            self.assertIn("pred_score", res_latest["indicator_fields"])

            # Switching pred_date must not reuse the cached 2026-12-11 snapshot.
            res_older = client.get(
                "/api/market_snapshot/cn?market=pred:csi300_valueback&date=2026-12-11&screening=1&adjustment=qfq&pred_date=2026-12-10"
            ).get_json()
            self.assertEqual([r["symbol"] for r in res_older["data"]], ["000001.SZ", "688205.SH"])
            self.assertEqual(res_older["predictions"]["date"], "2026-12-10")
            self.assertEqual(self.provider.screening_metrics.call_count, 2)


if __name__ == "__main__":
    unittest.main()
