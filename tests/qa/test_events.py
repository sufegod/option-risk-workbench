"""M38 问答事件。临时库、离线模型和网关替身，覆盖运行中、归档与旧版回放。"""
import json
import unittest
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from riskapp.integrations.models import client as models
from riskapp.qa.records import timeline as qa_timeline
from riskapp.qa import orchestrator as report_qa
from riskapp.integrations.mcp.qa_tools import HISTORY, QAError
from riskapp.qa.api import QARuntime, Question, progress
from riskapp.qa.records.execution import public_row
from tools.support.qa_records import _MODEL, _REPORT, _SECRET, reply
from tools.support.qa_positions import _HISTORY, _JOINT, _SHARE, fixture


class QAEvents(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = Path(self.enterContext(TemporaryDirectory())) / "qa.sqlite3"
        self.runtime = QARuntime(self.db)
        self.trace = "sample"
        self.request = SimpleNamespace(headers={"x-qa-session": self.runtime.open(self.trace)},
                                       app=SimpleNamespace(state=SimpleNamespace(report_qa=self.runtime)))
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
        self.assertNotIn(self.trace, self.runtime.timelines)
        raw = self.runtime.store.rows(self.trace)[-1]["usage"]["timeline"]
        row = (await self.runtime.view(self.trace, self.reader))["rows"][-1]
        self.assertEqual(row["timeline"], qa_timeline.public_timeline(raw))
        self.assertEqual(row["timeline"][0]["label"], "核对报告与快照")
        self.assertEqual(row["timeline"][-1]["kind"], "finish")
        self.assertTrue(all(datetime.fromisoformat(e["at"]).tzinfo for e in row["timeline"]))
        self.assertNotIn(_SECRET, json.dumps(row))
        return row

    async def test_live_events_are_scoped_and_replay_matches_archive(self):
        seen = []

        async def infer(*args, **kwargs):
            current = await progress(self.trace, self.body.request_id, self.request)
            unrelated = await progress(self.trace, uuid4(), self.request)
            pending = (await self.runtime.view(self.trace, self.reader))["rows"][-1]
            seen.append((current, unrelated, pending))
            if kwargs["planning"]:
                return reply({"operations": ["local"]})
            return reply([{"id": "local", "dir": "未知", "t": "两月合计占 96.87%。"}])

        self.model.side_effect = infer
        row = await self.ask(_SHARE)
        self.assertEqual(len(seen), 2)
        for current, unrelated, pending in seen:
            self.assertFalse(unrelated.get("timeline"))
            self.assertEqual(pending["status"], "pending")
            self.assertIsNone(pending["execution"]["calls"])
            events = current["timeline"]
            self.assertEqual(events[-1]["status"], "进行中")
            self.assertEqual(events, pending["timeline"])
            self.assertEqual(events, row["timeline"][:len(events)])
        self.assertEqual(row["execution"]["outcome"], "answered")
        self.assertEqual([e["event_index"] for e in row["timeline"] if "event_index" in e], [0])
        self.assertFalse(any(e["kind"] == "gateway" for e in row["timeline"]))
        self.gateway.assert_not_called()
        replay = QARuntime(self.db)
        view = await replay.view(self.trace, self.reader)
        self.assertEqual(view["rows"][-1], row)
        self.assertFalse(replay.sessions)
        self.assertEqual(self.model.await_count, 2)

    async def test_model_links_survive_identical_clocks_and_timeout(self):
        self.model.side_effect = [reply({"operations": ["local"]}), TimeoutError(_SECRET)]
        with (patch("riskapp.qa.api.monotonic", return_value=10),
              patch("riskapp.qa.records.timeline.monotonic", return_value=10)):
            row = await self.ask(_SHARE)
        events = row["timeline"]
        self.assertEqual({e["ms"] for e in events}, {0})
        linked = [e for e in events if "call_index" in e]
        self.assertEqual([(e["label"], e["call_index"], e["status"]) for e in linked],
                         [("模型规划", 0, "成功"), ("模型解读", 1, "超时")])
        self.assertEqual([row["execution"]["calls"][e["call_index"]]["status"] for e in linked],
                         ["ok", "timeout"])
        self.assertEqual(row["execution"]["outcome"], "partial")

    async def test_direct_answer_and_rule_do_not_invent_calls(self):
        rule = await self.ask("请保存持仓")
        self.assertFalse(any(e["kind"] in ("gateway", "model") for e in rule["timeline"]))
        self.model.assert_not_awaited()
        self.model.return_value = reply([{"id": "R", "dir": "未知", "t": "报告使用的是原模型。"}])
        row = await self.ask(_REPORT)
        events = row["timeline"]
        self.assertEqual([e["call_index"] for e in events if "call_index" in e], [0])
        self.assertTrue(any(e.get("skill_id") == "report_qa" and e["details"].get("版本") for e in events))
        self.assertTrue(any("直接回答" in e["summary"] for e in events))
        self.assertFalse(any(e["kind"] == "gateway" for e in events))
        self.model.assert_awaited_once()
        self.gateway.assert_not_called()

    async def test_denied_gateway_has_scope_and_no_fake_success(self):
        self.model.return_value = reply({"operations": ["history"], "history": _JOINT})
        self.tool.side_effect = QAError("denied")
        row = await self.ask(_HISTORY)
        events = row["timeline"]
        gateway = [e for e in events if e["kind"] == "gateway"]
        self.assertEqual([e["status"] for e in gateway], ["进行中", "未授权"])
        self.assertEqual(gateway[0]["details"]["工具"], HISTORY)
        self.assertIn("期限结构", gateway[0]["details"]["指标"])
        self.assertTrue(any(e["label"] == "取证范围校验" and e["status"] == "通过" for e in events))
        self.assertFalse(any(e["label"] == "核验计算结果" and e["status"] == "通过" for e in events))
        self.assertEqual(row["execution"]["events"][0]["status"], "denied")
        self.model.assert_awaited_once()
        self.tool.assert_awaited_once()

    def test_public_projection_filters_unknown_fields_and_untrusted_values(self):
        base = dict(code="scope", state="passed", at="2026-12-22T10:38:00+08:00", ms=42)
        raw = base | dict(prompt=_SECRET, headers={"token": _SECRET}, raw=_SECRET, summary=_SECRET,
                          action="history", metrics=["rr25_change", _SECRET], day=_SECRET,
                          topics=["history", _SECRET], operation="diagnose", window="around", count=5,
                          anchor="2026-12-18", skill_id=_SECRET, version=_SECRET, event_index=-1,
                          call_index=True, elapsed_ms=2**53, scenarios=[_SECRET], gaps=[_SECRET])
        events = qa_timeline.public_timeline([None, [], {}, base | {"code": _SECRET}, base | {"state": _SECRET},
                                             base | {"at": _SECRET}, base | {"at": "2026-12-22T10:38:00"},
                                             base | {"ms": False}, base | {"ms": -1}, raw])
        self.assertEqual(len(events), 1)
        self.assertNotIn(_SECRET, json.dumps(events))
        self.assertEqual(set(events[0]), {"kind", "label", "status", "at", "ms", "summary", "details"})
        self.assertEqual(events[0]["details"]["中心日期"], "2026-12-18")
        self.assertEqual(events[0]["details"]["统计方式"], "逐日诊断")
        self.assertIn("RR25", events[0]["details"]["指标"])

    def test_result_summary_counts_real_rows_and_limits_gap_list(self):
        rows = [[f"2026-12-{day:02}", None] for day in range(1, 13)] + [["2026-12-13", 0]]
        output = SimpleNamespace(facts={}, source="", tables=[SimpleNamespace(title="逐日核查", rows=rows)])
        data = qa_timeline.result_counts(output)
        self.assertEqual((data["days"], data["valid"], data["missing"]), (13, 1, 12))
        self.assertEqual(data["dates"], ["2026-12-01", "2026-12-13"])
        self.assertEqual(data["gaps"], [row[0] for row in rows[:10]])
        event = {"code": "data", "state": "passed", "at": "2026-12-22T00:00:00Z", "ms": 250, **data}
        projected = qa_timeline.public_timeline([event])[0]
        self.assertIn("12", projected["summary"])
        self.assertEqual(projected["details"]["有效日"], "1")

    def test_legacy_calls_and_steps_do_not_create_new_timeline(self):
        base = dict(request_id="old", question="q", quote="", answer="a", detail="", status="answered")
        usage = dict(calls=[{"stage": "plan"}], events=[{"operation": HISTORY, "status": "ok"}],
                     steps=[{"label": "原模型确认计算范围", "ms": 5, "call_index": 0}])
        for record in ({}, usage, usage | {"timeline": []}):
            self.assertNotIn("timeline", public_row(base | {"usage": record}))
        self.assertEqual(public_row(base | {"usage": usage})["steps"], usage["steps"])
