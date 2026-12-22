"""M43 同一份归档内的预警关联、排序和模拟副本张数传递。"""
import json
import os
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

from riskapp.runtime.workbench import inputs as desk
from riskapp.simulation import workspace as desk_sim
from riskapp.market import snapshots as market
from riskapp.analysis.market_risk import assessment as quant
from riskapp.simulation import market as sim_market
from riskapp.qa.planning.dependencies import association_evidence, prioritize_scenario, rank_positions, ranking_plan
from riskapp.qa.calculations.scenario import scenario_compare, scenario_result_issue

_ROOT = Path(__file__).resolve().parents[2]
_ASK = "先找出全仓绝对 Gamma 贡献最大的两笔，再把这两笔持仓减半，试算调整后的净 Gamma。"
_REGIONAL = "只看预警区域内绝对 Gamma 贡献前两笔，试算减半后的全仓净 Gamma。"
_REPORTS = _ROOT / "var/reports"
_P05 = _REPORTS / "05042739b87d2e992ece73d8b3dc2551b6e09203931196b0ddc8af3d3307fd51/report.json"
_P01 = _REPORTS / "24404906429b3556a926f7ffa7487e3adb2a36891d5c5a82d85e24758a6db274/report.json"


def _sample():
    positions = [{"contract_id": k, "quantity": n, "gamma": g, "vega": g * 2, "delta": -g,
                  "bucket": b, "multiplier": 10000} for k, n, g, b in [
                      ("A", 40, 2, "近月"), ("B", -100, -7, "近月"), ("C", 60, 9, "远月"), ("D", 0, 0, "远月")]]
    impact = {"complete": True, "status": "linked", "by_feature": [
        {"key": "curvature", "level": 2, "kind": "direct", "count": 0, "contracts": []},
        {"key": "concentration", "level": 2, "kind": "regional", "count": 2, "contracts": ["A", "B"]}]}
    return {"source": "real",
            "features": {"curvature": {"level": 2, "location": {"contracts": ["A", "X", "B"]}},
                         "concentration": {"level": 2, "value": 0.6, "location": {
                             "peaks": {"gamma": {"region": "近月", "share": 0.6}}}}},
            "portfolio": {"id": "P05", "positions": positions, "source": "simulated", "market_source": "real",
                          "impact": impact}}


