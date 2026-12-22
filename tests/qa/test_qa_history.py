"""Q09 的参数边界、连续事件、原精度、共享图表及独立年度对照。"""
import json
import unittest
from copy import deepcopy
from unittest.mock import patch

from riskapp.qa.calculations import history as h
from riskapp.reports.archive import data_root
from riskapp.agent.skill_loader import ROOT, _parse_skill
from tools.validation.check_qa_history import QUESTIONS, REFERENCE, compare, independent

RR, TERM = "rr25_change", "term_spread"
REAL = {"source": "real", "triggers": [RR], "features": {RR: {"value": -.03}}}
SIMILAR = {"period": "months", "count": 12, "operation": "similar", "metrics": [RR, TERM], "direction": "down"}
ALERTS = {"period": "months", "count": 12, "operation": "alerts", "metrics": [RR, TERM]}
Q3 = "过去一年，RR25和期限结构同时触发预警的交易日有多少个？分别是哪几天？"


class HistoryPlanTests(unittest.TestCase):
    def plan(self, question, prior=None, quote=""):
        history = [{"usage": {"analysis": {"history": prior}}}] if prior else []
        return h.history_plan(question, quote, history, REAL)

    def test_joint_count_and_date_requests(self):
        first, second = Q3.split("？", 1)
        prior = [{"status": "answered", "question": first, "usage": {"analysis": {"history": ALERTS}}}]
        for q, context, outputs in (
                (Q3, [], ["count", "dates"]), (first, [], ["count"]), (second, prior, ["dates"]),
                (first + "？日期分别是？", [], ["count", "dates"]), ("日期分别是？", prior, ["dates"]),
                ("过去一年RR25和期限结构同时预警的是哪几个交易日？", [], ["dates"])):
            with self.subTest(question=q):
                demand = h.history_demand(q, "", context, REAL)
                self.assertEqual((demand["relation"], demand["outputs"]), ("joint", outputs))
                self.assertEqual(demand["metrics"], [RR, TERM])
                self.assertEqual(h.history_plan(q, "", context, REAL), ALERTS)
        self.assertEqual(self.plan(second, {**ALERTS, "min_level": 2}), {**ALERTS, "min_level": 2})
        self.assertEqual(h.history_demand("过去一年 RR25 与期限结构预警几天？", "", [], REAL)["relation"],
                         "unspecified")
        self.assertEqual(h.history_demand("过去一年 RR25 预警几天？", "", [], REAL)["relation"], "single")

    def test_unsupported_relations_are_never_collapsed_to_joint(self):
        for relation, questions in {
            "separate": ("RR25和期限结构各自预警几天？", "分开统计RR25和期限结构预警几天？",
                         "分别统计两项指标的预警日期", "RR25和期限结构分别触发预警的日期是哪些？"),
            "union": ("RR25或期限结构预警几天？", "RR25和期限结构任一项预警的日期？"),
            "mixed_threshold": ("RR25至少1级且期限结构至少二级的交易日有多少个？",
                                "RR25和期限结构分别达到1、2级以上预警有几天？"),
        }.items():
            for question in questions:
                q = "过去一年" + question
                with self.subTest(question=q):
                    self.assertEqual(h.history_demand(q, "", [], REAL)["relation"], relation)
                    self.assertIn("clarify", self.plan(q))
                    self.assertIn("clarify", self.plan(q, ALERTS))
        self.assertIn("clarify", self.plan("各自预警几天？"))
        self.assertIn("clarify", self.plan("RR25或期限结构预警几天？"))
        for q in ("分开统计呢？", "各自呢？", "改成任一指标呢？", "按不同门槛呢？"):
            self.assertIn("clarify", self.plan(q, ALERTS))
        self.assertEqual(self.plan("过去一年RR25和期限结构同时触发二级或以上预警几天？"),
                         {**ALERTS, "min_level": 2})

    def test_date_followup_is_bounded(self):
        prior = {"status": "answered", "question": Q3, "usage": {"analysis": {"history": ALERTS}}}
        ordinary = {"status": "answered", "question": "如何评级？"}
        q = "分别是哪几天？"
        self.assertEqual(h.history_plan(q, "", [prior, ordinary], REAL), ALERTS)
        for history in ([], [prior, ordinary, ordinary], [prior, {"status": "failed"}],
                        [prior, {"status": "answered", "question": "各自预警几天？"}],
                        [dict(prior, trace_id="other")], [dict(prior, data_id="other")]):
            self.assertIsNone(h.history_plan(q, "", history, REAL))
        self.assertIsNone(h.history_plan("今天哪些指标触发预警？", "", [prior], REAL))

    def test_question_and_followup_use_different_intersections(self):
        self.assertEqual(self.plan(QUESTIONS[0]), SIMILAR)
        self.assertEqual(self.plan(QUESTIONS[1], SIMILAR), ALERTS)
        first = self.plan("过去一年有多少次类似的 RR25 下跌？")
        self.assertEqual(first, {**SIMILAR, "metrics": [RR]})
        self.assertEqual(self.plan("其中多少天期限结构也预警？", first), SIMILAR)
        self.assertEqual(self.plan("合并连续日期后有几次？", SIMILAR), SIMILAR)
        self.assertEqual(self.plan("那近半年呢？", ALERTS), {**ALERTS, "count": 6})
        self.assertEqual(self.plan("过去一年两项指标同时预警几天？", quote="RR25 和期限结构"), ALERTS)
        self.assertIn("clarify", self.plan("过去一年两项指标同时预警几天？"))
        self.assertEqual(self.plan("如果要求至少 2 级呢？", ALERTS), {**ALERTS, "min_level": 2})

    def test_implicit_reference_after_reading_or_quoting_report(self):
        q = "过去一年这种跌幅发生过几次？其中几天期限结构也预警？"
        self.assertEqual(self.plan(q, quote="RR25 下跌"), SIMILAR)
        prev = [{"question": "今天的 RR25 是怎样计算的？"}]
        self.assertEqual(h.history_plan(q, "", prev, REAL), SIMILAR)
        self.assertEqual(self.plan("过去一年 RR25 和期限结构同时预警的日期？"), ALERTS)

    def test_metrics_and_periods(self):
        self.assertEqual(self.plan("最近二十个交易日 RR25 日变化走势"),
                         {"operation": "trend", "metrics": [RR], "period": "sessions", "count": 20})
        self.assertEqual(self.plan("近三个月的 RR25 走势"), {
            "operation": "trend", "metrics": ["rr25"], "period": "months", "count": 3})
        self.assertEqual(self.plan("过去一年，RR25 日变化排第几？不含报告日。")["operation"], "rank")
        self.assertEqual(self.plan("近半年局部曲率的最大值和最小值")["operation"], "extremes")
        self.assertEqual(self.plan("过去一年 IV 偏离达到二级及以上预警几天？")["min_level"], 2)
        self.assertEqual(self.plan("近12个月截面集中度预警几天？")["metrics"], ["concentration"])
        for question in ("过去两年 RR25 的走势？", "近 501 个交易日的期限结构走势？",
                         "去年 RR25 日变化的走势", "过去一年含今天 RR25 的走势"):
            self.assertIn("clarify", self.plan(question))
        self.assertIn("clarify", h.history_plan(QUESTIONS[1], "", [], {"source": "simulated"}))

    def test_no_history_for_other_tasks_or_stale_followup(self):
        for q in ("98.48% 为什么只有 2 级？", "1 月空头减半呢？", "两个期限是否同时承压？",
                  "过去 500 个交易日的分位分母是怎么来的？", "这几个相似案例说明什么？",
                  "IV 历史偏离和 RR25 偏斜变化有什么区别？"):
            self.assertIsNone(self.plan(q), q)
            self.assertIsNone(self.plan(q, SIMILAR), q)
        self.assertIsNone(h.history_plan("其中几次？", "", [
            {"status": "failed", "usage": {"analysis": {"history": SIMILAR}}}], REAL))

    def test_restricted_params_early_rejection(self):
        with patch.object(h, "load_snapshot") as load:
            for change in ({"sql": "SELECT 1"}, {"path": "foo"}, {"ref": 0}, {"count": True},
                           {"count": 13}, {"count": 0}, {"period": "day"}, {"direction": "up"},
                           {"metrics": [RR, RR]}, {"metrics": [RR, []]}, {"operation": "delete"},
                           {"min_level": True}, {"metrics": ["rr25"]}, {"metrics": ["alert_level", TERM]},
                           {"metrics": [TERM], "operation": "similar"}):
                with self.subTest(change=change), self.assertRaises(ValueError):
                    h.history_stats(REAL, {**ALERTS, **change})
            for source in ("real", "simulated"):
                with self.assertRaises(ValueError):
                    h.history_stats({"source": source}, ALERTS)
            load.assert_not_called()

    def test_skill_contract(self):
        skill = _parse_skill((ROOT / "qa/historical_statistics/SKILL.md").read_text(encoding="utf-8"))
        self.assertEqual(skill.tools, ["case__history_stats"])


