"""隔离的 M08 模拟行情回归。标准答案仅存在于测试层。"""
import json
import os
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

from riskapp.market.snapshots import load_snapshot, save_snapshot
from riskapp.analysis.market_risk.assessment import HISTORY_DAYS, RULE_VERSION, assess, assess_batch
from riskapp.simulation.market import catalog, market_snapshot
from riskapp.simulation.positions import build_positions


class SimulatedMarketTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = Path(cls.enterClassContext(tempfile.TemporaryDirectory()))
        cls.enterClassContext(patch.dict(os.environ, {"RISKAPP_DATA_DIR": str(cls.root)}))
        cls.samples = {}
        for spec in catalog():
            for strength in spec["strengths"]:
                doc = market_snapshot(spec["id"], strength)
                doc["simulation"] = {"scenario": spec["id"], "strength": strength}
                doc["positions"] = build_positions(doc, "P02")
                cls.samples[spec["id"], strength] = load_snapshot(save_snapshot(doc))
        cls.normal = cls.samples["S01", "standard"]
        cls.history = [load_snapshot(ref) for ref in cls.normal["history_ids"]]
        cls.results = dict(zip(cls.samples, assess_batch(list(cls.samples.values()), cls.history), strict=True))

    def test_one_frozen_baseline_no_future_no_old_manifest_write(self):
        self.assertFalse((self.root / "scenarios_v4.json").exists())
        self.assertEqual(len(self.history), HISTORY_DAYS)
        dates = [s["as_of"] for s in self.history]
        self.assertEqual(dates, sorted(set(dates)))
        self.assertLess(dates[-1], self.normal["as_of"])
        self.assertTrue(all(s["source"] == "simulated" for s in self.history))
        path = self.root / "scenarios_v4.json"
        raw = json.dumps({"normal": self.normal["data_id"]}).encode()
        path.write_bytes(raw)
        self.addCleanup(path.unlink)
        self.assertEqual(market_snapshot("S01")["history_ids"], self.normal["history_ids"])
        self.assertEqual(path.read_bytes(), raw)

    def test_preview_and_catalog_are_isolated(self):
        first = market_snapshot("S02", "strong")
        first["rows"].clear()
        first["history_ids"].clear()
        specs = catalog()
        specs[1]["strengths"].clear()
        fresh = market_snapshot("S02", "strong")
        self.assertNotIn("positions", fresh)
        self.assertNotIn("data_id", fresh)
        self.assertEqual(len(fresh["rows"]), 56)
        self.assertEqual(len(fresh["history_ids"]), HISTORY_DAYS)
        self.assertEqual(catalog()[1]["strengths"], ["light", "medium", "strong"])
        for key, strength in (("S02", "standard"), ("S03", "strong"), ("bogus", "standard")):
            with self.assertRaises(ValueError):
                market_snapshot(key, strength)

    def test_actual_local_iv_changes(self):
        base = {r["contract_id"]: r["iv"] for r in self.normal["rows"]}
        expected_counts = {"S01": 0, "S02": 3, "S03": 3, "S04": 28, "S05": 1,
                           "S06": 0, "S07": 56, "S08": 28, "S09": 3}
        for (scenario, strength), day in self.samples.items():
            self.assertEqual(day["source"], "simulated")
            self.assertIn("模拟", day["label"])
            self.assertEqual(sum(r["iv_shock"] != 0 for r in day["rows"]), expected_counts[scenario])
            for r in day["rows"]:
                self.assertEqual(r["base_iv"], base[r["contract_id"]])
                self.assertEqual(r["iv_shock"], r["iv"] - r["base_iv"])
                self.assertEqual(r["iv"], r["iv_raw"])
                days = (date.fromisoformat(r["expiry"]) - date.fromisoformat(day["as_of"])).days
                if scenario == "S08":
                    left = days == 30 and r["side"] == "P" and r["strike"] < 3
                    self.assertAlmostEqual(r["iv_shock"], .28 if left else (.16 if days <= 30 else 0))
        missing = self.samples["S09", "standard"]
        self.assertEqual(missing["quality"]["missing_counts"]["gamma"], 1)
        self.assertIn("降级", catalog()[-1]["description"])

    def test_dynamic_grades_and_direction(self):
        self.assertEqual(len(self.samples), 11)
        iv, rr, term, curve, concentration = (
            "iv_deviation", "rr25_change", "term_spread", "curvature", "concentration")
        expected = {"S01": [], "S03": [iv, rr, curve], "S04": [iv, term],
                    "S05": [iv, term, curve], "S06": [concentration],
                    "S07": [iv], "S08": [iv, rr, term, curve], "S09": [iv, rr, curve]}
        for key, triggers in expected.items():
            report = self.results[key, "standard"]
            self.assertEqual(report["triggers"], triggers)
            self.assertEqual(report["alert_level"], 0 if key == "S01" else 3)
            self.assertEqual(report["simulation"]["degraded"], key == "S09")
        self.assertEqual(self.results["S09", "standard"]["quality_flags"], ["missing_concentration"])
        self.assertEqual(self.results["S03", "standard"]["features"][rr]["direction"], "call_wing")
        self.assertEqual(self.results["S04", "standard"]["features"][term]["shape"], "inverted")
        for strength, grade, rank in (("light", 1, .916), ("medium", 2, .964), ("strong", 3, .992)):
            report = self.results["S02", strength]
            self.assertEqual(report["alert_level"], grade)
            self.assertEqual(report["triggers"], [rr] if grade < 3 else [iv, rr, curve])
            self.assertEqual(report["features"][rr]["direction"], "put_wing")
            self.assertEqual(report["features"][rr]["percentile"], rank)
            self.assertEqual(report["features"][rr]["baseline_count"], 500)

    def test_single_equals_batch_including_simulated_impacts_and_cases(self):
        for key, sample in self.samples.items():
            with self.subTest(key=key):
                self.assertEqual(self.results[key]["rule_version"], RULE_VERSION)
                self.assertEqual(self.results[key], assess(sample, self.history))
        repeat = assess_batch(list(reversed(self.samples.values())), self.history)
        self.assertEqual(repeat, list(reversed(self.results.values())))
        self.assertIsNot(repeat[0]["_history_events"][0], repeat[1]["_history_events"][0])

    def test_batch_rejects_mixed_histories_days_sources_and_underlyings(self):
        self.assertEqual(assess_batch([], self.history), [])
        for changes in ({"source": "real"}, {"as_of": "2026-11-12"}, {"underlying": "other"},
                        {"history_ids": self.normal["history_ids"][1:]}):
            with self.assertRaises(ValueError):
                assess_batch([self.normal, {**self.normal, **changes}], self.history)
        for changes in ({"source": "real"}, {"as_of": self.normal["as_of"]},
                        {"underlying": "other"}, {"data_id": self.history[1]["data_id"]}):
            with self.assertRaises(ValueError):
                assess_batch([self.normal], [{**self.history[0], **changes}, *self.history[1:]])

    def test_change_holdings_changes_only_portfolio(self):
        market = self.samples["S02", "strong"]
        other = dict(market, positions=build_positions(market, "P03"))
        left, right = assess_batch([market, other], self.history)
        self.assertNotEqual(left.pop("portfolio")["scenario_pnl"], right.pop("portfolio")["scenario_pnl"])
        self.assertEqual(left, right)