class DependenciesTests(unittest.TestCase):
    def test_association_uses_active_alerts_and_center_only(self):
        report = _sample()
        answer = association_evidence(report)
        self.assertEqual(answer["counts"], {"curvature": 0, "concentration": 2})
        self.assertEqual(answer["leaders"], ["concentration"])
        self.assertEqual(answer["metrics"], answer["leaders"])
        self.assertIn("区域重合", answer["summary"])
        self.assertNotIn("alert_level", answer["metrics"])
        report["features"]["curvature"]["location"]["contracts"][1] = "C"
        report["portfolio"]["impact"]["by_feature"][0].update(count=1, contracts=["C"])
        answer = association_evidence(report)
        self.assertEqual(answer["leaders"], ["concentration"])
        self.assertEqual(answer["metrics"], ["concentration", "curvature"])
        report["portfolio"]["positions"][0]["bucket"] = "远月"
        report["portfolio"]["impact"]["by_feature"][1].update(count=1, contracts=["B"])
        self.assertEqual(set(association_evidence(report)["leaders"]), {"concentration", "curvature"})

    def test_incomplete_or_inconsistent_linkage_cannot_be_used(self):
        for sub in ("unknown", "incomplete", "inactive", "incorrect", "no_area"):
            report = _sample()
            impact = report["portfolio"]["impact"]
            if sub == "unknown":
                impact["status"] = "unknown"
            elif sub == "incomplete":
                impact["complete"] = False
            elif sub == "inactive":
                report["features"]["concentration"]["level"] = 0
            elif sub == "incorrect":
                impact["by_feature"][1].update(count=2, contracts=["A", "Z"])
            else:
                report["features"]["concentration"]["location"]["peaks"] = {}
            with self.subTest(sub=sub):
                self.assertEqual(association_evidence(report)["metrics"], [])
                self.assertIn("clarify", rank_positions(report, ranking_plan(_REGIONAL)))

    def test_scope_and_signed_quantities_are_kept(self):
        report = _sample()
        old = deepcopy(report)
        for q, selected, quantities in [
            (_ASK, ["C", "B"], [40, -50, 30, 0]),
            (_ASK + "另外，过去20个交易日局部曲率有几天预警？", ["C", "B"], [40, -50, 30, 0]),
            (_REGIONAL, ["B", "A"], [20, -50, 60, 0]),
            ("全仓绝对 Vega 贡献前2笔，分别减少25%", ["C", "B"], [40, -75, 45, 0]),
            ("全仓绝对 Delta 贡献前二笔减至25%", ["C", "B"], [40, -25, 15, 0]),
            ("P05全仓绝对Gamma贡献最大的一笔减半，其余持仓不变", ["C"], [40, -100, 30, 0]),
        ]:
            with self.subTest(question=q):
                result = rank_positions(report, ranking_plan(q, report))
                self.assertEqual(result["selected"], selected)
                self.assertEqual(result["scenario"]["quantities"], [quantities])
                self.assertEqual(report, old)

    def test_no_implicit_scenario_and_no_scope_expansion(self):
        report = _sample()
        q = "全仓绝对 Gamma 贡献前两笔"
        for suffix in ("，不要减半", "，不需要试算", "，禁止做情景试算"):
            self.assertIsNone(ranking_plan(q + suffix, report)["retained"])
        for text in (q, q + "，不要减半", q + "，无需试算或减半", q + "，把全仓减半", q + "，将另一笔减半",
                     q + "，只把其中一笔减半", q + "，把这三笔持仓减半", q + "，将净 Gamma 减半",
                     "P01" + q + "减半", q + "减半再加仓", q + "减至101%", q + "减少0%", q + "减半并下单",
                     q + "减半是什么意思？", q + "减半再把 P01 的仓位减半",
                     "全仓中 Gamma 为正的绝对 Gamma 贡献前两笔减半", "2026-12-21 全仓绝对 Gamma 贡献前两笔减半",
                     "预警区域外绝对 Gamma 贡献前两笔减半", "全仓中认沽绝对 Gamma 贡献前两笔减半",
                     "全仓去掉近月后，按绝对 Gamma 贡献前两笔减半", "全仓绝对 Gamma 贡献前两笔，各减半或减至25%"):
            with self.subTest(text=text):
                plan = ranking_plan(text, report)
                self.assertIsNotNone(plan)
                if not plan.get("clarify"):
                    result = rank_positions(report, plan)
                    self.assertIsNone(result["scenario"])
        self.assertIsNone(ranking_plan("持仓与 Gamma 集中度预警关联吗？此前20个交易日它有几天预警？"))
        self.assertIsNone(ranking_plan("试算全部持仓减半后的净 Gamma"))

    def test_cutoff_tie_noninteger_or_missing_are_not_rounded(self):
        report = _sample()
        legs = report["portfolio"]["positions"]
        plan = ranking_plan(_ASK)
        legs[0]["gamma"] = 7
        self.assertIn("并列", rank_positions(report, plan)["clarify"])
        legs[0]["gamma"] = 2
        legs[2]["gamma"] = 7
        self.assertIsNotNone(rank_positions(report, plan)["scenario"])  # 入选集合内部并列不改变试算对象
        legs[1]["quantity"] = -99
        blocked = rank_positions(report, plan)
        self.assertIn("整数张", blocked["clarify"])
        self.assertIsNone(blocked["scenario"])
        self.assertEqual(set(blocked["selected"]), {"B", "C"})
        legs[1]["quantity"] = -100
        for key, value in (("multiplier", None), ("gamma", None), ("gamma", float("nan")), ("contract_id", "C"),
                           ("matched", False), ("quantity", -0.5)):
            with self.subTest(key=key, value=value), patch.dict(legs[1], {key: value}):
                self.assertIn("clarify", rank_positions(report, plan))
        for key, value in (("scope", "unbounded"), ("count", True), ("field", "price"), ("retained", "100")):
            with self.subTest(key=key), patch.dict(plan, {key: value}):
                self.assertIn("clarify", rank_positions(report, plan))

    def test_simulation_keeps_original_market_and_focus(self):
        history = {f"h{i}": doc for i, doc in enumerate(sim_market.generated_history())}
        snapshot = desk_sim._make(desk.Selection(market="simulated", scenario="S02", strength="medium", portfolio="P02"))
        snapshot.update(data_id="frozen", history_ids=list(history))
        days, events = quant._prepare_baseline(snapshot, list(history.values()))
        report = quant._assess_current(snapshot, days, events, "comprehensive", False)
        old = deepcopy(report)
        params = rank_positions(report, ranking_plan(_ASK, report))["scenario"]
        with patch.object(market, "load_snapshot", side_effect={**history, "frozen": snapshot}.__getitem__):
            result = scenario_compare(report, params)
        self.assertEqual(scenario_result_issue(report, params, result), "")
        display = prioritize_scenario(result, "gamma")
        self.assertIn("全仓净 Gamma", display["summary"])
        self.assertEqual(display["charts"][0]["values"], [r[6] for r in result["tables"][2]["rows"]])
        self.assertEqual(report, old)

    @unittest.skipUnless(_P05.exists() and _P01.exists(), "本机没有两份正式演示归档")
    def test_archived_examples_through_actual_scenario(self):
        self.enterContext(patch.dict(os.environ, {"RISKAPP_DATA_DIR": str(_ROOT / "var")}))
        for path, expected_ids, values in [
            (_P05, ["10012992", "10013001"], [-27884000, -16523500]),
            (_P01, ["10013013", "10013030"], [-140600, -92000]),
        ]:
            with self.subTest(archive=path.parent.name[:8]):
                report = json.loads(path.read_bytes())
                old = deepcopy(report)
                rank = rank_positions(report, ranking_plan(_ASK, report))
                self.assertEqual(rank["selected"], expected_ids)
                params = rank["scenario"]
                result = scenario_compare(report, params)
                self.assertEqual(scenario_result_issue(report, params, result), "")
                display = prioritize_scenario(result, "gamma")
                self.assertNotIn("Vega", display["summary"])
                self.assertEqual(display["charts"][0]["values"], values)
                self.assertEqual(scenario_result_issue(report, params, result), "")
                association = association_evidence(report)
                if path == _P05:
                    self.assertEqual(association["counts"], {"curvature": 0, "concentration": 4})
                    self.assertEqual(association["leaders"], ["concentration"])
                else:
                    self.assertFalse(association["metrics"])
                    self.assertIn("没有非零持仓", rank_positions(report, ranking_plan(_REGIONAL))["clarify"])
                self.assertEqual(report, old)
