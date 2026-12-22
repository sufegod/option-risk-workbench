"""历史缺失与单组补算的证据、回退正文和可执行拆问。"""
import re
import unittest
from copy import deepcopy
from unittest.mock import patch

from riskapp.qa.calculations import history as h
from riskapp.qa.analysis import _Result, _values
from riskapp.qa.calculations.local import local_compute, local_plan
from tools.support.qa_positions import fixture

RR, TERM = "rr25_change", "term_spread"
REPORT = {"source": "real", "rule_version": h.quant.RULE_VERSION, "as_of": "2026-11-30",
          "features": {RR: {"value": -.03}}}
SERIES = {"period": "sessions", "count": 10, "metrics": [RR], "operation": "trend"}


class HistoryEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.days = [f"2026-11-{i}" for i in (16, 17, 18, 19, 20, 23, 24, 25, 26, 27)]
        self.rows = [[d, v] for d, v in zip(
            self.days, [.01161, -.018434, -.001651, -.006221, None, None, -.001025, -.005711, -.008831, .079198],
            strict=True)]

    def test_missing_dates_are_verified_and_reach_explanation_and_fallback(self):
        with patch.object(h, "_window", return_value=(self.days, 0, 10, self.days[0], False)), \
                patch.object(h, "_frozen_refs", return_value={}), \
                patch.object(h, "_observations", return_value=(self.rows, [], 0, ["day", RR])):
            result = h.history_stats(REPORT, SERIES)
            self.assertTrue(h.validate_history_result(REPORT, SERIES, result))
            evidence = _values("history", SERIES, _Result.model_validate(result))
            self.assertEqual(evidence["缺失日期"], "2026-11-20、2026-11-23")
            for s in (evidence["缺失日期"], "2026-11-27", "7.9198", "2026-11-17", "-1.8434"):
                self.assertIn(s, result["summary"])
            self.assertEqual(result["charts"][0]["values"][4:6], [None, None])
            result["facts"]["缺失日期"] = "2026-11-24"
            self.assertFalse(h.validate_history_result(REPORT, SERIES, result))

    def test_no_zero_imputation_or_truncated_list(self):
        for count in (2, 9):
            rows = [[d, None] for d in self.days[:count]]
            result = h._summarize(REPORT, SERIES | {"count": count}, self.days[0], rows, [], 0)
            self.assertIn("无法统计", result["summary"])
            self.assertEqual(result["facts"]["缺失日"], count)
            self.assertNotIn("最高值", result["facts"])
            self.assertEqual("缺失日期" in result["facts"], count <= 8)

    def test_date_in_extreme_question_and_similar_threshold(self):
        for text, operation in (
                ("近10个交易日 RR25 日变化哪天涨幅最大？缺了哪几天？", "extremes"),
                ("近10个交易日 RR25 日变化哪几天缺失？", "trend"),
                ("近10个交易日 RR25 日期分别是哪几天预警？", "alerts"),
                ("近10个交易日 RR25 跌幅不小于本日的有几天？", "similar")):
            with self.subTest(text=text):
                self.assertEqual(h.history_plan(text, "", [], REPORT)["operation"], operation)

    def test_joint_counts_and_coverage_have_distinct_meanings(self):
        # 两项分别缺 2 天，只有中间一天两项都没有分级，至少有一项缺失是 3 天。
        rows = [[d, -.04, *levels] for d, levels in zip(
            self.days[:4], [(None, 0), (None, None), (1, None), (2, 1)], strict=True)]
        params = SERIES | {"count": 4, "metrics": [RR, TERM], "operation": "alerts"}
        result = h._summarize(REPORT, params, self.days[0], rows, [], 0)
        f = _values("history", params, _Result.model_validate(result))
        self.assertEqual((f["至少缺一项的日数"], f["全部缺失的日数"]), (3, 1))
        self.assertEqual((f["有效日"], f["命中日数"]), (1, 1))
        self.assertIn("3 天至少缺一项", result["summary"])
        self.assertIn("1 天全部", result["summary"])
        self.assertIn("2026-11-19", result["summary"])

    def test_merge_only_when_change_and_grade_coverage_match_each_day(self):
        params = SERIES | {"count": 2, "operation": "similar"}
        rows = [[self.days[0], -.04, 1], [self.days[1], None, None]]
        result = h._summarize(REPORT, params, self.days[0], rows, [], 0)
        self.assertEqual(result["tables"][0]["rows"], [["RR25 日变化与分级", 1, 1]])
        self.assertEqual(result["facts"]["RR25 日变化分级有效日"], 1)
        self.assertEqual(result["facts"]["RR25 日变化有效日"], 1)
        rows[0][2], rows[1][2] = None, 0
        result = h._summarize(REPORT, params, self.days[0], rows, [], 0)
        self.assertEqual(len(result["tables"][0]["rows"]), 2)


class LocalEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.report = fixture()

    def compute(self, q):
        return local_compute(self.report, local_plan(q, "", [], self.report))

    def test_examples_for_split_are_executable(self):
        msg = local_plan("多头和空头的 Vega 分别合计多少？净敞口占全仓绝对敞口多少？", "", [], self.report)
        questions = re.findall("“(.+?)”", msg["clarify"])
        self.assertIn("暂不计算净敞口", msg["clarify"])
        self.assertEqual(len(questions), 2)
        for q, expected in zip(questions, ["129,000", "-97,600"], strict=True):
            self.assertIn(expected, self.compute(q)["summary"])
        msg = local_plan("1 月和 3 月的绝对 Vega 分别合计多少？", "", [], self.report)
        questions = re.findall("“(.+?)”", msg["clarify"])
        for q, expected in zip(questions, ["97,600", "121,900"], strict=True):
            self.assertIn("绝对 Vega 合计为 " + expected, self.compute(q)["summary"])

    def test_different_strikes_in_question_order_and_unknown_is_not_different(self):
        positions = self.report["portfolio"]["positions"]
        positions[4]["strike"] = 2.9
        q = "请算认沽 10012173 减认沽 10012870 的 IV 差，能把它当成市场期限利差吗？"
        result = self.compute(q)
        table = result["tables"][0]
        self.assertIn("+3.20 个百分点", result["summary"])
        self.assertIn("行权价不同", result["limitations"][0])
        self.assertEqual(result["facts"]["行权价"], "10012173 为 2.9、10012870 为 2.75")
        self.assertEqual([r[table["columns"].index("行权价")] for r in table["rows"]], [2.9, 2.75])
        self.assertEqual([r[-1] for r in table["rows"]], result["charts"][0]["values"])
        positions[4].pop("strike")
        unknown = self.compute(q)
        self.assertIn("缺失", unknown["facts"]["行权价"])
        self.assertNotIn("行权价不同", str(unknown))

    def test_float_tail_is_display_only(self):
        legs = self.report["portfolio"]["positions"]
        for leg, v in zip(legs, [4500, 13600.000000000002, -57599.99999999999, -76800, 66600, 69400], strict=True):
            leg["vega"] = v
        original = deepcopy(self.report)
        net = self.compute("全仓净 Vega 合计多少？")
        self.assertIn("19,700。", net["summary"])
        self.assertIn("(-57,600)", net["formulas"][0])
        self.assertEqual(net["tables"][0]["rows"][2][-1], legs[2]["vega"])
        ratio = self.compute("3 月绝对 Vega 占全仓多少？")
        self.assertEqual(ratio["formulas"], ["136,000 ÷ 288,500 ≈ 47.14%"])
        self.assertEqual(original, self.report)
