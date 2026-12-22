"""M11 工作台量化单测。以独立的内存行情替身模拟 real 接口，不生成任何真实数据档案。"""
import unittest
from copy import deepcopy
from datetime import date, timedelta
from unittest.mock import patch

from riskapp.analysis.portfolio_risk import assessment as desk
from riskapp.analysis.market_risk import assessment as quant
from riskapp.simulation.scenarios import simulated_day


def fixture(day, phase=70):
    doc = simulated_day(day, .61 * phase, "normal")
    # 只在测试内存里用已知齿形的模拟报价替代真实快照，沿用真实交易日历分支。
    doc.update(source="real", data_id="TEST-ONLY-" + day.isoformat(), provider="【模拟单测】")
    doc.pop("vega_iv_step")
    doc.pop("vega_unit")
    return doc


def settings(base, pid=None, scene=None, strength=None, qty=None):
    return {"base_data_id": base["data_id"], "portfolio": pid, "scenario": scene,
            "strength": strength or ("standard" if scene in (None, "S06") else "strong"),
            "quantities": qty, "version": desk.VERSION}


class DeskTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # 本地假日历仅用于单测，正式样本另用研究区间的完整真实日历核验。
        today = date(2026, 11, 13)
        cls.snap = fixture(today)
        days = [today - timedelta(days=i) for i in range(560, -1, -1)]
        cls.enterClassContext(patch("riskapp.analysis.market_risk.baseline.available_calendar", return_value=tuple(map(str, days))))
        cls.history = [fixture(d, 70 - 560 + i) for i, d in enumerate(days[:-1])]
        cls.baseline = desk.prepare(cls.snap, cls.history)

    def run_choice(self, *args):
        return desk.evaluate(self.snap, [], settings(self.snap, *args), prepared=self.baseline)

    def test_default_no_position_no_scenario(self):
        r = self.run_choice()
        self.assertIsNone(r["scenario"])
        p = r["portfolio"]
        self.assertEqual((p["positions"], p["status"]), ([], "未导入持仓"))
        for key in ("gamma", "vega", "delta", "scenario_pnl"):
            self.assertIsNone(p[key])
        self.assertEqual(self.run_choice(None, "S02")["portfolio"], p)

    def test_config_validation(self):
        cfg = settings(self.snap, "P02", "S02")
        for change in (dict(quantities=[True] * 6), dict(quantities=[0] * 6), dict(quantities=[2] * 7),
                       dict(quantities=[10001]*6), dict(quantities=[1.1]*6), dict(version="future"),
                       dict(strength="standard"), dict(scenario="S06"), dict(portfolio="P09"),
                       dict(scenario="S09"), dict(quantities=[2]*6, portfolio=None),
                       dict(base_data_id="another"), dict(alert_level=3)):
            with self.subTest(change=change), self.assertRaises(ValueError):
                desk.evaluate(self.snap, [], {**cfg, **change}, prepared=self.baseline)
        with self.assertRaises(ValueError):
            desk.prepare({**self.snap, "source": "simulated"}, [])
        with self.assertRaises(ValueError):
            desk.evaluate({**self.snap, "spot": 9}, [], cfg, prepared=self.baseline)

    def test_market_and_cache_unchanged(self):
        original = deepcopy(self.snap)
        before = deepcopy(self.baseline)
        actual = quant.assess(self.snap, self.history)
        for scene in desk.catalog()["scenarios"]:
            for strength in scene["strengths"]:
                with self.subTest(scene=scene["id"], strength=strength):
                    r = self.run_choice("P02", scene["id"], strength)
                    for k in ("features", "quality_flags", "alert_level", "triggers", "baseline", "_history_events"):
                        self.assertEqual(actual[k], r[k])
                    self.assertEqual(r["scenario"]["source"], "simulated")
                    self.assertEqual(r["source"], "real")
                    self.assertEqual(len(r["scenario"]["features"]), 5)
                    self.assertNotIn("_history_events", r["scenario"])
                    self.assertTrue(r["scenario"]["affected_count"])
                    self.assertIsNone(r["portfolio"]["scenario_pnl"])
                    self.assertNotIn("budget", r["portfolio"])
                    loc = r["scenario"]["features"]["rr25_change"]["location"]
                    prior = deepcopy(loc)
                    for field in ("previous_call_contracts", "previous_put_contracts"):
                        self.assertTrue(loc[field])
                        loc[field].clear()
                    replay = self.run_choice("P02", scene["id"], strength)
                    self.assertEqual(replay["scenario"]["features"]["rr25_change"]["location"], prior)
                    r["features"]["curvature"]["location"]["contracts"].clear()
                    r["_history_events"][0].clear()
        self.assertEqual(self.baseline, before)
        self.assertEqual(self.snap, original)

    def test_three_months_unavailable_not_collapsed(self):
        snap = deepcopy(self.snap)
        snap["rows"] = [r for r in snap["rows"] if r["expiry"] < max(x["expiry"] for x in self.snap["rows"])]
        p = desk.evaluate(snap, [], settings(snap, "P05", "S04"))["portfolio"]
        self.assertEqual((p["mapped_count"], p["active_count"], p["degraded"]), (6, 8, True))
        self.assertIsNone(p["vega"])
        self.assertEqual(p["status"], "持仓证据不全")
        self.assertEqual(p["scenario_direction"], "方向待核实")
        self.assertTrue(all(v["vega_share"] is None for v in p["buckets"]))
        qty = [1] * 6 + [0, 0]
        p = desk.evaluate(snap, [], settings(snap, "P05", "S04", qty=qty))["portfolio"]
        self.assertEqual((p["mapped_count"], p["active_count"], p["degraded"]), (6, 6, False))

    def test_ladders_never_collapse_or_pick_adjusted_contracts(self):
        snap = deepcopy(self.snap)
        for r in snap["rows"]:
            if r["strike"] == 2.76 and r["side"] == "P":
                r["version"] = "A"
                r["multiplier"] = None
        p = desk.evaluate(snap, [], settings(snap, "P02"))["portfolio"]
        ids = [r["contract_id"] for r in p["positions"] if r["matched"]]
        self.assertEqual(len(set(ids)), len(ids))
        self.assertTrue(all(r["version"] == "M" for r in snap["rows"] if r["contract_id"] in ids))
        self.assertTrue(p["degraded"])
        self.assertTrue(all(r["strike"] < snap["spot"] for r in p["positions"] if r["matched"] and r["side"] == "P"))

    def test_direction_hedge_and_local_offset(self):
        left = self.run_choice("P02", "S02")
        right = self.run_choice("P02", "S03")
        self.assertEqual(left["portfolio"]["status"], "净方向不利")
        self.assertEqual(right["portfolio"]["status"], "未直接受冲击")
        self.assertEqual(self.run_choice("P03", "S03")["portfolio"]["status"], "净方向不利")
        hedge = self.run_choice("P02", "S02", "strong", [0, -800, 0, 0, 2000, 0])
        self.assertEqual(hedge["scenario"], left["scenario"])
        p = hedge["portfolio"]
        self.assertEqual(p["status"], "净方向有利")
        self.assertEqual(len(p["local_effects"]), 1)
        self.assertEqual(len(p["local_effects"][0]["contracts"]), 2)
        # 展示值为 float，方向判定在局部原始值的十进制域内完成。
        self.assertAlmostEqual(p["local_effects"][0]["net_vega"], p["vega"], places=8)
        self.assertEqual(p["vega"], sum(l["vega"] for l in p["positions"]))
        self.assertAlmostEqual(sum(b["vega_share"] for b in p["buckets"]), 1)

    def test_rr25_only_never_implies_direction(self):
        p = self.run_choice("P02")["portfolio"]
        market = {"features": {"rr25_change": {"level": 3, "direction": "put_wing", "location": {
            "call_contracts": ["other"], "put_contracts": [p["positions"][1]["contract_id"]]}}}}
        hits = desk._overlaps(market, p["positions"], "真实日")
        self.assertIn("相对变化", hits[0])
        self.assertNotIn("不利", hits[0])
        self.assertIsNone(p["scenario_direction"])

    def test_exposure_explanation_without_shock(self):
        p = self.run_choice("P02", None, "standard", [0, -800, 0, 0, 300, 0])["portfolio"]
        text = "".join(p["reasons"])
        for expected in ("二阶影响不利", "同幅抬升时一阶影响不利", "100.0%", "区域内正负敞口抵销",
                         p["positions"][1]["contract_id"], p["positions"][1]["region"]):
            self.assertIn(expected, text)
        self.assertEqual(p["gross_vega"], abs(p["positions"][1]["vega"]) + abs(p["positions"][4]["vega"]))
        self.assertGreater(p["gross_vega"], abs(p["vega"]))
        self.assertIsNone(p["scenario_pnl"])

    def test_s08_composite_and_s06_orthogonality(self):
        a, b, c = [self.run_choice("P04", sid)["scenario"] for sid in ("S02", "S04", "S08")]
        for row in self.snap["rows"]:
            cid = row["contract_id"]
            self.assertAlmostEqual(c["shocks"].get(cid, 0),
                                   a["shocks"].get(cid, 0) + b["shocks"].get(cid, 0))
        self.assertAlmostEqual(max(c["shocks"].values()), .28)
        result = self.run_choice("P04", "S06")
        self.assertEqual(result["scenario"]["shocks"], {})
        self.assertNotEqual(result["portfolio"]["gamma"], result["portfolio"]["scenario_gamma"])
        self.assertEqual(result["portfolio"]["status"], "仅敏感度压力")
        for g in ("gamma", "vega"):
            p = result["portfolio"]
            self.assertIn(f"{p[g]:+,.2f} → {p['scenario_'+g]:+,.2f}", "".join(p["reasons"]))
        for key in quant.FEATURES:
            self.assertEqual(result["scenario"]["features"][key] == result["features"][key],
                             key != "concentration")
        self.assertEqual(a["features"]["concentration"], result["features"]["concentration"])

    def test_no_zero_fill_where_shock_or_risk_missing(self):
        for field in ("iv", "multiplier", "gamma", "vega", "delta"):
            snap = deepcopy(self.snap)
            missing = next(x for x in snap["rows"] if x["side"] == "P" and x["strike"] == 2.91)
            missing[field] = None
            r = desk.evaluate(snap, [], settings(snap, "P02", "S02"))
            p = r["portfolio"]
            self.assertTrue(p["degraded"])
            self.assertIsNone(p["scenario_pnl"])
            self.assertIsNone(r["alert_level"])
            if field in ("multiplier", "iv", "vega"):
                self.assertEqual(p["scenario_direction"], "方向待核实")
            if field == "iv":
                self.assertIsNone(p["positions"][0]["iv_shock"])
                self.assertIn(missing["contract_id"], r["scenario"]["skipped_contracts"])
            else:
                self.assertIsNone(p[field if field != "multiplier" else "vega"])

    def test_s08_multi_amplitude_cancellation_and_reversal(self):
        snap = deepcopy(self.snap)
        base = date.fromisoformat(snap["as_of"])
        for row in snap["rows"]:
            if date.fromisoformat(row["expiry"]) == base + timedelta(days=30):
                row["expiry"] = str(base + timedelta(days=50))
            row["vega"] = .0001
        for legs, expected in (([-1, 1, 1], "净影响抵销"), ([-2, 1, 2], "净方向不利")):
            cfg = settings(snap, "P01", "S08", "strong", legs + [0, 0, 0])
            p = desk.evaluate(snap, [], cfg)["portfolio"]
            self.assertEqual([x["iv_shock"] for x in p["positions"][:3]], [.28, .16, .12])
            self.assertGreater(p["vega"], 0)
            self.assertEqual(p["scenario_direction"], expected)

    def test_s06_both_sensitivities_missing(self):
        snap = deepcopy(self.snap)
        for r in snap["rows"]:
            if r["strike"] == 3:
                r["gamma"] = r["vega"] = None
        branch = desk.evaluate(snap, [], settings(snap, "P04", "S06"))["scenario"]
        self.assertEqual(branch["affected_count"], 0)
        self.assertEqual(len(branch["skipped_contracts"]), 2)
        self.assertIn("scenario_partial_greeks", branch["quality_flags"])
        self.assertIsNone(branch["alert_level"])

    def test_no_valid_target(self):
        snap = deepcopy(self.snap)
        for r in snap["rows"]:
            if r["side"] == "P":
                r["iv"] = None
        branch = desk.evaluate(snap, [], settings(snap, "P02", "S02"))["scenario"]
        self.assertEqual(branch["affected_count"], 0)
        self.assertIsNone(branch["alert_level"])
        self.assertIn("scenario_unavailable", branch["quality_flags"])
        self.assertTrue(all(x["value"] is None for x in branch["features"].values()))
