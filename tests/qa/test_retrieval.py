"""跨日核查、归档补查、漏查和同卡数值串用的离线反例。"""
import json
import unittest
from unittest.mock import AsyncMock, patch

from riskapp.integrations.models import client as models
from riskapp.qa import analysis as qa_analysis
from riskapp.qa.records import validation as qa_claims
from riskapp.qa.evidence import retrieval as qa_retrieval
from riskapp.qa import orchestrator as report_qa
from riskapp.integrations.mcp.qa_tools import HISTORY
from tools.support.qa_records import _MODEL, reply
from tests.qa.test_history_diagnosis import QUESTION, REPORT
from tools.support.qa_positions import fixture

THREE = "过去三个交易日的RR25数据是否可用？"
BOTH = "我手里那几笔有没有碰上？上回类似的是哪天？"
PLAN = {"operations": ["history"], "metric": "RR", "history": {"relation": "single", "outputs": []}}
GAP = ("当日（2026-12-18），估算 25Δ 认购期权 IV 所需的 Delta 跨度为 0.477，超过上限 0.35。"
       "上一交易日（2026-12-17），估算 25Δ 认沽期权 IV 所需的 Delta 跨度为 0.366，超过上限 0.35。")


def sample():
    return fixture() | REPORT | {"model": "offline", "triggers": ["curvature", "concentration"],
           "case": {"matches": [{"as_of": "2026-12-17", "level": 2}]}, "valid_indicator_count": 4,
           "alert_level": 2, "missing_indicators": [{"name": "rr25_change", "reason": GAP}],
           "features": {k: {"level": v} for k, v in zip(qa_retrieval.METRICS.values(), [None, 0, 0, 2, 2])}}


class Retrieval(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.report = sample()
        self.enterContext(patch.object(report_qa, "_report", return_value=self.report))
        self.enterContext(patch.object(report_qa, "_binding", return_value=(_MODEL, "offline-v1")))
        self.model = self.enterContext(patch.object(models, "_complete", new_callable=AsyncMock))
        self.mcp = self.enterContext(patch("riskapp.qa.analysis.GatewayClient.call_qa", new_callable=AsyncMock))

    async def ask(self, question):
        return await report_qa.answer({"trace_id": "sample", "_qa_request_id": "request"}, question, "", [])

    async def test_direct_then_one_batch_for_two_topics(self):
        self.model.side_effect = [
            reply([{"id": "Rating", "t": "综合等级为 2 级。"}]),
            reply({"evidence": ["positions", "cases"]}),
            reply([{"id": "K1", "t": "代表日为 2026-12-17。"}])]
        direct = await self.ask("为什么只有四项参评？")
        self.assertEqual(len(direct["usage"]["calls"]), 1)
        self.assertEqual(direct["usage"]["outcome"], "answered")
        batch = await self.ask(BOTH)
        first, second = (call.args[2] for call in self.model.await_args_list[1:])
        self.assertEqual(first["证据卡"], {})
        self.assertIn("可查目录", first)
        self.assertTrue({"P","L1","K1"} <= second["证据卡"].keys())
        self.assertEqual(batch["answer"], "代表日为 2026-12-17。")
        self.assertEqual([c["stage"] for c in batch["usage"]["calls"]], ["plan", "explain"])
        self.mcp.assert_not_awaited()

    async def test_model_supplement_without_keyword_plan(self):
        self.assertFalse(qa_analysis.candidates(THREE, "", [], self.report))
        self.model.side_effect = [reply(PLAN), reply([{"id":"history", "t":"解释插值限制"}])]
        self.mcp.return_value = dict(title="核查", source="原报告", summary=GAP, facts={"有效日": 1, "缺失日": 2})
        with patch.object(qa_analysis, "validate_history_result", return_value=True):
            result = await self.ask(THREE)
        self.assertEqual(self.mcp.await_args.args, (HISTORY,))
        self.assertEqual(self.mcp.await_args.kwargs["params"]["count"], 3)
        self.assertEqual(self.mcp.await_args.kwargs["params"]["operation"], "diagnose")
        self.assertEqual(result["usage"]["outcome"], "answered")
        self.assertEqual(result["answer"].count("0.477"), 1)
        self.assertIn("相距过远", result["answer"])
        self.assertEqual(self.model.await_count, 2)

    async def test_missing_proof_cannot_be_invented_or_silently_executed(self):
        self.model.return_value = reply([{"id":"说明", "t":"所有持仓都命中，每天都缺失。"}])
        for q in (QUESTION, THREE, BOTH):
            result = await self.ask(q)
            self.assertEqual(result["usage"]["outcome"], "clarification")
            self.assertNotIn("每天都", result["answer"])
        self.model.return_value = reply({"evidence":["positions"]})
        self.assertIn("匹配案例", (await self.ask(BOTH))["answer"])
        self.mcp.assert_not_awaited()

    async def test_off_topic_and_illegal_query_rejected(self):
        self.model.return_value = reply(PLAN | {"metric":"Curve"})
        self.assertEqual((await self.ask(THREE))["usage"]["outcome"], "clarification")
        self.model.return_value = reply({"evidence":["positions"],"url":"private"})
        with self.assertRaises(report_qa.QAModelError):
            await self.ask(BOTH)
        self.mcp.assert_not_awaited()
        for obj in ({"evidence":["unknown"]}, {"evidence":["RR","RR"]}, {"metric":None}, {"operations":[]},
                    {"evidence":["positions"],"clarify":"metric"}, {"clarify":{}}):
            with self.assertRaises(ValueError):
                qa_retrieval.selection(json.dumps(obj))

    def test_grades_dates_sides_and_span_are_bound_to_subject(self):
        card = dict(subject="报告评级摘要", dir="未知", values=qa_retrieval.summary(self.report))
        def mismatch(text):
            return qa_claims._mismatch({"t": text}, card)
        for text in ("综合等级为 0 级。", "IV 历史偏离幅度为 2 级。", "RR25 为二级。", "局部曲率未参评。",
                     "2026-12-17 认购跨度为 0.477。", "2026-12-18 认购跨度为 0.366。"):
            self.assertTrue(mismatch(text), text)
        for text in ("综合评级为 2 级，局部曲率和截面集中度均为 2 级。", "2026-12-18 认购跨度为 0.477。"):
            self.assertFalse(mismatch(text), text)

    def test_unverified_diagnosis_never_overrides_results(self):
        stats = {}
        output = qa_claims.explain_diagnosis('[{"id":"说明","t":"成交量太小造成缺失。"}]', {}, [GAP], stats)
        self.assertEqual(output, GAP)
        self.assertTrue(stats["fallback"])
