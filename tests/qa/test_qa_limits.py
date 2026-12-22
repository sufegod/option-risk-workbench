"""模拟净损失限额核对。使用隔离的 P02 快照，不连接线上模型或用户工作台。"""
from copy import deepcopy
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

from riskapp.runtime.workbench import inputs as desk
from riskapp.simulation import workspace as desk_sim
from riskapp.market import snapshots as market
from riskapp.analysis.market_risk import assessment as quant
from riskapp.simulation import market as sim_market
from riskapp.integrations.mcp.qa_tools import SCENARIO, QAError, check_request
from riskapp.qa.analysis import candidates
from riskapp.qa.calculations.scenario import (
    scenario_compare,
    scenario_result_issue,
    validate_scenario_params,
)

_S3 = "S02 轻度、中度和重度下，分别比较原持仓和全仓减半后的模拟损益，哪些超过 10 万元的损失限额？"
_S4 = "只看 S02 重度，全仓减半后还超限多少元？"
_BASE = {"scenarios": [{"scenario": "S02", "strength": "medium"}]}


class LimitTests(TestCase):
    @classmethod
    def setUpClass(cls):
        history = {f"h{i}": day for i, day in enumerate(sim_market.generated_history())}
        snap = desk_sim._make(desk.Selection(market="simulated", scenario="S02", strength="medium", portfolio="P02"))
        snap.update(data_id="frozen", history_ids=list(history))
        days, events = quant._prepare_baseline(snap, list(history.values()))
        cls.report = quant._assess_current(snap, days, events, "comprehensive", False)
        cls.snapshots = {**history, "frozen": snap}

    def setUp(self):
        self.enterContext(patch.object(market, "load_snapshot", side_effect=self.snapshots.__getitem__))
        self.enterContext(patch.object(market, "save_snapshot", side_effect=AssertionError))

    def through_gateway(self, params):
        request = {"tool": SCENARIO, "trace_id": "isolated", "request_id": str(uuid4()),
                   "data_id": "frozen", "params": params}
        forwarded = check_request(SCENARIO, {"qa": request})
        self.assertEqual(check_request(SCENARIO, {"qa": forwarded.model_dump()}), forwarded)
        return forwarded.params

    def trial(self, params):
        original = deepcopy(self.report)
        result = scenario_compare(self.report, self.through_gateway(params))
        self.assertEqual(self.report, original)
        self.assertEqual(scenario_result_issue(self.report, params, result), "")
        return result

    def test_compared_and_adjusted_only(self):
        plans = candidates(_S3, "", [], self.report)
        first = plans["scenario"]
        self.assertTrue(first["compare_original"])
        self.assertEqual((first["loss_limit"], first["limit_source"]), (100000, "user"))
        result = self.trial(first)
        rows = result["tables"][-1]["rows"]
        self.assertEqual([row[2] for row in rows], [-6306.64, -3153.32, -6616.02, -3308.01, -285583.50, -142791.75])
        self.assertEqual([row[4] for row in rows], ["未超限"] * 4 + ["超限"] * 2)
        self.assertEqual([row[5] for row in rows[-2:]], [185583.50, 42791.75])
        self.assertIn("超限 185,583.50 元", result["summary"])
        self.assertIn("超限 42,791.75 元", result["summary"])
        history = [{"question": _S3, "status": "answered", "usage": {"analysis": plans}}]
        second = candidates(_S4, "", history, self.report)["scenario"]
        self.assertEqual(second["limit_source"], "user")
        result = self.trial(second)
        self.assertEqual(result["tables"][-1]["rows"],
                         [["S02 重度", "全仓减半", -142791.75, 100000., "超限", 42791.75]])
        self.assertIn("模拟损失 142,791.75 元", result["summary"])
        self.assertNotIn("中度", result["summary"])
        self.assertNotIn("原持仓", result["summary"])

    def test_thresholds_and_sources(self):
        for limit, expected, gap in [(6616.01, "超限", .01), (6616.02, "恰好到限", 0.), (6616.03, "未超限", .01)]:
            with self.subTest(limit=limit):
                result = self.trial(dict(_BASE, loss_limit=limit, limit_source="user"))
                self.assertEqual(result["tables"][-1]["rows"][0][2:], [-6616.02, limit, expected, gap])
                self.assertIn("100,000.00 元", result["facts"]["报告限额"])
                self.assertIn("本次假设", result["summary"])
        report_limit = dict(_BASE, loss_limit=100000, limit_source="report")
        result = self.trial(report_limit)
        self.assertIn("报告", result["summary"])
        self.assertIn("剩余额度 93,383.98 元", result["summary"])
        with self.assertRaisesRegex(ValueError, "报告限额"):
            scenario_compare(self.report, dict(report_limit, loss_limit=50000))

    def test_wrong_sources_unavailable_and_broken_results(self):
        params = dict(_BASE, loss_limit=100000, limit_source="report")
        for invalid in (dict(self.report, source="real"), dict(self.report, portfolio={"positions": []})):
            with self.assertRaisesRegex(ValueError, "模拟市场"):
                scenario_compare(invalid, params)
        result = self.trial(params)
        for field in ("summary", "tables", "facts"):
            wrong = deepcopy(result)
            if field == "summary":
                wrong[field] = "超限。"
            elif field == "tables":
                wrong[field][-1]["rows"][0][-1] = 1
            else:
                wrong[field]["限额核对 1"] = "超限。"
            self.assertIn("限额", scenario_result_issue(self.report, params, wrong))

    def test_profit_cannot_increase_the_loss_allowance(self):
        # 仅保留受冲击合约中的保护腿，净损益转正，损失归零而可用额度至多等于假设限额。
        params = dict(_BASE, quantities=[[-300, 0, 0, -400, 300, 100]], loss_limit=1000, limit_source="user")
        result = self.trial(params)
        row, = result["tables"][-1]["rows"]
        self.assertEqual(row[2:], [1746.87, 1000., "未超限", 1000.])
        self.assertIn("模拟损失 0.00 元", result["summary"])

    def test_amount_contract(self):
        self.assertEqual(set(validate_scenario_params(_BASE)),
                         {"quantities", "scenarios", "unsupported_shock", "without_portfolio"})
        for amount in (True, -10, 0, .001, "100000", float("inf"), float("nan"), 2**46, None):
            with self.subTest(amount=amount), self.assertRaises(QAError):
                self.through_gateway(dict(_BASE, loss_limit=amount, limit_source="user"))
        for extra in ({"limit_source": "report"}, {"loss_limit": 10000}, {"compare_original": True},
                      {"limit_source": "user", "loss_limit": 10000, "without_portfolio": True}):
            with self.subTest(extra=extra), self.assertRaises(QAError):
                self.through_gateway(_BASE | extra)

    def test_ratio_label_only_for_exact_scaling(self):
        base = [p["quantity"] for p in self.report["portfolio"]["positions"]]
        for n, value in [(3, -4962.01), (1, -1654.00)]:
            trial = [x*n//4 for x in base]
            result = self.trial({"quantities": [trial], "loss_limit": 100000, "limit_source": "report"})
            row, = result["tables"][-1]["rows"]
            self.assertEqual(row[1:3], [f"保留原仓 {25*n}%", value])
            self.assertEqual(result["facts"]["等比调整 1"], f"保留原仓 {25*n}%，较原仓减少 {100-25*n}%")
            self.assertIn(f"模拟净损失 {-value:,.2f} 元", str(result["facts"]))
            trial[0] += 1
            result = self.trial({"quantities": [trial]})
            self.assertNotIn("保留原仓", result["summary"])