class HistoryBoundaries(unittest.TestCase):
    def stats(self, values, levels=None, params=SIMILAR, report=REAL):
        result = {"facts": {}, "formulas": [], "limitations": [], "tables": [], "charts": []}
        rows = [[f"2026-01-{i + 1:02d}", v, *(levels[i] if levels else (2, 1))]
                for i, v in enumerate(values)]
        h._frequency(report, params, rows, result)
        return result

    def test_acceptance_example_and_unrounded_boundary(self):
        result = self.stats([-.03, -.04, None, -.035, .04, -.02])
        f = result["facts"]
        self.assertEqual((f["有效日"], f["缺失日"], f["命中日数"], f["合并事件数"]), (5, 1, 3, 2))
        self.assertEqual(f["命中日期"], "2026-01-01、2026-01-02、2026-01-04")
        almost = self.stats([-.02999999999, -.03000000001, .0300000001, -.03])
        self.assertEqual(almost["facts"]["命中日数"], 2)
        self.assertEqual(almost["facts"]["合并事件数"], 2)

    def test_missing_intersection_and_zero_are_distinguishable(self):
        unknown = self.stats([-.03, -.02], [(2, None), (1, 2)])
        self.assertIn("无法确定", unknown["summary"])
        self.assertNotIn("其中确认联合预警日数", unknown["facts"])
        self.assertNotIn("0 天", unknown["summary"])
        known = self.stats([-.03, -.02], [(2, 0), (1, 2)])
        self.assertEqual(known["facts"]["其中确认联合预警日数"], 0)
        self.assertNotIn("无法确定", known["summary"])
        none = self.stats([None, None], [(None, None), (None, 2)])
        self.assertNotIn("命中日数", none["facts"])
        self.assertIn("不能确定", none["summary"])

    def test_direction_and_trigger_independence(self):
        result = self.stats([-.01, .09, None, -.08], [(1, 2), (3, 1), (None, 1), (2, 3)], ALERTS)
        f = result["facts"]
        self.assertEqual((f["命中日数"], f["合并事件数"], f["缺失日"]), (3, 2, 1))
        with self.assertRaises(ValueError):
            self.stats([.04], params={**SIMILAR, "direction": "up"})

    def test_incomplete_prehistory_does_not_invent_grades(self):
        calendar = ("2026-01-01", "2026-01-02", "2026-01-05")
        with patch.object(h, "_read_day", side_effect=lambda d, _: h.quant.empty_day(d)):
            rows, notes, _, columns = h._observations(ALERTS, calendar, 1, 2, {calendar[0]: "offline"})
        self.assertEqual(columns, ["day", RR, RR + "_level", TERM + "_level"])
        self.assertEqual(rows, [["2026-01-02", None, None, None]])
        self.assertIn("前序行情不全", notes[0])

    def test_table_chart_same_values_and_competition_rank(self):
        data = [["2026-01-01", -.03], ["2026-01-02", None], ["2026-01-05", .04]]
        result = {"facts": {}, "tables": [], "charts": [], "formulas": []}
        h._series(REAL, {"operation": "rank", "metrics": [RR]}, data, result)
        self.assertEqual(result["facts"]["插入名次"], 2)
        self.assertEqual(result["facts"]["缺失日"], 1)
        chart = result["charts"][0]
        self.assertEqual(chart["values"], [-3.0, None, 4.0])
        self.assertEqual(result["tables"][0]["rows"], [list(r) for r in zip(chart["labels"], chart["values"])])


