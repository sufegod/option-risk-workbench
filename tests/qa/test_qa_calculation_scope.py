"""固定补算必须核对范围、分母、运算顺序和单位。"""
import unittest

from riskapp.runtime.workbench import inputs as desk
from riskapp.simulation import workspace as desk_sim
from riskapp.simulation import positions as sim_positions
from riskapp.qa.calculations.local import local_compute, local_plan
from tools.support.qa_positions import fixture


class ScopeTests(unittest.TestCase):
    def setUp(self):
        self.report = fixture()

    def calculate(self, question, quote="", history=()):
        plan = local_plan(question, quote, history, self.report)
        self.assertNotIn("clarify", plan)
        return local_compute(self.report, plan)

    def test_months_and_reference(self):
        for group in ("1 月和 3 月", "1、3月", "一、三月", "一月与三月", "１，３月"):
            with self.subTest(group=group):
                out = self.calculate(group + "的绝对 Vega 占全仓多少？")
                self.assertEqual(out["formulas"], ["219,500 ÷ 226,600 ≈ 96.87%"])
        self.assertIn("24,300", self.calculate("一月和三月净 Vega 合计多少？")["summary"])
        self.assertIn("-97,600", self.calculate("这两笔的净 Vega 合计多少？", "1 月两份空头")["summary"])
        with self.assertRaisesRegex(ValueError, "匹配"):
            self.calculate("这两笔的净 Vega 合计多少？", "1 月、3 月")

    def test_simulated_tenor_and_contract_codes(self):
        snap = desk_sim._make(desk.Selection(market="simulated", scenario="S02", strength="medium",
                                             portfolio="P02"))
        self.report = {"source": "simulated", "as_of": snap["as_of"],
                       "portfolio": sim_positions.evaluate_positions(snap)}
        expected = self.report["portfolio"]["positions"][1:3]
        for question in ("30天认沽空头的净 Vega 合计多少？", "SIM261213P2760 和 SIM261213P2910 的净Vega合计"):
            out = self.calculate(question)
            self.assertEqual(out["charts"][0]["labels"], [p["contract_id"] for p in expected])
            self.assertAlmostEqual(sum(out["charts"][0]["values"]), -3008231.30, places=2)

    def test_signed_order(self):
        for scope in ("1月认购减认沽", "1月10012949减10012870"):
            out = self.calculate(scope + "的 IV 差值是多少？")
            self.assertIn("-3.90 个百分点", out["summary"])
            self.assertEqual(out["charts"][0]["labels"], ["10012949", "10012870"])
        self.assertIn("+3.90 个百分点", self.calculate("1月认沽减认购的 IV 差多少")["summary"])

    def test_ambiguous_scope_unsupported_unit_and_denominator(self):
        for question in ("1 月认购和 3 月认沽净 Vega 合计多少", "除了1月以外的净Vega总和",
                         "第3笔和第4笔持仓净Vega合计多少？", "这两笔的净 Vega 合计多少？",
                         "2026年1月净Vega合计多少？", "近月净Vega合计", "1 月和 3 月分别合计 Vega 是多少",
                         "1月认购的绝对 Vega 占全部认购的多少？", "1月的绝对Vega占3月的绝对Vega多少？",
                         "1月每一笔绝对Vega占全仓比例", "10012949 的 IV 换算成元", "10012949 IV 转成 bp",
                         "1月两份合约IV相差百分之几？", "1月两份合约IV相差多少基点？"):
            with self.subTest(question=question):
                self.assertIn("clarify", local_plan(question, "", [], self.report))
        for question in ("RR25 中 IV 差值是什么意思？", "市场截面 Gamma 峰值占比多少？", "1月空头承压了吗？"):
            self.assertIsNone(local_plan(question, "", [], self.report))

    def test_closed_parameters(self):
        good = local_plan("全仓净 Vega 合计多少", "", [], self.report)
        for change in ({"operation": "formula"}, {"formula": "1+2"}, {"field": "quantity"},
                       {"operation": "share"}, {"directions": [True]}, {"absolute": "false"},
                       {"codes": ["../report.json"]}, {"months": [0]}, {"days": [30.5]}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                local_compute(self.report, {**good, **change})
