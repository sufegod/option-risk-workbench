"""M37 跨日缺失核查。构造两翼分别失效、次日受前值牵连、之后恢复的序列。"""
import json
import unittest
from copy import deepcopy
from unittest.mock import patch

from riskapp.qa.calculations import history as h
from riskapp.integrations.mcp.qa_tools import HISTORY, QAError, check_request
from riskapp.qa.planning.scope import history_issue
from riskapp.reports.archive import data_root


RR = "rr25_change"
DATE = "2026-12-18"
QUESTION = "我发现12月18日前后几天都没能计算出RR25 偏斜变化这个指标，这是为什么"
DIAG = {"period": "sessions", "count": 5, "operation": "diagnose", "metrics": [RR]}
AROUND = DIAG | {"window": "around", "anchor": DATE}
REPORT = {"source": "real", "rule_version": h.quant.RULE_VERSION, "as_of": DATE,
          "missing_indicators": [{"name": RR}]}


class HistoryDates(unittest.TestCase):
    def plan(self, q, prior=None):
        args = (q, "", prior or [], REPORT)
        plan = h.history_plan(*args)
        if plan and "clarify" not in plan:
            self.assertFalse(history_issue(h.history_demand(*args), {"relation": "single"}, plan))
        return plan

    def test_question_and_elliptical_followups(self):
        self.assertEqual(self.plan(QUESTION), AROUND)
        self.assertEqual(self.plan("12月18日前后 RR25 为什么缺失？"), AROUND)
        self.assertEqual(self.plan("报告日前后各3个交易日 RR25 为什么缺失？"), AROUND | {"count": 3})
        self.assertIsNone(self.plan("这份报告里 RR25 的前后值是什么意思？"))
        self.assertIsNone(self.plan("请对比一下 RR25 前后值", [{"question": QUESTION}]))
        self.assertEqual(self.plan("这几天这个数怎么一直是横线"), DIAG | {"window": "recent"})
        for prior in [{"question": QUESTION}, {"question": QUESTION, "usage": {"analysis": {"history": AROUND}}}]:
            self.assertEqual(self.plan("那前几天呢？", [prior]), DIAG)
            self.assertEqual(self.plan("这几天这个数怎么一直是横线", [prior]), DIAG | {"window": "recent"})
            self.assertIsNone(self.plan("今天RR25为什么算不出来？", [prior]))
            self.assertIsNone(self.plan("为什么RR25缺失导致只有4/5？", [prior]))
            self.assertIsNone(self.plan("那是因为交易清淡吗？", [prior]))
        self.assertIsNone(self.plan("为什么这份报告只有4/5项参评？RR25呢？"))
        self.assertIsNone(self.plan("为什么RR25缺失导致只有4/5？"))
        self.assertIsNone(self.plan("4/5 是什么意思？是不是RR25？"))
        self.assertIsNone(self.plan("12月23日到期的期权和 RR25 有关系吗？"))
        self.assertIsNone(self.plan("12月18日RR25为什么无法计算？"))
        self.assertEqual(self.plan("这次RR25为什么算不出来？过去一个月出现过多少次类似情况？"),
                         DIAG | {"period": "months", "count": 1})
        for phrase in ("为什么RR25今天是空白？", "今天为什么没有RR25值？", "RR25今天为什么没显示？"):
            self.assertEqual(self.plan(phrase + "过去一个月这种情况有几次？"),
                             DIAG | {"period": "months", "count": 1})

    def test_numeric_limits_prior_day_and_no_leakage(self):
        for word in ("昨天", "上一交易日", "上一个交易日"):
            self.assertEqual(self.plan(word + "RR25日变化为什么缺失？"), DIAG | {"count": 1})
        for text in ("2026-12-17", "12月17号", "12/17"):
            self.assertEqual(self.plan(text + "RR25为何无法计算？"),
                             DIAG | {"count": 1, "window": "on", "anchor": "2026-12-17"})
        self.assertEqual(self.plan("今年以来RR25预警多少次？"),
                         DIAG | {"count": 1, "window": "ytd", "operation": "alerts"})
        self.assertEqual(self.plan("最近几天RR25日变化走势"),
                         DIAG | {"window": "recent", "operation": "trend"})
        self.assertEqual(self.plan("最近5个交易日RR25怎么一直都是空白？"), DIAG | {"window": "recent"})
        self.assertEqual(self.plan("最近5个交易日RR25日变化走势"), DIAG | {"operation": "trend"})
        self.assertEqual(self.plan("12月18日前5个交易日RR25为何算不出？"), DIAG)
        self.assertEqual(self.plan("今天和昨天 RR25 为什么都没有？"), DIAG | {"window": "recent", "count": 2})
        self.assertEqual(self.plan("4月5日RR25的数值为什么缺失？")["anchor"], "2026-04-05")
        self.assertEqual(self.plan("04/05 RR25的数值为什么缺失？")["anchor"], "2026-04-05")
        self.assertEqual(self.plan("过去一年RR25为什么没有数值？")["operation"], "diagnose")
        for q in ("12月21日前后几天RR25为什么缺失？", "2月30日RR25为何算不出来？",
                  "2026-12-10和2026-12-15前后哪几天RR25缺失？", "过去501天为什么RR25无法计算？"):
            self.assertIn("clarify", self.plan(q))
        demand = h.history_demand(QUESTION, "", [], REPORT)
        for change in ({"count": 4}, {"anchor": "2026-12-17"}, {"metrics": ["term_spread"]}, {"operation": "trend"}):
            self.assertTrue(history_issue(demand, {"relation": "single"}, AROUND | change))

    def test_model_cannot_introduce_unrequested_history(self):
        self.assertEqual(h.model_history_plan("过去三个交易日的RR25数据是否可用", "", [], REPORT, RR),
                         DIAG | {"count": 3})
        for text, name in (("这份报告的RR25数据能用吗", RR), ("过去五天曲率可以查吗", RR),
                           (QUESTION, "invalid"), ("最近几天RR25走势", "term_spread")):
            self.assertIn("clarify", h.model_history_plan(text, "", [], REPORT, name))
        self.assertIn("clarify", h.history_plan(QUESTION, "", [], REPORT | {"source": "simulated"}))
        prior = [{"question": QUESTION, "usage": {"analysis": {"history": AROUND}}}]
        self.assertIn("clarify", h.model_history_plan("12月18日 RR25 为什么缺失？", "", prior, REPORT, RR))

    def test_data_access_is_restricted_at_gateway(self):
        req = {"tool": HISTORY, "data_id": "test", "trace_id": "demo",
               "request_id": "00000000-0000-0000-0000-000000000000", "params": AROUND}
        self.assertEqual(check_request(HISTORY, {"qa": req}).params, AROUND)
        for change in ({"anchor": "2026-12-41"}, {"anchor": True}, {"window": "override"},
                       {"window": "recent"}, {"count": 250}, {"url": "http://invalid"}, {"count": True},
                       {"operation": "similar"}, {"metrics": [RR, "term_spread"]}):
            with self.assertRaises(QAError):
                check_request(HISTORY, {"qa": req | {"params": AROUND | change}})

    def test_natural_window_is_cut_off_at_report(self):
        days = tuple(f"2026-12-{d:02d}" for d in (4, 7, 8, 9, 10, 11, 14, 15, 16, 17, 18, 21, 22))
        study = {"source": h.CALENDAR_SOURCE, "start": days[0], "end": days[-1], "days": list(days)}
        self.enterContext(patch.object(h.quant, "available_calendar", return_value=days))
        folder = self.enterContext(patch.object(h, "study_dir"))
        folder.return_value.__truediv__.return_value.read_bytes.return_value = json.dumps(study).encode()
        for params, expected in [(AROUND, days[5:11]), (AROUND | {"anchor": days[6], "count": 2}, days[4:9]),
                                 (DIAG | {"window": "recent"}, days[6:11]), (DIAG, days[5:10]),
                                 (DIAG | {"window": "ytd", "count": 1}, days[:11])]:
            calendar, first, end, *_ = h._window(DATE, params)
            self.assertEqual(calendar[first:end], expected)
        for anchor in ("2026-12-21", "2026-12-12"):
            with self.assertRaises(ValueError):
                h._window(DATE, AROUND | {"anchor": anchor})


