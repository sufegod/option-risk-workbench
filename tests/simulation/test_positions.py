"""M08 模拟持仓验证。仅用同一日合约计算，独立于市场历史窗口和模型。"""
import copy
import json
import math
import unittest
from unittest.mock import patch

from riskapp.simulation import market as sim_market
from riskapp.simulation import positions as sim_positions


def example(scenario="S02", portfolio="P02", quantities=None, strength=None):
    strength = strength or ("strong" if scenario == "S02" else "standard")
    # 持仓只依赖当日曲面。无需在单元测试中读写 650 份历史快照。
    with patch.object(sim_market, "_history_ids", return_value=()):
        snapshot = sim_market.market_snapshot(scenario, strength)
    snapshot["simulation"] = {"scenario": scenario, "portfolio": portfolio, "strength": strength,
                              "custom": quantities is not None}
    snapshot["positions"] = sim_positions.build_positions(snapshot, portfolio, quantities)
    return snapshot


class SimulatedPositionsTests(unittest.TestCase):
    def test_full_matrix_local_shocks_and_independent_aggregation(self):
        checked = 0
        self.assertEqual([p["id"] for p in sim_positions.catalog()], [f"P{i:02}" for i in range(1, 9)])
        for scenario in sim_market.catalog():
            for strength in scenario["strengths"]:
                snapshot = example(scenario["id"], strength=strength)
                quotes = {r["contract_id"]: r for r in snapshot["rows"]}
                for portfolio in sim_positions.catalog():
                    holdings = sim_positions.build_positions(snapshot, portfolio["id"])
                    self.assertTrue(4 <= len(holdings) <= 12)
                    self.assertEqual(len({p["contract_id"] for p in holdings}), len(holdings))
                    snapshot["positions"] = holdings
                    snapshot["simulation"]["portfolio"] = portfolio["id"]
                    actual = sim_positions.evaluate_positions(snapshot)
                    self.assertEqual(actual, sim_positions.evaluate_positions(snapshot))
                    json.dumps(actual, allow_nan=False)
                    expected_pnl, expected_vega, expected_gamma = [], [], []
                    for holding, line in zip(holdings, actual["positions"]):
                        cid, qty = holding["contract_id"], holding["quantity"]
                        q = quotes[cid]
                        self.assertTrue(cid.startswith("SIM"))
                        self.assertEqual((line["side"], line["expiry"], line["strike"]),
                                         (q["side"], q["expiry"], q["strike"]))
                        shock = q["iv"] - q["base_iv"]
                        self.assertAlmostEqual(shock, line["iv_shock"])
                        expected_vega.append(qty * 10000 * q["vega"])
                        expected_pnl.append(expected_vega[-1] * shock)
                        if q["gamma"] is not None:
                            expected_gamma.append(qty * 10000 * q["gamma"])
                        self.assertAlmostEqual(line["scenario_pnl"], expected_pnl[-1])
                    self.assertAlmostEqual(actual["scenario_pnl"], sum(expected_pnl))
                    self.assertAlmostEqual(actual["vega"], sum(expected_vega))
                    if len(expected_gamma) == len(holdings):
                        self.assertAlmostEqual(actual["gamma"], sum(expected_gamma))
                    else:
                        self.assertIsNone(actual["gamma"])
                    self.assertAlmostEqual(actual["usage"], round(max(0, -sum(expected_pnl)), 2) / 100000)
                    self.assertAlmostEqual(sum(b["vega_share"] for b in actual["buckets"]), 1)
                    self.assertAlmostEqual(sum(b["scenario_pnl"] for b in actual["buckets"]), sum(expected_pnl))
                    self.assertEqual(actual["source"], "simulated")
                    self.assertEqual(actual["policy_id"], "SIM-PNL-V1")
                    checked += 1
        self.assertEqual(checked, 88)

    def test_affected_leg_and_hedge_reversal(self):
        s = example()
        original = copy.deepcopy(s)
        actual = sim_positions.evaluate_positions(s)
        self.assertEqual(s, original)
        self.assertEqual([p["quantity"] for p in actual["positions"]], [-300, -800, -600, -400, 300, 100])
        self.assertEqual([p["contract_id"] for p in actual["positions"] if p["scenario_pnl"]],
                         ["SIM261213P2760", "SIM261213P2910", "SIM261213P2550"])
        self.assertEqual(actual["main_contributors"][0], "SIM261213P2760")
        # 对 30 天虚值认沽从独立的模拟 Vega 公式复核，避免只测函数自洽。
        vega = lambda offset: .65 * (.26 + .002 * 30 + .045 * math.exp(-offset))
        expected = 10000 * .12 * (-800 * vega(2) - 600 * vega(1) + 300 * vega(3))
        self.assertAlmostEqual(actual["scenario_pnl"], expected)
        self.assertEqual((actual["loss"], actual["status"]), (285583.50, "breach"))
        self.assertEqual(sim_positions.evaluate_positions(example("S03"))["scenario_pnl"], 0)
        self.assertEqual(sim_positions.evaluate_positions(example("S03", "P03"))["loss"], 285583.50)
        protection = [-300, -800, -600, -400, 1500, 100]
        s["positions"] = sim_positions.build_positions(s, "P02", protection)
        reduced = sim_positions.evaluate_positions(s)
        self.assertAlmostEqual(reduced["scenario_pnl"], expected + 1200 * 10000 * .12 * vega(3))
        self.assertEqual((reduced["loss"], reduced["status"]), (0, "normal"))
        self.assertEqual(original, example())

    def test_simulation_budget_boundaries(self):
        self.assertEqual(sim_positions.CAPITAL * sim_positions.BUDGET_RATE, 100000)
        for loss, expected in ((0, "normal"), (79999.99, "normal"), (80000, "notice"),
                               (99999.99, "notice"), (100000, "breach"), (260000, "breach")):
            self.assertEqual(sim_positions._budget(-loss)["status"], expected)
        self.assertEqual(sim_positions._budget(None)["status"], "unavailable")
        # 合约输入不变，改变行情事实而不改场景代码及持仓端冲击标签。
        s = example("S01", "P01", [0, 0, -100, 0, 0, 0])
        q = next(r for r in s["rows"] if r["contract_id"] == s["positions"][2]["contract_id"])
        q.update(base_iv=.2, iv=.3, vega=1.0)
        self.assertEqual(sim_positions.evaluate_positions(s)["status"], "breach")
        q["iv"] = .28
        self.assertEqual(sim_positions.evaluate_positions(s)["status"], "notice")
        q["iv"] = .2
        self.assertEqual(sim_positions.evaluate_positions(s)["status"], "normal")
        self.assertEqual(sim_positions.evaluate_positions(example("S07", "P04"))["status"], "notice")

    def test_vega_unit_and_incomplete_fields(self):
        s = example()
        expected = sim_positions.evaluate_positions(s)
        s.update(vega_unit="per_iv_point", vega_iv_step=.01)
        for q in s["rows"]:
            q["vega"] *= .01
        self.assertAlmostEqual(sim_positions.evaluate_positions(s)["scenario_pnl"], expected["scenario_pnl"])
        for step in (None, 0, 1, -1, True):
            s["vega_iv_step"] = step
            p = sim_positions.evaluate_positions(s)
            self.assertTrue(p["degraded"])
            self.assertIsNone(p["usage"])
            self.assertIsNone(p["scenario_pnl"])
            self.assertIsNotNone(p["gamma"])
            self.assertEqual(p["status"], "unavailable")
        missing = sim_positions.evaluate_positions(example("S09", "P01"))
        self.assertTrue(missing["degraded"])
        self.assertIsNone(missing["gamma"])
        self.assertTrue(all(b["gamma_share"] is None for b in missing["buckets"]))
        self.assertIsNotNone(missing["scenario_pnl"])
        self.assertIn("Gamma", missing["limitation"])
        for key in ("base_iv", "iv", "vega", "multiplier"):
            s = example()
            row = next(q for q in s["rows"] if q["contract_id"] == "SIM261213P2760")
            row[key] = None
            actual = sim_positions.evaluate_positions(s)
            self.assertIsNone(actual["scenario_pnl"])
            self.assertIsNone(actual["loss"])
            self.assertEqual(actual["status"], "unavailable")
            self.assertIsNotNone(actual["positions"][2]["scenario_pnl"])
            self.assertIn(row["contract_id"], actual["limitation"])
            s["positions"][1]["quantity"] = 0
            self.assertIsNotNone(sim_positions.evaluate_positions(s)["scenario_pnl"])

    def test_quantity_and_grid_validation(self):
        s = example()
        for invalid in ([0] * 6, [], [1] * 7, [1] * 5, [1.5] * 6, [True] * 6, ["3"] * 6,
                        [10001] * 6, [-10001] * 6, "123456"):
            with self.assertRaises(ValueError):
                sim_positions.build_positions(s, "P02", invalid)
        self.assertEqual(sim_positions.build_positions(s, "P02", [10000, -10000, 0, 0, 0, 0])[1]["quantity"],
                         -10000)
        with self.assertRaises(ValueError):
            sim_positions.build_positions(s, "P09")
        with self.assertRaises(ValueError):
            sim_positions.build_positions({**s, "source": "real"}, "P02")
        with self.assertRaises(ValueError):
            sim_positions.build_positions({**s, "rows": s["rows"] + [s["rows"][0]]}, "P02")
        with self.assertRaises(ValueError):
            sim_positions.build_positions({**s, "rows": []}, "P02")
        with self.assertRaises(ValueError):
            sim_positions.evaluate_positions({**s, "positions": s["positions"] * 2})
