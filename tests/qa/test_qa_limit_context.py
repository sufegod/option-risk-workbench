"""模拟限额的来源、跨轮承接与条件核对。"""
import unittest

from riskapp.qa.analysis import candidates
from riskapp.qa.planning.scope import scenario_issue


class LimitContextTests(unittest.TestCase):
    def setUp(self):
        self.history = []
        self.report = {
            "source": "simulated", "data_id": "frozen",
            "simulation": {"scenario": "S02", "strength": "medium", "portfolio": "P02"},
            "portfolio": {"budget": 100000.0, "id": "P02", "positions": [
                {"quantity": q, "contract_id": f"SIM261213P{index:04}", "days": 30,
                 "side": "P", "expiry": "2026-12-13"} for index, q in enumerate((-800, 300))
            ]},
        }

    def plan(self, text):
        demand = {}
        params = candidates(text, "", self.history, self.report, demands=demand)["scenario"]
        if "clarify" not in params:
            req = demand["scenario"]
            self.assertEqual(scenario_issue(req, req, params), "")
            self.history.append({"question": text, "status": "answered", "usage": {"analysis": {"scenario": params}}})
        return params

    def test_change_limit_only_then_return_to_report(self):
        a = self.plan("S02 轻度、中度和重度下，分别比较原持仓和全仓减半后的模拟损益，哪些超过 10 万元的损失限额？")
        self.assertTrue(a["compare_original"])
        self.assertEqual((a["loss_limit"], a["limit_source"]), (100000, "user"))
        b = self.plan("只看 S02 重度，全仓减半后还超限多少元？")
        self.assertNotIn("compare_original", b)
        self.assertEqual(b["quantities"], [[-400, 150]])
        self.assertEqual(b["scenarios"], [{"scenario": "S02", "strength": "strong"}])
        for text, threshold, source in [
            ("那如果限额改为 15 万元呢？", 150000, "user"),
            ("还剩多少额度，是否超限？", 150000, "user"),
            ("改按报告限额核对呢？", 100000, "report"),
            ("按 142,791.75 元的限额计算，恰好到限了吗？", 142791.75, "user"),
        ]:
            with self.subTest(text):
                c = self.plan(text)
                self.assertEqual((c["loss_limit"], c["limit_source"]), (threshold, source))
                self.assertEqual((c["quantities"], c["scenarios"]), (b["quantities"], b["scenarios"]))
        self.assertEqual(self.report["portfolio"]["budget"], 100000)
        self.assertFalse(self.plan("现在只看原持仓，超限多少？")["quantities"])

    def test_no_limit_leak(self):
        self.plan("S02 重度下全仓减半，按 15 万元的限额超限了吗？")
        for change in [{"status": "failed"}, {"data_id": "other"}, {"usage": {"analysis": {}}}]:
            with self.subTest(change):
                self.history = [self.history[0], self.history[0] | change]
                plan = self.plan("本报告的模拟损失超过限额了吗？")
                self.assertEqual(plan["limit_source"], "report")
                self.assertFalse(plan["quantities"])
                self.assertEqual(plan["scenarios"][0]["strength"], "medium")
        self.assertNotIn("loss_limit", self.plan("把全仓减半后模拟损益是多少？"))

    def test_invalid_limit_keeps_question_unexecuted(self):
        for text in ["限额设为 0 元呢？", "如果限额是 12 万元或 13 万元？", "限额为 -2 万元",
                     "损失限额用 200.002 元", "损失限额 15 美元", "把限额改为十万元", "假设亏损 12 万元，会超限吗？",
                     "如果限额减半呢？", "如果限额改成 5% 呢？"]:
            with self.subTest(text):
                self.assertIn("clarify", self.plan(text))
        self.assertFalse(self.history)
        self.report["portfolio"].pop("budget")
        self.assertIn("clarify", self.plan("报告是否超限？"))
        self.assertEqual(self.plan("按 10 万元的限额计算是否超限")["loss_limit"], 100000)
        self.report["portfolio"]["positions"] = []
        self.assertIn("clarify", self.plan("按 10 万元的限额计算是否超限"))

    def test_limit_does_not_enable_real_pnl(self):
        self.report.pop("simulation")
        self.report["source"] = "real"
        self.assertFalse(candidates("这个限额是什么意思？", "", [], self.report))
        self.assertNotIn("loss_limit", self.plan("全仓减半后的模拟损失超过10万元限额吗？"))