class DiagnosisTests(unittest.TestCase):
    def setUp(self):
        self.dates = [f"2026-12-{d:02d}" for d in (10, 11, 14, 15, 16, 17, 18)]
        self.read = []
        self.enterContext(patch.object(h, "_frozen_refs", return_value={self.dates[0]: "frozen"}))
        self.enterContext(patch.object(h, "_window", return_value=(self.dates, 1, 7, self.dates[1], False)))
        self.enterContext(patch.object(h, "_read_day", side_effect=self.day))
        self.report = REPORT | {"features": {RR: {"value": .009, "level": 1}}, "missing_indicators": []}

    def day(self, d, ref):
        self.read.append(d)
        i = self.dates.index(d)
        day = h.quant.empty_day(d)
        day.update(data_id=d, previous_trading_day=self.dates[i - 1] if i else None, rr=.01 * i, spread=.01)
        day["concentration"]["value"] = .4
        day["grid"] = {(30, "put25"): (.18, []), (30, "call25"): (.18 + day["rr"], []),
                       (30, "atm"): (.19, []), (60, "atm"): (.18, [])}
        if i in (2, 3):
            node, side, span = ("put25", "认沽", .366) if i == 2 else ("call25", "认购", .477)
            day["grid"].pop((30, node))
            day["rr"] = None
            day["grid_gaps"][(30, node)] = {"node": node, "tenor_days": 30, "expiry_days": 8 - i,
                                             "code": "delta_span", "span": span, "limit": .35,
                                             "reason": f"{side}跨度 {span} 超过 0.35。"}
        return day

    def test_previous_only_current_and_recovery_are_distinct(self):
        out = h.history_stats(self.report, AROUND)
        self.assertNotIn(DATE, self.read)
        rows = out["daily"]
        self.assertIsNotNone(rows[0][1])
        self.assertEqual(rows[0][3]["code"], "incomplete_window")
        self.assertEqual([i["node"] for i in rows[2][3]["details"]], ["call25", "put25"])
        self.assertIn("当日 RR25 水平可计算", rows[3][3]["reason"])
        self.assertEqual(rows[3][3]["details"][0]["as_of"], rows[2][0])
        self.assertEqual(out["facts"]["缺失日"], 3)
        self.assertEqual(out["facts"]["未定级日"], 2)
        self.assertEqual(out["facts"]["缺失段数"], 1)
        self.assertEqual(out["facts"]["最近一次恢复日"], "2026-12-17")
        self.assertEqual(out["summary"].count("0.366"), 1)
        self.assertEqual(out["summary"].count("0.477"), 1)
        self.assertIn("未覆盖之后", out["limitations"][0])
        self.assertEqual(rows[-1], [DATE, .009, 1, {}])
        self.assertTrue(h.validate_history_result(self.report, AROUND, out))

    def test_cannot_swap_dates_sides_or_thresholds(self):
        out = h.history_stats(self.report, AROUND)
        for key, value in [("span", .366), ("node", "put25"), ("limit", .55), ("as_of", DATE)]:
            forged = deepcopy(out)
            forged["daily"][2][3]["details"][0][key] = value
            self.assertFalse(h.validate_history_result(self.report, AROUND, forged))
        out["limitations"].clear()
        self.assertFalse(h.validate_history_result(self.report, AROUND, out))

    def test_outside_frozen_archive_is_not_a_missing_quote(self):
        with patch.object(h, "_frozen_refs", return_value={self.dates[-2]: "frozen"}):
            with self.assertRaisesRegex(ValueError, "历史快照范围"):
                h.history_stats(self.report, AROUND)
        self.assertFalse(self.read)

    def test_remaining_four_indicators_and_ungraded_values(self):
        for metric, label in (("iv_deviation", "IV 历史偏离"), ("term_spread", "期限结构"),
                              ("curvature", "局部曲率"), ("concentration", "Gamma/Vega 截面集中度")):
            with self.subTest(metric=metric):
                params = h.history_plan(f"最近六个交易日{label}为什么未参评？", "", [], self.report)
                self.assertEqual(params, DIAG | {"window": "recent", "count": 6, "metrics": [metric]})
                report = self.report | {"features": {metric: {"level": 0, "value": .013}}}
                out = h.history_stats(report, params)
                self.assertEqual(out["daily"][-1], [DATE, .013, 0, {}])
                self.assertEqual(out["daily_columns"], ["day", metric, metric + "_level", "gap"])
                missing = 5 if metric in ("iv_deviation", "curvature") else 0
                self.assertEqual(out["facts"]["缺失日"], missing)
                self.assertEqual(out["facts"]["未定级日"], 5 - missing)
                self.assertTrue(h.validate_history_result(report, params, out))


class ArchiveTest(unittest.TestCase):
    def test_december_archive_if_available(self):
        ref = "05042739b87d2e992ece73d8b3dc2551b6e09203931196b0ddc8af3d3307fd51"
        path = data_root() / "reports" / ref / "report.json"
        if not path.exists():
            self.skipTest("本环境未附带 12 月 18 日参考报告。")
        report = json.loads(path.read_bytes())
        result = h.history_stats(report, AROUND)
        self.assertTrue(h.validate_history_result(report, AROUND, result))
        self.assertEqual(result["facts"]["缺失日期"], "2026-12-17、2026-12-18")
        self.assertEqual(result["facts"]["有效日"], 4)
        self.assertEqual(result["summary"].count("0.366"), 1)
        self.assertEqual(result["summary"].count("0.477"), 1)
        self.assertIn("2026-12-18", result["summary"])
        self.assertNotIn("2026-12-21", result["summary"])
