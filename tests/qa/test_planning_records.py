"""M43 仅投影受控事件，运行中、落库和重新读取使用同一套口径。"""
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic

from riskapp.qa.records import timeline as trace
from riskapp.qa.records.execution import public_row
from riskapp.qa.records.storage import QAStore


class LoopRecords(unittest.TestCase):
    def test_replan_dependencies_and_stop_survive_reopen(self):
        events = []
        token = trace.begin(monotonic(), events)
        try:
            trace.emit("route", "passed", actions=["read"], reason="pending")
            trace.emit("action", "ok", action="read", number=1, hits=4)
            live = trace.public_timeline(events)
            trace.emit("replan", "ok", call_index=1)
            trace.emit("adjust", "passed", reason="linked", metrics=["concentration"], hits=4)
            trace.emit("action", "ok", action="history", number=2, depends_on=[1],
                       metrics=["concentration"], count=20, period="sessions")
            trace.emit("stop", "done", reason="enough", actions_used=2, models_used=3)
        finally:
            trace.end(token)
        usage = {"timeline": events, "calls": [{"stage": s} for s in ("plan", "replan", "explain")],
                 "steps": [{"label": "原模型调整计划", "ms": 100, "call_index": 1}]}
        with TemporaryDirectory() as d:
            path = Path(d) / "demo.db"
            self.assertTrue(QAStore(path).begin("t", "r", "持仓关联及历史"))
            self.assertTrue(QAStore(path).finish("t", "r", answer="归档示例", usage=usage))
            row = public_row(QAStore(path).rows("t")[0])
        self.assertEqual(row["execution"]["calls"][1]["stage"], "replan")
        self.assertEqual(row["steps"], usage["steps"])
        plan, read, replan, adjust, history, stop = row["timeline"]
        self.assertEqual(live, [plan, read])
        self.assertEqual(plan["actions"], ["读取报告明细"])
        self.assertEqual(replan["call_index"], 1)
        self.assertIn("持仓关联", adjust["summary"])
        self.assertIn("截面集中度", adjust["summary"])
        self.assertIn("第 1 步", history["details"]["依赖"])
        self.assertIn("20 个交易日", history["summary"])
        self.assertEqual(stop["details"], {"停止原因": "证据已足够", "取证动作": "2 / 3", "模型调用": "3 / 3"})

    def test_unsafe_values_cannot_appear_as_actions_or_reasons(self):
        secret = "unsafe-content"
        trial = dict(at="2026-12-18T01:00:00Z", ms=1, state="ok", reason=secret, topics=[secret],
                     actions=["rank", secret], number=True, hits=secret, scope=secret, greek=secret,
                     depends_on=[False, "2", secret], metrics=[secret], models_used=4, actions_used=0.5)
        events = trace.public_timeline([trial | {"code": key} for key in ("action", "adjust", "route", "stop")])
        self.assertNotIn(secret, json.dumps(events))
        for event in events:
            self.assertFalse(event["details"])
            self.assertNotIn("number", event)
            self.assertNotIn("actions", event)

    def test_rank_empty_and_partial(self):
        base = dict(at="2026-12-18T01:00:00Z", ms=0)
        rank, scenario, stop = trace.public_timeline([
            base | dict(code="action", state="ok", action="rank", scope="region", greek="gamma", top=2,
                        hits=0, number=1),
            base | dict(code="action", state="failed", action="scenario", number=2, depends_on=[1, 2]),
            base | dict(code="stop", state="done", reason="partial"),
        ])
        self.assertIn("预警区域内持仓", rank["summary"])
        self.assertIn("0 笔", rank["summary"])
        self.assertEqual(scenario["status"], "失败")
        self.assertEqual(scenario["details"]["依赖"], "第 1 步的结果")
        self.assertIn("保留已核实", stop["summary"])
