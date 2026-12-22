"""M08 标准回归反例及缺失边界，完整 88 组矩阵由 test_m08_routes 覆盖。"""
import os
import tempfile
import unittest
from copy import deepcopy
from unittest.mock import patch

from riskapp.market.snapshots import load_snapshot
from riskapp.analysis.market_risk.assessment import assess_batch
from riskapp.simulation.positions import evaluate_positions
from riskapp.simulation.regression import compare, reference, summarize
from riskapp.simulation.snapshot import SimulationInput, make_snapshot


class SignalTests(unittest.TestCase):
    def test_binary_signals_and_missing_exclusions(self):
        def row(expected, actual):
            def pair(level, status):
                return {"level": level, "status": status}
            return {"expected": pair(*expected), "actual": pair(*actual), "passed": expected == actual}

        for name, rows, counts in (
            ("市场", [row((0, "normal"), (1, "normal")), row((3, "normal"), (0, "normal"))], (1, 1)),
            ("预算", [row((0, "normal"), (0, "notice")), row((0, "breach"), (0, "normal"))], (1, 1)),
            ("同向不同档", [row((2, "notice"), (3, "breach"))], (0, 0)),
            ("缺失", [row((1, "breach"), (None, "unavailable")),
                     row((None, "unavailable"), (2, "notice"))], (0, 0)),
            ("另一信号仍有效", [row((None, "normal"), (None, "breach")),
                              row((2, "unavailable"), (0, "unavailable"))], (1, 1)),
        ):
            with self.subTest(name=name):
                report = summarize(rows)
                self.assertEqual(report["failed"], len(rows))
                self.assertEqual((report["false_positives"], report["false_negatives"]), counts)


class RegressionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        root = cls.enterClassContext(tempfile.TemporaryDirectory())
        cls.enterClassContext(patch.dict(os.environ, {"RISKAPP_DATA_DIR": root}))
        cls.ref = reference()
        cls.docs = {s: make_snapshot(SimulationInput(scenario=s, portfolio="P01")) for s in ("S01", "S08", "S09")}
        history = [load_snapshot(i) for i in cls.docs["S01"]["history_ids"]]
        flagged = cls.docs["flagged"] = deepcopy(cls.docs["S01"])
        flagged["simulation"]["degraded"] = True
        missing = cls.docs["missing"] = deepcopy(cls.docs["S01"])
        first = missing["positions"][0]["contract_id"]
        next(r for r in missing["rows"] if r["contract_id"] == first).pop("multiplier")
        cls.results = dict(zip(cls.docs, assess_batch(list(cls.docs.values()), history), strict=True))

    def test_preserve_degradation_without_changing_market_grade(self):
        self.assertFalse(self.results["S01"]["simulation"]["degraded"])
        for key in ("flagged", "missing"):
            report = self.results[key]
            self.assertTrue(report["simulation"]["degraded"])
            self.assertEqual(report["alert_level"], 0)
            self.assertEqual(report["quality_flags"], [])
            self.assertEqual(report["features"], self.results["S01"]["features"])
        self.assertFalse(self.results["flagged"]["portfolio"]["degraded"])
        self.assertFalse(self.docs["missing"]["simulation"]["degraded"])
        self.assertEqual(self.results["missing"]["portfolio"]["status"], "unavailable")
        self.assertIsNone(self.results["missing"]["portfolio"]["scenario_pnl"])

    def test_normal_missing_gamma_in_portfolio(self):
        # 只核对持仓计算，避免将市场截面集中度的缺失混入测试。
        snapshot = deepcopy(self.docs["S01"])
        leg = next(p for p in snapshot["positions"] if p["quantity"])
        next(r for r in snapshot["rows"] if r["contract_id"] == leg["contract_id"])["gamma"] = None
        portfolio = evaluate_positions(snapshot)
        self.assertTrue(portfolio["degraded"])
        self.assertIsNone(portfolio["gamma"])
        self.assertIn("Gamma", portfolio["limitation"])
        self.assertEqual(portfolio["scenario_pnl"], 0)
        self.assertEqual(portfolio["status"], "normal")

    def test_single_field_changes_fail_reference(self):
        for case, path, replacement in (
            ("S08", ("features", "rr25_change", "direction"), "call_wing"),
            ("S08", ("features", "term_spread", "shape"), "normal"),
            ("S08", ("portfolio", "budget"), 1),
            ("S08", ("portfolio", "scenario_pnl"), 1),
            ("S09", ("portfolio", "degraded"), False),
            ("S09", ("portfolio", "gamma"), 0),
            ("S09", ("valid_indicator_count",), 5),
            ("S09", ("missing_indicators",), []),
            ("S09", ("features", "concentration", "level"), 0),
        ):
            with self.subTest(case=case, path=path):
                doc = self.docs[case]
                report = deepcopy(self.results[case])
                self.assertTrue(compare(doc, report, self.ref)["passed"])
                node = report
                for key in path[:-1]:
                    node = node[key]
                node[path[-1]] = replacement
                check = compare(doc, report, self.ref)
                self.assertFalse(check["passed"])
                self.assertTrue(check["errors"])
                if path[-1] == "shape":
                    self.assertIn("未识别近端倒挂", check["errors"])
        changed = deepcopy(self.docs["S08"])
        changed["positions"][0]["quantity"] += 1
        self.assertFalse(compare(changed, self.results["S08"], self.ref)["passed"])