class HistoryCoverageTests(unittest.TestCase):
    def setUp(self):
        self.calendar = [f"2026-01-{i:02d}" for i in range(1, 12)]
        self.report = {**REAL, "as_of": self.calendar[-1], "rule_version": h.quant.RULE_VERSION}
        self.enterContext(patch.object(h, "_window", return_value=(self.calendar, 0, 10, self.calendar[0], False)))
        self.enterContext(patch.object(h, "_frozen_refs", return_value={}))
        self.observations = self.enterContext(patch.object(h, "_observations"))

    def result(self, values, params=ALERTS):
        rows = [[day, *values(i)] for i, day in enumerate(self.calendar[:-1])]
        columns = ["day", RR] + ([RR + "_level", TERM + "_level"] if len(rows[0]) == 4 else [])
        self.observations.return_value = (rows, [], 0, columns)
        result = h.history_stats(self.report, params)
        self.observations.reset_mock()
        self.assertTrue(h.validate_history_result(self.report, params, result))
        self.observations.assert_not_called()
        return result

    def test_zero_unknown_and_long_lists(self):
        zero = self.result(lambda i: [.01, 0, 1])
        self.assertEqual(zero["facts"]["命中日数"], 0)
        unknown = self.result(lambda i: [.01, 2, None])
        self.assertNotIn("命中日数", unknown["facts"])
        unknown["facts"]["命中日数"] = 0
        self.assertFalse(h.validate_history_result(self.report, ALERTS, unknown))
        many = self.result(lambda i: [.01, 2, 1 if i else None])
        self.assertEqual(many["facts"]["命中日数"], 9)
        self.assertNotIn("命中日期", many["facts"])
        self.assertEqual([r[0] for r in many["tables"][-1]["rows"]], self.calendar[1:-1])
        many["tables"][-1]["rows"].pop()
        self.assertFalse(h.validate_history_result(self.report, ALERTS, many))

    def test_missing_duplicate_wrong_metric_and_wrong_counts(self):
        original = self.result(lambda i: [.01, 2, None if not i else int(i % 2)])
        for path, wrong in (
                (("daily_columns", 2), TERM + "_level"), (("daily", 0, 0), self.calendar[1]),
                (("daily", 0, 3), 1), (("daily", 3, 2), None), (("daily", 3, 2), True),
                (("facts", "交易日总数"), 9), (("facts", "区间起点"), self.calendar[1]),
                (("facts", "截止日不含"), self.calendar[-2]), (("facts", "命中日数"), 0),
                (("facts", "有效日"), 10), (("facts", "缺失日"), True), (("facts", "命中日期"), "其他"),
                (("tables", 0, "rows", 1, 1), 0), (("tables", 1, "rows", 0), original["tables"][1]["rows"][1]),
                (("tables", 1, "rows", 0, 0), self.calendar[-1]), (("tables", 1, "rows", 0, 2), 3),
                (("tables", 1, "columns", 1), "截面集中度（级）"), (("summary",), "误报命中 0 天。")):
            with self.subTest(path=path, wrong=wrong):
                damaged = deepcopy(original)
                node = damaged
                for k in path[:-1]:
                    node = node[k]
                node[path[-1]] = wrong
                self.assertFalse(h.validate_history_result(self.report, ALERTS, damaged))
        for key in ("daily", "tables", "daily_columns"):
            damaged = deepcopy(original)
            damaged[key].pop()
            self.assertFalse(h.validate_history_result(self.report, ALERTS, damaged))
        for params in ({**ALERTS, "min_level": 2}, {**ALERTS, "metrics": [TERM, RR]}):
            self.assertFalse(h.validate_history_result(self.report, params, original))

    def test_similar_and_series_coverage(self):
        similar = self.result(lambda i: [-.04, None, 1] if i == 0 else [.01, 1, 1], SIMILAR)
        self.assertIn("交集限制", similar["facts"])
        similar["limitations"].clear()
        self.assertFalse(h.validate_history_result(self.report, SIMILAR, similar))
        for op in ("trend", "rank", "extremes"):
            params = {**ALERTS, "operation": op, "metrics": [RR]}
            result = self.result(lambda i: [None if i == 0 else .03], params)
            result["charts"][0]["values"][0] = 0
            self.assertFalse(h.validate_history_result(self.report, params, result))


