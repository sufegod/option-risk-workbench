"""综合执行器对模型的选择和补充计算分别限权，使用受控响应，不访问模型账户。"""
import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from riskapp.agent import planning as loop
from riskapp.analysis.market_risk import diagnostics
from riskapp.integrations.models import client as models
from riskapp.agent import skill_loader as catalog
from riskapp.agent.executor import ExecutionError, execute_task
from riskapp.runtime.records.tracing import TraceStore
from tools.support.agent_fakes import FixedGateway, fixed_planner

A, B = loop.GAMMA, loop.CURVE
BOTH = "落在预警区域的持仓，主要集中在哪两笔？这处下凹主要是谁变了？"
PRIORITY = "今天应该优先核查什么？"


class Archive(FixedGateway):
    def __init__(self, level=2):
        super().__init__(level, risk_override={"features":{
            "concentration":{"level":level,"direction":"high"},
            "curvature":{"level":level,"direction":"dip"}},
            "triggers":["concentration","curvature"] if level else []})

    async def call(self, req):
        res = await super().call(req)
        if req.tool == catalog.REPORT:
            doc = res.payload["report"]
            if "supplemental" in doc["analysis"]:
                doc["supplemental"] = doc["analysis"].pop("supplemental")
        return res


class Loop(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = TraceStore(self.root/"tasks.sqlite3")
        self.specs = catalog.load_catalog()
        self.info = {k:dict(available=True, eligible=True, reason="") for k in [A,B]}
        self.enterContext(patch.object(diagnostics,"availability",return_value=self.info))
        self.compute = self.enterContext(patch.object(diagnostics,"compute",
            side_effect=lambda k,r: dict(summary="已核对"+k, facts={"key":k})))
        self.gateway = Archive()
        self.counter = 0

    async def trial(self, goal, proposals=(), *, pick=None, focus=None, corrupt=False):
        self.counter += 1
        self.gateway.calls.clear()
        self.compute.reset_mock()
        self.selector = AsyncMock(side_effect=AssertionError("不应单独识别意图"))
        self.calls = []
        self.evidence = {}
        def reply(data):
            return SimpleNamespace(text=json.dumps(data), total_tokens=9, latency_ms=1, model="example")
        async def plan(p, **kw):
            self.calls.append("plan")
            self.instructions = kw["skills"]
            obj = json.loads((await fixed_planner()(p,**kw)).text)
            if corrupt:
                obj["steps"][0]["arguments"]["data_id"]="foreign"
            return reply({**obj,"skills":focus or ["comprehensive"],"analyses":list(proposals)})
        async def choose(p, **kw):
            self.calls.append("choose")
            self.assertEqual({x["id"] for x in kw["candidates"]},{A,B})
            if isinstance(pick,BaseException):
                raise pick
            return reply(pick)
        async def narrate(p, **kw):
            self.calls.append("report")
            self.evidence = kw["evidence"]
            return reply("解读")
        self.capture = {}
        result = await execute_task(trace_id=f"m40-demo-{self.counter}", data_id="locked", source="real",
              as_of="2026-12-18", goal=goal, store=self.store, provider="fixture", gateway=self.gateway,
              planner=plan, narrator=narrate, selector=self.selector, supplement_selector=choose,
              capture_rules=lambda tid,d:self.capture.update(d))
        self.selector.assert_not_called()
        state = result["result"]
        self.assertEqual([c["tool"] for c in self.gateway.calls],
            [catalog.MARKET,catalog.RISK]+([catalog.CASE] if self.gateway.level else [])+[catalog.REPORT])
        self.assertEqual(state["risk"]["alert_level"],self.gateway.level)
        self.assertEqual(list(self.capture), state["skills"])
        self.assertNotIn("### 05",json.dumps(state,ensure_ascii=False))
        self.assertEqual(state.get("supplemental"),state["report"].get("supplemental"))
        self.state = state
        return state.get("supplemental",{}).get("items",[])

    async def test_two_named_tasks_de_duplicate_and_preserve_order(self):
        rows = await self.trial(BOTH,[B,B,A,A],focus=["surface","portfolio"])
        self.assertEqual([(r["id"],r["source"]) for r in rows],[(A,"user"),(B,"user")])
        self.assertEqual(self.calls,["plan","report"])
        self.assertEqual(self.compute.call_count,2)
        self.assertEqual(len(self.evidence["补充核查"]),2)
        self.assertEqual(self.state["report"]["analysis"]["tokens"],18)
        self.assertEqual(len(set(self.state["skills"])),len(self.state["skills"]))

    async def test_priority_after_risk_only_once(self):
        items = await self.trial(PRIORITY,pick={"id":A,"basis":"position_overlap"})
        self.assertEqual(self.calls,["plan","choose","report"])
        self.assertEqual([(x["id"],x["source"]) for x in items],[(A,"model")])
        self.assertEqual(self.state["report"]["analysis"]["tokens"],27)
        self.assertEqual(self.compute.call_count,1)
        self.assertEqual(self.state["model_calls"][1]["stage"],"补充选择")
        self.assertTrue({"greeks","portfolio"} <= self.capture.keys())

    async def test_no_third_call_on_preference_single_candidate_or_blank(self):
        for goal, requested, answer in [("",[],[]),("",[A,B],[A]),(PRIORITY,[B,A],[B])]:
            rows = await self.trial(goal,requested)
            self.assertEqual([r["id"] for r in rows],answer)
            self.assertEqual(self.calls,["plan","report"])
        self.info[B]["eligible"]=False
        rows = await self.trial(PRIORITY)
        self.assertEqual([(r["id"],r["source"]) for r in rows],[(A,"conditional")])
        self.assertEqual(self.calls,["plan","report"])

    async def test_unsupported_or_failing_choice_cannot_invoke(self):
        for bad in ({"id":None,"basis":"sufficient"}, {"id":A,"basis":"quote_change"},
                    {"id":"case__search_cases","basis":"quote_change"}, [A,B],
                    {"id":B,"basis":"quote_change","arguments":{"data_id":"foreign"}}, TimeoutError()):
            self.assertEqual(await self.trial(PRIORITY,pick=bad),[])
            self.assertEqual(self.calls,["plan","choose","report"])
            self.assertFalse(self.compute.called)
        self.assertIsNone(self.state["report"]["analysis"]["tokens"])

    async def test_goals_restrict_optional_scope_not_formal_tasks(self):
        for goal in ("只要告诉我综合预警几级","只看 RR25","不要分析持仓","只查历史案例"):
            self.assertFalse(await self.trial(goal,[A,B]))
            self.assertEqual(self.calls,["plan","report"])
        rows = await self.trial("只看曲率的跨日变化，不用查持仓前两笔",[A,B])
        self.assertEqual([r["id"] for r in rows],[B])

    async def test_clauses_preserve_other_goal_and_do_not_rank_vega_as_gamma(self):
        for goal in ("只看模拟持仓 Vega 贡献最大的两笔", "持仓情景损失最大的是哪笔", "组合 Delta 排名",
                     "Vega 持仓，贡献最大的两笔", "这次不用补算，主要风险有哪些"):
            self.assertEqual(await self.trial(goal, [A,B]), [], goal)
        for goal in ("只看曲率为什么变化，不补算持仓", "局部曲率，前后两日谁在变？",
                     "模拟持仓的 Vega 排名和曲率是如何变化的？"):
            values = await self.trial(goal, [A,B])
            self.assertEqual([(i["id"],i["source"]) for i in values],[(B,"user")],goal)
        self.assertIs(loop._choice("["*2000+"]"*2000,[A,B]),False)

    async def test_other_clause_keeps_the_named_position_ranking(self):
        for goal in ("先看下组合 Vega 敞口，另外落在预警区域的持仓主要集中在哪两笔？",
                     "先说明模拟盈亏。落在预警区域的持仓，主要集中在哪两笔？",
                     "落在预警区域的持仓，主要集中在哪两笔？另外说明 Vega 敞口。"):
            rows = await self.trial(goal, [B, A])
            self.assertEqual([(i["id"], i["source"]) for i in rows], [(A, "user")], goal)
            self.assertEqual(self.calls, ["plan", "report"])

    async def test_no_extra_only_blocks_automatic_selection(self):
        for goal in ("这处下凹主要是谁变了？其余不要额外补算。",
                     "不用额外补算，只查这处下凹的原因。", "先看持仓和曲率怎么变化，其余无需补算。"):
            rows = await self.trial(goal, [A, B])
            self.assertEqual([(i["id"], i["source"]) for i in rows], [(B, "user")], goal)
        for goal in ("先看一下今天的历史案例", "先查持仓 Vega 排名", "主要风险有哪些？其余不要额外补算。"):
            self.assertFalse(await self.trial(goal, [A, B]), goal)
            self.assertEqual(self.calls, ["plan", "report"])

    async def test_unexpected_selector_error_keeps_archive_and_allows_cancellation(self):
        for problem in (OSError("private-location"), RuntimeError("private-location")):
            self.assertEqual(await self.trial(PRIORITY, pick=problem), [])
            self.assertEqual(self.calls, ["plan", "choose", "report"])
            self.assertEqual(self.state["model_calls"][1]["status"], "failed")
            self.assertNotIn("private-location", str(self.state))
            self.assertFalse(self.compute.called)
        with self.assertRaises(asyncio.CancelledError):
            await self.trial(PRIORITY, pick=asyncio.CancelledError())
        self.assertEqual(self.calls, ["plan", "choose"])

    async def test_session_failure_preserves_single_completed_archive(self):
        def fail(*args):
            raise OSError("local-path")
        async def note(*args, **kw):
            return SimpleNamespace(text="解读", total_tokens=2)
        result=await execute_task(trace_id="m40-cache-failed", as_of="2026-12-18", source="real",
            data_id="locked",provider="fixture",gateway=self.gateway,store=self.store,planner=fixed_planner(),
            narrator=note,capture_rules=fail)
        self.assertEqual(result["status"],"completed")
        self.assertEqual(sum(c["tool"]==catalog.REPORT for c in self.gateway.calls),1)
        self.assertEqual(self.store.events("m40-cache-failed")[-1]["status"],"warning")

    async def test_registered_skill_changes_candidates_and_results(self):
        self.assertEqual(len(await self.trial(BOTH)),2)
        self.specs["portfolio"] = self.specs["portfolio"].model_copy(update=dict(analyses=[]))
        with patch("riskapp.agent.executor.load_catalog",return_value=self.specs):
            rows = await self.trial(BOTH,[A,B])
            self.assertEqual([r["id"] for r in rows],[B])
            self.assertNotIn(A, self.instructions)
            self.assertIn(B, self.instructions)
            self.assertEqual(self.compute.call_count,1)

    async def test_missing_evidence_isolated_failure_and_same_snapshot(self):
        self.info[B].update(available=False,eligible=False,reason="前日缺报价")
        rows = await self.trial(BOTH)
        self.assertEqual([r["status"] for r in rows],["ok","unavailable"])
        self.assertEqual(rows[1]["summary"],"前日缺报价")
        self.assertEqual(self.compute.call_count,1)
        self.info[B]["available"]=True
        self.compute.side_effect=[OSError("secret-path"),dict(summary="已核对",facts={})]
        rows=await self.trial(BOTH)
        self.assertEqual([r["status"] for r in rows],["failed","ok"])
        self.assertNotIn("secret-path",str(rows))
        self.assertEqual({c.args[1]["data_id"] for c in self.compute.call_args_list},{"locked"})

    async def test_no_alarm_explicit_still_allowed(self):
        self.gateway = Archive(0)
        for item in self.info.values():
            item["eligible"]=False
        self.assertEqual(await self.trial("",[A,B]),[])
        self.assertEqual(len(await self.trial(BOTH)),2)

    async def test_invalid_plan_rejected_before_any_gateway_call(self):
        with self.assertRaises(ExecutionError):
            await self.trial(BOTH,corrupt=True)
        self.assertFalse(self.gateway.calls)
        self.assertFalse(self.compute.called)
        with self.assertRaises(ValueError):
            loop.unpack('{"steps":[],"steps":[]}')

    async def test_register_forbids_model_parameters_and_unknown_skill(self):
        rows=await self.trial("",[{"id":A,"arguments":{"n":7}},"unapproved"],focus=["bogus"])
        self.assertEqual(rows,[])
        self.assertFalse(self.compute.called)

    async def test_actual_prompt_combines_intent_and_plan(self):
        with patch.object(models,"_complete",new_callable=AsyncMock) as complete:
            await models.generate_task_plan("fixture",goal=BOTH,catalog=[],skills="已注册",required_tools=[])
            self.assertEqual(complete.await_count,1)
            self.assertIn("analyses",complete.await_args.args[1])
            self.assertIn("skills",complete.await_args.args[1])
            self.assertTrue(complete.await_args.kwargs["planning"])
