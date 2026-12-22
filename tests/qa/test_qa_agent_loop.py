"""问答规划在原问题、证据和预算内运行，测试模型、MCP 均为受控替身。"""
import json
import unittest
from copy import deepcopy
from time import monotonic
from unittest.mock import AsyncMock, patch

from riskapp.integrations.models import client as models
from riskapp.qa.planning import agent_loop as qa_loop
from riskapp.qa.records import timeline as qa_timeline
from riskapp.qa import orchestrator as report_qa
from riskapp.integrations.mcp.qa_tools import HISTORY, SCENARIO, QAError
from riskapp.qa.planning.scope import proposal
from tools.support.qa_records import _MODEL, reply
from tests.qa.test_retrieval import sample
from tests.qa.test_qa_dependencies import _sample
from tools.support.qa_plans import HIST, QUESTIONS, RANK

READ = {"evidence": ["positions"]}
ANSWER = [{"id": "history", "t": "截面集中度预警共 7 天。"}]
STATS = dict(title="截面集中度", source="原报告市场", summary="截面集中度预警共 7 天。", facts={"日数": 7})
RANK_ASK = "全仓绝对 Gamma 贡献前两笔各减半，试算净Gamma的变化。"


class LoopTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.report = sample() | _sample()
        for name in ("rr25_change", "iv_deviation", "term_spread"):
            self.report["features"][name] = {"level": 0}
        self.report["portfolio"].update(id="P05", gamma=4, vega=8)
        self.baseline = deepcopy(self.report)
        self.enterContext(patch.object(report_qa, "_report", return_value=self.report))
        self.enterContext(patch.object(report_qa, "_binding", return_value=(_MODEL, "offline-v1")))
        self.model = self.enterContext(patch.object(models, "_complete", new_callable=AsyncMock))
        self.mcp = self.enterContext(patch("riskapp.qa.analysis.GatewayClient.call_qa", new_callable=AsyncMock))
        self.mcp.return_value = STATS
        self.enterContext(patch("riskapp.qa.analysis.validate_history_result", return_value=True))

    async def ask(self, q, *outputs):
        self.model.reset_mock()
        self.model.side_effect = [reply(t) if not isinstance(t, Exception) else t for t in outputs]
        self.mcp.reset_mock()
        self.events = []
        token = qa_timeline.begin(monotonic(), self.events)
        try:
            result = await report_qa.answer({"trace_id": "t", "_qa_request_id": "req"}, q, "", [])
        finally:
            qa_timeline.end(token)
        self.assertLessEqual(len(result["usage"]["calls"]), 3)
        self.assertLessEqual(len(result["usage"].get("actions", [])), 3)
        self.assertEqual(len([e for e in self.events if e["code"] == "stop"]), 1)
        return result

    async def test_bound_concentration_after_new_evidence(self):
        out = await self.ask(QUESTIONS["link"], READ, HIST, ANSWER)
        self.assertEqual([c["stage"] for c in out["usage"]["calls"]], ["plan", "replan", "explain"])
        self.assertEqual(out["usage"]["actions"], ["read", "history"])
        self.assertIn("重合", out["answer"])
        self.assertIn("7 天", out["answer"])
        self.assertEqual(self.mcp.await_count, 1)
        self.assertEqual(self.mcp.await_args.args, (HISTORY,))
        args = self.mcp.await_args.kwargs
        self.assertEqual(args["params"], dict(metrics=["concentration"], operation="alerts", period="sessions", count=20))
        self.assertEqual((args["trace_id"], args["request_id"], args["data_id"]), ("t","req",self.report["data_id"]))
        self.assertEqual(self.model.await_args_list[1].args[2]["可选指标"], {"Conc":"concentration"})
        self.assertEqual(self.report, self.baseline)
        self.assertTrue(any(e.get("depends_on") == [1] and e.get("reason") == "linked" for e in self.events))

    async def test_never_substitute_or_replan_twice(self):
        for response in (READ, HIST | {"metric": "Curve"}, HIST | {"count":500}, RANK, {"clarify":"metric"},
                         TimeoutError("sensitive")):
            with self.subTest(response=response):
                out = await self.ask(QUESTIONS["link"], READ, response)
                self.assertIn("重合", out["answer"])
                self.assertNotIn("sensitive", str(out))
                self.mcp.assert_not_awaited()
                self.assertEqual(self.model.await_count, 2)
        early = await self.ask(QUESTIONS["link"], HIST)
        self.assertEqual(early["usage"]["stop_reason"], "out_of_scope")
        self.mcp.assert_not_awaited()

    async def test_cumulative_actions_use_budget_reason(self):
        used = report_qa.new_usage()
        used["actions"] = ["read", "local"]
        with patch.object(report_qa, "new_usage", return_value=used):
            out = await self.ask(RANK_ASK, RANK)
        self.assertEqual(out["usage"]["stop_reason"], "budget")
        self.assertEqual(out["usage"]["actions"], ["read", "local"])
        self.mcp.assert_not_awaited()

    async def test_adjust_scope_and_stop_always_agree(self):
        for bad in ({"period":"months"}, {"count":5}, {"metrics":["alert_level"]},
                    {"min_level":3}, {"relation":"joint"}):
            for reply_plan in (HIST | bad, HIST | {"history":HIST["history"] | bad}):
                out = await self.ask(QUESTIONS["link"], READ, reply_plan)
                self.mcp.assert_not_awaited()
                self.assertEqual(out["usage"]["stop_reason"], "out_of_scope")
                self.assertEqual(out["usage"]["calls"][-1]["validation"], "rejected")
                self.assertEqual([e["reason"] for e in self.events if e["code"] in ("adjust", "stop")],
                                 ["out_of_scope", "out_of_scope"])
        for item, reason in ((HIST | {"metric":"Curve"}, "out_of_scope"), (READ, "duplicate"),
                             ({"clarify":"metric"}, "ambiguous"), ({"clarify":"metric", **READ}, "out_of_scope"),
                             ([], "out_of_scope"), (TimeoutError("private"), "tool_failed")):
            out = await self.ask(QUESTIONS["link"], READ, item)
            self.assertEqual(out["usage"]["stop_reason"], reason)
            self.assertEqual([e["reason"] for e in self.events if e["code"] in ("adjust", "stop")], [reason]*2)
            if reason != "tool_failed":
                self.assertEqual(out["usage"]["calls"][-1]["validation"],
                                 "passed" if reason == "ambiguous" else "rejected")
            self.mcp.assert_not_awaited()

    async def test_no_record_before_infer_does_not_touch_previous_call(self):
        from types import SimpleNamespace
        from riskapp.qa.analysis import resolve_subject
        for calls in ([], [{"stage":"plan", "validation":"passed"}]):
            for invalid in (None, {"metric":"concentration","reads":[]},
                            {"metric":"concentration","reads":[], "plan":None}):
                usage = report_qa.new_usage() | {"display":[], "calls":deepcopy(calls)}
                infer = AsyncMock(return_value="{}")
                if invalid is None:
                    infer.side_effect = ValueError("early failure")
                with patch("riskapp.qa.evidence.retrieval.selection", return_value=invalid):
                    revision, summary, _ = await resolve_subject({}, self.report, QUESTIONS["link"], {"params":{}},
                                                                 usage, infer, SimpleNamespace(planning=""))
                self.assertIsNone(revision)
                self.assertIn("重合", summary)
                self.assertEqual(usage["calls"], calls)
                self.assertEqual(usage["stop_reason"], "tool_failed" if invalid is None else "out_of_scope")

    async def test_repeat_at_final_stops_and_retains_verified_part(self):
        out = await self.ask(QUESTIONS["link"], READ, HIST, HIST)
        self.assertEqual(out["usage"]["stop_reason"], "duplicate")
        self.assertEqual(self.mcp.await_count, 1)
        self.assertIn("7 天", out["answer"])
        self.assertEqual(len(out["usage"]["calls"]), 3)

    async def test_tool_denied_keeps_first_evidence(self):
        self.mcp.side_effect = QAError("denied")
        out = await self.ask(QUESTIONS["link"], READ, HIST)
        self.assertEqual(out["usage"]["outcome"], "partial")
        self.assertIn("区域重合", out["answer"])
        self.assertIn("未授权", str(out["usage"]["display"]))
        self.assertEqual(self.model.await_count, 2)
        self.assertNotIn("7 天", out["answer"])

    async def test_tie_and_missing_scope_never_expand(self):
        self.report["portfolio"]["impact"]["complete"] = False
        out = await self.ask(QUESTIONS["link"], READ)
        self.assertEqual(out["usage"]["stop_reason"], "no_evidence")
        self.mcp.assert_not_awaited()
        with patch("riskapp.qa.planning.dependencies.association_evidence", return_value={
                "leaders":["curvature", "concentration"],"counts":{"curvature":2,"concentration":2},
                "summary":"两项各命中两笔。","title":"明细", "source":"原持仓"}):
            out = await self.ask(QUESTIONS["link"], READ)
            self.assertIn("并列", out["answer"])
            self.mcp.assert_not_awaited()

    async def test_optional_local_and_strict_dependency(self):
        self.assertIsNotNone(proposal(json.dumps(RANK), {"local":{}, "rank":{}, "scenario":{}}))
        for invalid in (RANK | {"operations":["scenario","rank"]}, {"operations":["rank"]},
                        RANK | {"operations":["scenario"]}, RANK | {"operations":["rank","scenario","rank"]},
                        RANK | {"scenario":RANK["scenario"] | {"explicit_scenarios":["S02"]}}):
            out = await self.ask(RANK_ASK, invalid)
            self.assertIn(out["usage"]["stop_reason"], ("duplicate","out_of_scope"))
            self.mcp.assert_not_awaited()
        out = await self.ask(RANK_ASK, RANK | {"operations":["local","rank","scenario"],"evidence":["source"]})
        self.assertEqual(out["usage"]["stop_reason"], "budget")
        self.mcp.assert_not_awaited()

    async def test_explicit_exclusions_and_no_scope_substitution(self):
        self.assertIn("history", qa_loop.exclusions("只看今天的持仓，不查历史"))
        self.assertNotIn("scenario", qa_loop.exclusions("把两笔分别减半"))
        out = await self.ask("只看今天持仓，不要查历史。", HIST)
        self.assertIn(out["usage"]["stop_reason"], ("out_of_scope", "ambiguous"))
        self.mcp.assert_not_awaited()
        out = await self.ask("全仓绝对Gamma贡献前两笔，不要试算。", RANK)
        self.mcp.assert_not_awaited()
        self.assertNotIn("scenario", out["usage"].get("actions", []))

    async def test_known_dependency_does_not_replan_or_write(self):
        for q in (RANK_ASK, QUESTIONS["rank"]):
            with patch("riskapp.qa.analysis.scenario_result_issue", return_value=None):
                self.mcp.return_value = {"title": "试算", "source":"原持仓", "summary":"净 Vega", "facts":{},
                    "tables":[{"title":"变化","columns":["假设","净 Gamma"],"rows":[["前",4],["后",3]]}]}
                out = await self.ask(q, RANK, [{"id":"scenario","t":"已执行调仓。"}])
                self.assertEqual(self.model.await_count, 2)
                self.assertEqual(self.mcp.await_args.args, (SCENARIO,))
                self.assertEqual(self.mcp.await_args.kwargs["params"]["quantities"], [[40,-50,30,0]])
                self.assertEqual(out["usage"]["actions"], ["rank", "scenario"])
                self.assertIn("净 Gamma", out["answer"])
                self.assertNotIn("已执行", out["answer"])
                self.assertEqual(out["usage"]["outcome"], "fallback")
                self.assertEqual(self.report, self.baseline)

    async def test_explicit_subject_then_optional_related_detail(self):
        out = await self.ask(QUESTIONS["named"], HIST, ANSWER)
        self.assertEqual(out["usage"]["actions"], ["history"])
        q = QUESTIONS["named"] + "请结合今天报告里的类似案例说明。"
        out = await self.ask(q, HIST, {"evidence":["cases"]}, ANSWER)
        self.assertEqual(out["usage"]["actions"], ["history","read"])
        self.assertEqual(self.model.await_count, 3)
        self.assertEqual(self.mcp.await_count, 1)
        self.assertEqual(self.model.await_args_list[2].args[2]["证据卡"]["K1"]["values"]["as_of"], "2026-12-17")
        self.assertTrue(any(e.get("reason") == "supplement" for e in self.events))

    async def test_filter_and_exclusion_precede_inferred_subject(self):
        linked = QUESTIONS["link"]
        out = await self.ask(linked + "不要用综合预警。", READ, HIST, ANSWER)
        self.assertEqual(out["usage"]["analysis"]["history"]["metrics"], ["concentration"])
        for q in (linked + "排除截面集中度。", linked + "另外，全部持仓减半后的净 Gamma 呢？",
                  linked.replace("我的持仓", "我的认购持仓"), linked.replace("我的", "我的空头"),
                  linked.replace("我的", "P01的"), linked + "还要看过去30个交易日。"):
            with self.subTest(question=q):
                out = await self.ask(q)
                self.assertEqual(out["usage"]["outcome"], "clarification")
                self.mcp.assert_not_awaited()
                self.model.assert_not_awaited()

    async def test_excluded_sources_filtered_before_prompt(self):
        q = "不要查询持仓、不要看案例，只解释局部曲率。"
        await self.ask(q, [{"id":"Curve","t":"局部曲率按相邻报价核对。"}])
        payload = self.model.await_args.args[2]
        self.assertFalse(any(k.startswith(("P","K","L","M")) for k in payload["证据卡"]))
        self.assertNotIn("模拟持仓", payload["评级摘要"])
        self.assertEqual(list(payload["可查目录"]["报告明细"]), ["Curve"])
        for suffix in ("仅统计这一项。","不要查询持仓。"):
            extra = HIST | {"evidence":["cases","positions","RR","Curve"]}
            out = await self.ask(QUESTIONS["named"]+suffix, extra)
            self.assertEqual(out["usage"]["stop_reason"], "out_of_scope")
            self.mcp.assert_not_awaited()

    async def test_budget_guard_is_independent_of_prompt(self):
        usage = {"calls":[{"stage":"plan"},{"stage":"replan"},{"stage":"explain"}]}
        with self.assertRaises(report_qa.QAModelError):
            await report_qa._complete_bound(_MODEL,None,"",{},planning=False,usage=usage)
        self.model.assert_not_awaited()
        self.assertEqual(usage["stop_reason"], "budget")
        for path in (["read","rank","scenario","history"], ["history","history"]):
            usage = {"calls":[]}
            for k in path[:-1]:
                qa_loop.begin(usage, k)
            with self.assertRaises(ValueError):
                qa_loop.begin(usage, path[-1])