class HistoryRealData(unittest.TestCase):
    def test_independent_year_by_day(self):
        archive = data_root() / "reports" / REFERENCE / "report.json"
        if not archive.is_file():
            self.skipTest("此测试环境未附带 Q09 真实日参考归档")
        report = json.loads(archive.read_bytes())
        original = deepcopy(report)
        rows = independent(report)
        self.assertEqual(len(rows), 241)
        a, b = compare(report, rows)
        f = a["result"]["facts"]
        self.assertEqual((f["有效日"], f["命中日期"], f["命中日中分级缺失"]), (141, "2026-07-14", 1))
        self.assertEqual(f["期限结构分级有效日"], 224)
        self.assertIn("无法确定", a["result"]["summary"])
        self.assertNotIn("其中确认联合预警日数", f)
        self.assertEqual((b["result"]["facts"]["有效日"], b["result"]["facts"]["缺失日"]), (138, 103))
        self.assertEqual(b["result"]["tables"][-1]["rows"], [
            ["2026-02-02", 2, 2], ["2026-03-09", 1, 2], ["2026-11-27", 3, 1]])
        for check in (a, b):
            daily = [[row["交易日"], row["有符号日变化"], row["RR25等级"], row["期限结构等级"]] for row in rows]
            self.assertTrue(h.validate_history_result(report, check["params"], {**check["result"], "daily": daily}))
        self.assertEqual(original, report)
        self.assertEqual(report, json.loads(archive.read_bytes()))


if __name__ == "__main__":
    unittest.main()
