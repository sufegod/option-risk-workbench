"""M36 问答进度与调用的关联。使用临时问答库、离线模型和网关替身。"""
import asyncio
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from riskapp.integrations.models import client as models
from riskapp.qa import orchestrator as report_qa
from riskapp.integrations.mcp.qa_tools import HISTORY, QAError
from riskapp.qa.api import QARuntime, Question, progress
from riskapp.qa.records.execution import public_row
from tools.support.qa_records import _MODEL, _REPORT, reply
from tools.support.qa_positions import _HISTORY, _JOINT, _SHARE, fixture


class TimelineTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.runtime = QARuntime(root / "qa.sqlite3")
        self.trace = "sample"
        self.reader = SimpleNamespace(headers={})
        report = fixture() | {"model": "offline", "triggers": [], "case": {}}
        self.enterContext(patch.object(report_qa, "_report", return_value=report))
        self.enterContext(patch.object(report_qa, "_binding", return_value=(_MODEL, "offline-v1")))
        self.model = self.enterContext(patch.object(models, "_complete", new_callable=AsyncMock))
        self.gateway = self.enterContext(patch("riskapp.qa.analysis.GatewayClient"))
        self.tool = self.gateway.return_value.call_qa = AsyncMock()

    async def ask(self, question):
        self.body = Question(request_id=uuid4(), question=question)
        key = str(self.body.request_id)
        self.assertTrue(self.runtime.store.begin(self.trace, key, question))
        self.runtime.running[self.trace] = key
        await self.runtime.run({"trace_id": self.trace}, self.body, [])
        stored = self.runtime.store.rows(self.trace)[-1]
        row = (await self.runtime.view(self.trace, self.reader))["rows"][-1]
        self.assertEqual(row["steps"], stored["usage"]["steps"])
        self.assertNotIn(self.trace, self.runtime.progress)
        return row

    async def test_zero_calls_and_direct_explanation(self):
        for question in ("请保存持仓", "1月的 Vega 和 Delta 合计多少"):
            row = await self.ask(question)
            self.assertEqual([s["label"] for s in row["steps"]], ["核对报告与快照", "答复完成"])
            self.assertTrue(all(set(s) == {"label", "ms"} for s in row["steps"]))
        self.model.assert_not_awaited()
        self.model.return_value = reply([{"id": "R", "dir": "未知", "t": "报告使用的是原模型。"}])
        row = await self.ask(_REPORT)
        self.assertEqual(row["steps"][1]["call_index"], 0)
        self.assertEqual(row["execution"]["calls"][0]["stage"], "explain")
        self.model.assert_awaited_once()
        self.gateway.assert_not_called()

    async def test_phase_links_survive_equal_clocks_and_timeout(self):
        self.model.side_effect = [reply({"operations": ["local"]}), TimeoutError()]
        with patch("riskapp.qa.api.monotonic", return_value=12):
            row = await self.ask(_SHARE)
        self.assertEqual([s["ms"] for s in row["steps"]], [0] * 6)
        self.assertEqual([(s.get("call_index"), s.get("event_index")) for s in row["steps"][1:-1]],
                         [(0, None), (None, 0), (None, 0), (1, None)])
        self.assertEqual(row["execution"]["calls"][0]["latency_ms"], 7)
        self.assertEqual(row["execution"]["calls"][1]["status"], "timeout")
        self.assertEqual(row["execution"]["outcome"], "partial")
        self.assertEqual(self.model.await_count, 2)
        self.gateway.assert_not_called()

    async def test_partial_and_interrupted_event(self):
        self.model.side_effect = [reply({"operations": ["history", "local"], "history": _JOINT}),
                                  reply({"operations": ["history"], "history": _JOINT})]
        self.tool.side_effect = [QAError("denied"), asyncio.CancelledError()]
        row = await self.ask(_HISTORY + "另外，" + _SHARE)
        self.assertEqual([(s["label"], s["event_index"]) for s in row["steps"] if "event_index" in s],
                         [("正在核算历史统计", 0), ("历史统计未完成", 0), ("正在核算持仓补算", 1), ("持仓补算已完成", 1)])
        self.assertEqual([(e["operation"], e["status"]) for e in row["execution"]["events"]],
                         [(HISTORY, "denied"), ("local", "ok")])
        self.assertEqual(len(row["execution"]["calls"]), 1)
        row = await self.ask(_HISTORY)
        self.assertEqual([s["event_index"] for s in row["steps"] if "event_index" in s], [0])
        self.assertEqual(row["execution"]["events"][0]["status"], "interrupted")
        self.assertEqual(row["steps"][-1]["label"], "本轮未完成")
        self.assertEqual((self.model.await_count, self.tool.await_count), (2, 2))

    async def test_pending_only_exposes_matched_progress(self):
        token = self.runtime.open(self.trace)
        request = SimpleNamespace(headers={"x-qa-session": token},
                                  app=SimpleNamespace(state=SimpleNamespace(report_qa=self.runtime)))
        captured = []

        async def model(*args, **kwargs):
            view = await self.runtime.view(self.trace, self.reader)
            current = await progress(self.trace, self.body.request_id, request)
            other = await progress(self.trace, uuid4(), request)
            captured.append((view["rows"][-1], current["steps"], other["steps"]))
            if kwargs["planning"]:
                return reply({"operations": ["local"]})
            return reply([{"id": "local", "dir": "未知", "t": "两月合计占 96.87%。"}])

        self.model.side_effect = model
        row = await self.ask(_SHARE)
        self.assertEqual(row["execution"]["outcome"], "answered")
        self.assertEqual([len(steps) for _, steps, _ in captured], [2, 5])
        for pending, steps, other in captured:
            self.assertEqual(other, [])
            self.assertEqual(pending["steps"], steps)
            self.assertTrue(all(set(s) == {"label", "ms"} for s in steps))
            self.assertEqual(pending["execution"]["outcome"], "pending")
            for key in ("calls", "events", "skills", "total_tokens"):
                self.assertIsNone(pending["execution"][key])

    def test_legacy_and_invalid_references_are_never_guessed(self):
        base = {"request_id": "old", "question": "q", "quote": "", "answer": "a", "detail": "", "status": "answered"}
        usage = {"calls": [{"stage": "plan"}], "events": [{"operation": HISTORY, "status": "ok"}]}
        self.assertNotIn("steps", public_row(base | {"usage": usage}))
        plan = {"label": "原模型确认计算范围", "ms": 1}
        start = {"label": "正在核算历史统计", "ms": 2}
        end = {"label": "历史统计已完成", "ms": 3}
        for value in (False, -1, 1, 0.0, "0", None, [], {}):
            usage["steps"] = [plan | {"call_index": value}, start | {"event_index": value}, end]
            self.assertEqual(public_row(base | {"usage": usage})["steps"], [plan, start, end])
        usage["steps"] = [plan, start, end, dict(plan, event_index=0), dict(start, call_index=0),
                          dict(end, event_index=0), dict(start, event_index=0, call_index=0),
                          {"label": "原模型解读报告", "ms": 2, "call_index": 0, "prompt": "private"},
                          {"label": "正在核算持仓补算", "ms": 2, "event_index": 0}]
        result = public_row(base | {"usage": usage})["steps"]
        self.assertTrue(all(set(s) == {"label", "ms"} for s in result))
        usage["steps"] = [dict(plan, call_index=0)] * 2 + [dict(start, event_index=0), dict(end, ms=1, event_index=0),
                                                          dict(end, label="历史统计未完成", event_index=0)]
        result = public_row(base | {"usage": usage})["steps"]
        self.assertEqual([s.get("call_index") for s in result[:2]], [0, None])
        self.assertEqual([s.get("event_index") for s in result[2:]], [0, None, None])
