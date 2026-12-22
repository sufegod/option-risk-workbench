"""第二阶段计算范围、模型绑定、口径和隔离回归。"""
import json
import unittest
from copy import deepcopy
from datetime import date, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from riskapp.qa.calculations import history as qa_history
from riskapp.qa.calculations import scenario as qa_scenario
from riskapp.analysis.market_risk import assessment as quant
from riskapp.qa import orchestrator as report_qa
from riskapp.integrations.mcp.qa_tools import QAError
from riskapp.qa.analysis import _denies_coverage, _Result, _values, candidates
from riskapp.qa.calculations.local import local_compute, local_plan
from riskapp.qa.planning.scope import history_issue, proposal, scenario_issue
from tools.support.qa_positions import _HISTORY, _JOINT, _SHARE, fixture

_ADJUST = {"dimension": "unspecified", "requested_count": None, "explicit_levels": [],
           "explicit_scenarios": [], "portfolio_mode": "adjust"}
_SIM = {"source": "simulated", "as_of": "2026-11-13", "data_id": "sim", "portfolio": {"id": "P02", "positions": []},
        "simulation": {"scenario": "S02", "strength": "medium", "portfolio": "P02"}}


class CalculationTests(unittest.TestCase):
    def setUp(self):
        self.report = fixture()

    def run_local(self, q):
        plan = local_plan(q, "", [], self.report)
        return _Result.model_validate(local_compute(self.report, plan))

    def test_gross(self):
        before = deepcopy(self.report)
        out = self.run_local(_SHARE)
        self.assertEqual(out.formulas, ["219,500 ÷ 226,600 ≈ 96.87%"])
        self.assertEqual([r[-1] for r in out.tables[0].rows], out.charts[0].values)
        self.assertEqual(sum(out.charts[0].values), 219500)
        self.assertEqual(self.report, before)

    def test_difference_order_and_units(self):
        self.assertIn("31,400", self.run_local("全仓净 Vega 合计多少").summary)
        self.assertIn("-97,600", self.run_local("1月的 Vega 合计多少？").summary)
        for month, result in [("1月减3月", "+2.90"), ("3月减1月", "-2.90")]:
            out = self.run_local("认购 10012949 和 10012167 的 IV 差多少？按" + month)
            self.assertIn(result + " 个百分点", out.summary)
            self.assertIn("行权价不同", out.limitations[0])
        self.assertIn("14.70%", self.run_local("10012949 IV 转成百分数").summary)
        self.assertIn("clarify", local_plan("1月的 Vega 和 Delta 合计多少", "", [], self.report))
        self.assertIn("clarify", local_plan("1月净 Vega 占全仓多少？", "", [], self.report))

    def test_no_partial_denominator(self):
        with self.assertRaisesRegex(ValueError, "匹配"):
            self.run_local("2月和3月绝对Vega占比多少")
        legs = self.report["portfolio"]["positions"]
        for leg in legs:
            leg["vega"] = 0
        with self.assertRaisesRegex(ValueError, "为零"):
            self.run_local(_SHARE)
        for value in (None, float("inf"), "12"):
            legs[0]["vega"] = value
            with self.assertRaisesRegex(ValueError, "缺失"):
                self.run_local(_SHARE)

    def test_no_local_substitution(self):
        for q in ["如果 1 月空头减半，绝对 Vega 占比多少？", _HISTORY, "最近 20 个交易日 RR25 日变化走势"]:
            self.assertNotIn("local", candidates(q, "", [], self.report))
        for q in ["今天的预警主因是什么？", "1月和3月都承压了吗？", "RR25 和期限结构分别反映什么？"]:
            self.assertFalse(candidates(q, "", [], self.report))

    def test_hypotheses_never_use_original_values(self):
        plans = candidates("若把1月持仓缩小一半，净Vega合计是多少", "", [], self.report)
        self.assertEqual(list(plans), ["scenario"])
        self.assertEqual(plans["scenario"]["quantities"][0], [10, 10, -10, -10, 10, 10])
        plans = candidates("如果近端IV上升一个百分点，期限利差在过去一年排第几？", "", [], self.report)
        self.assertTrue(plans and all("clarify" in plan for plan in plans.values()))

    def test_plan_shape_and_whitelist(self):
        for obj in ({"operations": ["history"]}, {"operations": ["history"], "history": None},
                    {"operations": ["history"], "history": dict(_JOINT, params={})},
                    {"operations": ["history"], "history": dict(_JOINT, outputs=["dates", "dates"])},
                    {"operations": ["history"], "history": _JOINT, "scenario": _ADJUST},
                    {"operations": ["history", "history"], "history": _JOINT},
                    {"operations": ["history"], "history": dict(_JOINT, relation="other")}):
            self.assertIsNone(proposal(json.dumps(obj), {"history": {}}))
        for change in ({"requested_count": True}, {"explicit_scenarios": ["S09"]}, {"quantities": [22]}):
            self.assertIsNone(proposal(json.dumps({"operations": ["scenario"], "scenario": _ADJUST | change}),
                                       {"scenario": {}}))

    def test_short_list_preserves_units_from_verified_rows(self):
        params = candidates(_HISTORY, "", [], self.report)["history"]
        rows = [["2026-02-02", .01, 2, 2], ["2026-03-09", -.01, 1, 2], ["2026-11-27", .02, 3, 1]]
        summary = qa_history._summarize(self.report, params, rows[0][0], rows, [], 0)
        values = _values("history", params, _Result.model_validate(summary))
        self.assertIn("2026-11-27 RR25 日变化 3 级、期限结构 1 级", values["命中明细"])

    def test_requested_items_are_independent_of_proposed_arguments(self):
        demands = {}
        plan = candidates("不导入持仓，比较 S02 三种冲击强度", "", [], _SIM, demands=demands)["scenario"]
        asked = demands["scenario"]
        for change in ({"scenarios": plan["scenarios"][1:]},
                       {"scenarios": [plan["scenarios"][1], *plan["scenarios"][1:]]},
                       {"scenarios": [dict(s, scenario="S03") for s in plan["scenarios"]]},
                       {"without_portfolio": False}):
            self.assertTrue(scenario_issue(asked, asked, plan | change))
        plan = candidates(_HISTORY, "", [], self.report, demands=demands)["history"]
        for change in ({"metrics": ["term_spread"]}, {"period": "sessions"}, {"count": 3}):
            self.assertTrue(history_issue(demands["history"], _JOINT, plan | change))


class AgentTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.report = fixture()
        self.steps = []
        self.task = {"trace_id": "t", "_qa_request_id": str(uuid4()), "_qa_progress": self.steps.append}
        self.selection = {"provider": "test", "model": "original", "reasoning_effort": "medium"}
        self.enterContext(patch.object(report_qa, "_report", return_value=self.report))
        self.enterContext(patch.object(report_qa, "_binding", return_value=(self.selection, "actual")))
        self.complete = self.enterContext(patch("riskapp.integrations.models.client._complete", new_callable=AsyncMock))
        self.call = self.enterContext(patch("riskapp.integrations.mcp.client.GatewayClient.call_qa", new_callable=AsyncMock))

    def model(self, obj, actual="actual"):
        return SimpleNamespace(**self.selection, actual_model=actual, actual_effort="medium",
                               total_tokens=15, latency_ms=20, text=json.dumps(obj, ensure_ascii=False))

    async def ask(self, question):
        return await report_qa.answer(self.task, question, "", [])

    async def test_local_flow(self):
        self.complete.side_effect = [self.model({"operations": ["local"]}),
                                     self.model([{"id": "local", "dir": "未知", "t": "两月合计占 96.87%。"}])]
        out = await self.ask(_SHARE)
        self.assertEqual(out["answer"], "两月合计占 96.87%。")
        usage = out["usage"]
        self.assertEqual(usage["total_tokens"], 30)
        self.assertIsNone(usage["input_tokens"])
        self.assertEqual(len(usage["display"]), 1)
        self.assertEqual(usage["events"][0]["operation"], "local")
        self.call.assert_not_awaited()
        self.assertEqual([c.kwargs["planning"] for c in self.complete.await_args_list], [True, False])
        self.assertNotIn(self.task["_qa_request_id"], str(self.complete.await_args_list))
        self.assertNotIn("rows", str(self.complete.await_args_list))

    async def test_invalid_plan_or_model(self):
        for choice, actual in [({"operations": ["history"], "params": {}}, "actual"),
                               ({"operations": ["history"], "history": _JOINT}, "other"),
                               ({"operations": ["risk__assess_market"]}, "actual")]:
            self.complete.return_value = self.model(choice, actual)
            result = await self.ask(_HISTORY)
            self.assertTrue(result["detail"])
            self.call.assert_not_awaited()

    async def test_history_day_units(self):
        question = "过去一年有多少次类似的 RR25 下跌？"
        self.report.update(rule_version=quant.RULE_VERSION, features={"rr25_change": {"value": -.0383089592}})
        params = candidates(question, "", [], self.report)["history"]
        days = [(date(2026, 1, 1) + timedelta(days=i)).isoformat() for i in range(141)]
        daily = [[day, -.04 if i == 5 else 0., 1] for i, day in enumerate(days)]
        self.enterContext(patch.object(qa_history, "_window", return_value=(days, 0, len(days), days[0], False)))
        self.call.return_value = qa_history._summarize(self.report, params, days[0], daily, [], 0)
        self.call.return_value.update(daily=daily, daily_columns=["day", "rr25_change", "rr25_change_level"], warmup_days=0)
        self.complete.side_effect = [
            self.model({"operations": ["history"], "history": {"relation": "single", "outputs": ["count"]}}),
            self.model([{"id": "history", "dir": "未知", "t": "此前 141 天有效，本次下跌约 3.83 个百分点。"}])]
        out = await self.ask(question)
        self.assertIn("此前 141 天有效", out["answer"])
        self.assertEqual(out["usage"]["qa"]["replaced"], 0)
        self.assertNotIn("daily", str(out["usage"]["display"]))
        context = self.complete.await_args_list[0].args[2]
        self.assertEqual(context["候选"], ["history"])
        self.assertNotIn("rr25_change", str(context))

    async def test_overlay_only_does_not_reissue_last_calculation(self):
        history = []
        for q in ["1 月两份空头各减半呢？", "3 月也减半呢？"]:
            plans = candidates(q, "", history, self.report)
            history.append({"question": q, "status": "answered", "usage": {"analysis": plans}})
        out = await report_qa.answer(self.task, "再叠加真实日自定义 IV 冲击，上升 2 个百分点呢？", "", history)
        self.assertIn("无法叠加", out["answer"])
        self.assertIn("上一轮", out["answer"])
        self.complete.assert_not_awaited()
        self.call.assert_not_awaited()

    async def test_tool_failure_no_guess(self):
        self.complete.return_value = self.model({"operations": ["history"], "history": _JOINT})
        self.call.side_effect = QAError("denied")
        result = await self.ask(_HISTORY)
        self.assertIn("未授权", result["detail"])
        self.assertEqual(result["usage"]["analysis"], {})
        self.assertEqual(self.call.await_args.kwargs["data_id"], "bound")
        self.assertEqual(self.call.await_args.kwargs["request_id"], self.task["_qa_request_id"])
        self.assertEqual(self.call.await_count, 1)
        self.assertEqual(self.complete.await_count, 1)

    async def test_mixed_capabilities(self):
        self.complete.side_effect = [self.model({"operations": ["history", "scenario"], "history": _JOINT,
                                                 "scenario": _ADJUST}),
                                     self.model([{"id": "scenario", "dir": "未知", "t": "净 Vega 为 +80,200。"}])]
        original = self.report["portfolio"]
        original.update(vega=31400, gamma=0, delta=0)
        changed = deepcopy(original)
        for leg in changed["positions"][2:4]:
            leg["quantity"] //= 2
            leg["vega"] /= 2
        changed["vega"] = 80200
        trial = qa_scenario._real_result(self.report, {"原持仓": original, "1 月减半": changed}, qa_scenario._Plan())
        self.call.side_effect = [QAError("timeout"), trial]
        result = await self.ask(_HISTORY + "另外，1月空头减半呢？")
        self.assertEqual(result["answer"], trial["summary"])
        self.assertIn("+80,200", result["answer"])
        self.assertIn("超时", result["usage"]["display"][0]["limitations"][0])
        self.assertEqual(list(result["usage"]["analysis"]), ["scenario"])
        self.assertEqual(self.complete.await_count, 1)

    async def test_revoked_history_does_not_block_local(self):
        self.complete.return_value = self.model({"operations": ["history", "local"], "history": _JOINT})
        self.call.side_effect = QAError("denied")
        for q in (_HISTORY + "另外，" + _SHARE, _SHARE + _HISTORY):
            out = await self.ask(q)
            self.assertIn("96.87%", out["answer"])
            self.assertIn("未授权", out["usage"]["display"][0]["limitations"][0])
            self.assertEqual(list(out["usage"]["analysis"]), ["local"])
        self.assertEqual(self.complete.await_count, 2)

    async def test_cannot_change_portfolio(self):
        out = await self.ask("请把1月两份空头各减至10张并保存。")
        self.assertIn("只读", out["answer"])
        self.complete.assert_not_awaited()
        self.call.assert_not_awaited()

    async def test_known_and_inferred_relations(self):
        self.complete.return_value = self.model({"operations": ["history"], "history": dict(_JOINT, relation="separate")})
        self.call.side_effect = QAError("denied")
        unclear = await self.ask("过去一年 RR25 和期限结构预警几天？")
        self.assertIn("请确认", unclear["answer"])
        self.call.assert_not_awaited()
        explicit = await self.ask(_HISTORY)
        self.assertIn("未授权", explicit["detail"])
        self.assertEqual(self.call.await_count, 1)
        limit = await self.ask("过去一年 RR25 和期限结构各自预警几天？")
        self.assertIn("分", limit["answer"])
        self.assertEqual(self.call.await_count, 1)
        self.assertEqual(self.complete.await_count, 2)

    async def test_unverified_history_suppressed_local_preserved(self):
        self.complete.return_value = self.model({"operations": ["history", "local"], "history": _JOINT})
        self.call.return_value = {"title": "汇总", "summary": "声称命中 4 日", "source": "测试"}
        out = await self.ask(_HISTORY + "另外，" + _SHARE)
        self.assertIn("96.87%", out["answer"])
        self.assertNotIn("声称", str(out))
        self.assertEqual([e["status"] for e in out["usage"]["events"]], ["incomplete", "ok"])
        self.assertEqual(list(out["usage"]["analysis"]), ["local"])
        self.assertEqual(self.complete.await_count, 1)

    async def test_two_requested_not_three_and_no_retry_on_missing(self):
        self.report.update(_SIM)
        suggestion = dict(_ADJUST, dimension="strength", requested_count=3, portfolio_mode="without",
                          explicit_scenarios=["S02"], explicit_levels=["light", "medium", "strong"])
        self.complete.return_value = self.model({"operations": ["scenario"], "scenario": suggestion})
        self.call.return_value = {"records": [{"scenario": "S02", "strength": s} for s in ["medium", "strong"]],
                                  "tables": [], "charts": []}
        out = await self.ask("不导入持仓，只比较 S02 的轻度与重度")
        actual = self.call.await_args.kwargs["params"]
        self.assertEqual([s["strength"] for s in actual["scenarios"]], ["light", "strong"])
        self.assertTrue(actual["without_portfolio"])
        self.assertIn("S02 轻度", out["detail"])
        self.assertNotIn("市场数据", out["detail"])
        self.assertEqual(out["usage"]["display"], [])
        self.assertEqual(out["usage"]["analysis"], {})
        self.assertEqual((self.complete.await_count, self.call.await_count), (1, 1))

    def test_missing_claim_guard(self):
        p = candidates("不导入持仓，对比S02三档", "", [], _SIM)
        self.assertTrue(_denies_coverage("缺少第三种冲击强度的试算数据。", p, _SIM))
        self.assertTrue(_denies_coverage("轻度的试算结果缺失。", p, _SIM))
        self.assertFalse(_denies_coverage("无持仓，只展示市场等级。", p, _SIM))
