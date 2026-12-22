"""M33。隔离任务与问答库，离线模型、网关替身，只通过报告问答接口核对公开记录。"""
import asyncio
from unittest.mock import patch
from uuid import uuid4

from riskapp.qa.calculations import history as qa_history
from riskapp.analysis.market_risk import assessment as quant
from riskapp.qa import orchestrator as report_qa
from riskapp.integrations.mcp.qa_tools import HISTORY, SCENARIO, QAError
from riskapp.qa.analysis import candidates
from riskapp.qa.records.storage import StoreError
from tools.support.qa_positions import _HISTORY, _JOINT, _SHARE
from tools.support.qa_records import QARecordFixture, _HEADERS, _REPORT, _SECRET, reply


class QARecordTests(QARecordFixture):
    def test_zero_calls_rule_and_clarification_no_trace_writes(self):
        before = self.fingerprint()
        self.assertEqual(self.read(), [])
        self.assertFalse(self.qa.store.path.exists())
        first = self.ask("请立即修改并保存持仓")
        second = self.ask("1月的 Vega 和 Delta 合计多少")
        for row, kind in [(first, "rule"), (second, "clarification")]:
            detail = row["execution"]
            self.assertEqual((detail["kind"], detail["outcome"]), (kind, kind))
            self.assertEqual((detail["calls"], detail["events"], detail["skills"], detail["total_tokens"]),
                             ([], [], [], 0))
            self.assertEqual(detail["elapsed_ms"], row["steps"][-1]["ms"])
            self.assertTrue(detail["created_at"])
        self.model.assert_not_awaited()
        self.gateway.assert_not_called()
        self.assertEqual(self.read(), [first, second])
        self.assertEqual(before, self.fingerprint())
        self.assertFalse((self.root / "qa_audit.sqlite3").exists())

    def test_model_return_and_validation_are_separate(self):
        good = {"id": "R", "dir": "未知", "t": "报告使用的是原模型。"}
        self.model.side_effect = [reply([good]), reply([good, dict(good, t="数字为 13579。")]),
                                  reply("无可核实内容" + _SECRET), reply("已修改持仓" + _SECRET)]
        for status, outcome, validation in [
            ("answered", "answered", "passed"), ("answered", "mixed", "partial"),
            ("answered", "fallback", "rejected"), ("failed", "failed", "rejected"),
        ]:
            row = self.ask(_REPORT)
            detail = row["execution"]
            self.assertEqual((row["status"], detail["kind"], detail["outcome"]), (status, "report", outcome))
            self.assertEqual(detail["skills"], [{"id": "report_qa", "version": report_qa._skill("report_qa").version}])
            self.assertEqual(detail["events"], [])
            self.assertEqual(detail["total_tokens"], 17)
            self.assertEqual(detail["calls"], [{
                "stage": "explain", "status": "ok", "validation": validation, "model": "offline",
                "actual_model": "offline-v1", "reasoning_effort": "medium", "latency_ms": 7,
                "input_tokens": 11, "output_tokens": 6, "reasoning_tokens": 1, "total_tokens": 17,
            }])
        self.assertNotIn(_SECRET, str(self.qa.store.rows(self.trace)))
        self.assertEqual(self.model.await_count, 4)

    def test_local_compute_versions_tokens_and_duplicate(self):
        before = self.fingerprint()
        key = str(uuid4())
        version = report_qa._skill("portfolio").version
        self.report["analysis"] = {"skills": ["portfolio", "surface"],
                                   "skill_versions": {"portfolio": version, "surface": "0.0.0"}}
        self.model.side_effect = [reply({"operations": ["local"]}),
                                  reply([{"id": "local", "dir": "未知", "t": "两月合计占 96.87%。"}], total=None)]
        row = self.ask(_SHARE, key)
        self.assertEqual(self.ask(_SHARE, key), row)
        self.assertEqual(self.model.await_count, 2)
        self.gateway.assert_not_called()
        detail = row["execution"]
        self.assertEqual((detail["kind"], detail["outcome"]), ("calculation", "answered"))
        self.assertEqual([i["stage"] for i in detail["calls"]], ["plan", "explain"])
        self.assertEqual([i["total_tokens"] for i in detail["calls"]], [17, None])
        self.assertIsNone(detail["total_tokens"])
        self.assertEqual([i["id"] for i in detail["skills"]], ["report_qa", "portfolio"])
        self.assertEqual(detail["skills"][1]["version"], version)
        event, = detail["events"]
        self.assertEqual((event["operation"], event["status"]), ("local", "ok"))
        times = [s["ms"] for s in row["steps"]]
        self.assertEqual(times, sorted(times))
        self.assertEqual(times[-1], detail["elapsed_ms"])
        self.assertLessEqual(event["elapsed_ms"], times[-1])
        self.assertIn("96.87%", row["answer"])
        self.assertTrue(row["display"][0]["charts"])
        with patch.object(report_qa, "_skill", side_effect=AssertionError("不能用当前版本补历史")):
            self.client.post(self.url + "/end", headers=self.headers)
            self.assertEqual(self.read(), [row])
            self.assertEqual(self.client.post(self.url + "/recover", headers=self.headers).status_code, 403)
        self.assertEqual(before, self.fingerprint())

    def test_failed_tool_and_successful_local_result(self):
        self.model.return_value = reply({"operations": ["history", "local"], "history": _JOINT})
        self.tool.side_effect = QAError("denied")
        row = self.ask(_HISTORY + "另外，" + _SHARE)
        detail = row["execution"]
        self.assertEqual(detail["outcome"], "partial")
        self.assertEqual([s["id"] for s in detail["skills"]], ["report_qa", "historical_statistics"])
        self.assertEqual([(e["operation"], e["status"]) for e in detail["events"]],
                         [(HISTORY, "denied"), ("local", "ok")])
        self.assertEqual([(c["stage"], c["validation"]) for c in detail["calls"]], [("plan", "passed")])
        self.assertIn("96.87%", row["answer"])
        self.assertEqual(self.tool.await_count, 1)
        self.assertEqual(self.tool.await_args.kwargs["request_id"], row["request_id"])
        self.assertEqual(self.tool.await_args.kwargs["trace_id"], self.trace)
        self.assertEqual(self.model.await_count, 1)

    def test_history_checked_but_generated_wording_rejected(self):
        self.report["rule_version"] = quant.RULE_VERSION
        params = candidates(_HISTORY, "", [], self.report)["history"]
        daily = [["2026-11-26", .05, 2, 1], ["2026-11-27", .01, 0, 1]]
        days = [d[0] for d in daily]
        self.tool.return_value = qa_history._summarize(self.report, params, days[0], daily, [], 0) | {
            "daily": daily, "daily_columns": ["day", "rr25_change", "rr25_change_level", "term_spread_level"],
            "warmup_days": 0}
        self.model.side_effect = [reply({"operations": ["history"], "history": _JOINT}),
                                  reply([{"id": "history", "dir": "未知", "t": "共 9999 天。"}])]
        with patch.object(qa_history, "_window", return_value=(days, 0, len(days), days[0], False)):
            row = self.ask(_HISTORY)
        detail = row["execution"]
        self.assertEqual((detail["outcome"], detail["total_tokens"]), ("fallback", 34))
        self.assertEqual([c["validation"] for c in detail["calls"]], ["passed", "rejected"])
        self.assertEqual([(e["operation"], e["status"]) for e in detail["events"]], [(HISTORY, "ok")])
        self.assertEqual(row["answer"], self.tool.return_value["summary"])
        self.assertNotIn("9999", row["answer"])
        self.assertNotIn("daily", str(row))
        self.assertEqual((self.model.await_count, self.tool.await_count), (2, 1))

    def test_invalid_plan_and_model_timeout_preserve_known_facts(self):
        self.model.side_effect = [reply({"operations": []}), reply({"operations": ["local"]}), TimeoutError(_SECRET)]
        rejected = self.ask(_SHARE)["execution"]
        self.assertEqual((rejected["outcome"], rejected["calls"][0]["validation"]), ("failed", "rejected"))
        self.assertEqual(rejected["events"], [])
        row = self.ask(_SHARE)
        detail = row["execution"]
        self.assertEqual((row["status"], detail["outcome"]), ("failed", "partial"))
        self.assertIn("96.87%", row["answer"])
        self.assertEqual([c["status"] for c in detail["calls"]], ["ok", "timeout"])
        self.assertEqual([c["total_tokens"] for c in detail["calls"]], [17, None])
        self.assertIsNone(detail["total_tokens"])
        self.assertEqual(self.model.await_count, 3)

    def test_interrupt_preserves_attempts_or_unknown_on_lost_process(self):
        self.model.side_effect = [asyncio.CancelledError(), reply({"operations": ["history"], "history": _JOINT})]
        self.tool.side_effect = asyncio.CancelledError()
        first = self.ask(_REPORT)["execution"]
        self.assertEqual((first["outcome"], first["calls"][0]["status"]), ("interrupted", "interrupted"))
        self.assertIsNone(first["total_tokens"])
        second = self.ask(_HISTORY)["execution"]
        self.assertEqual((second["outcome"], second["events"][0]["status"]), ("interrupted", "interrupted"))
        self.assertEqual(second["calls"][0]["validation"], "passed")
        self.qa.store.begin(self.trace, "lost", "中断")
        self.qa.running[self.trace] = "lost"
        running = self.read()[-1]["execution"]
        self.assertEqual(running["outcome"], "pending")
        self.assertIsNone(running["calls"])
        self.qa.running.pop(self.trace)
        lost = self.read()[-1]["execution"]
        self.assertEqual(lost["outcome"], "interrupted")
        for field in ("calls", "skills", "events", "total_tokens", "elapsed_ms"):
            self.assertIsNone(lost[field])

    def test_restore_once_then_clear_preserves_other_trace(self):
        key = str(uuid4())
        other = self.create_report("other")
        self.qa.store.begin("other", key, "独立记录")
        self.qa.store.finish("other", key, answer="另一份报告")
        retained = self.read(other)
        self.model.return_value = reply([{"id": "R", "dir": "未知", "t": "报告使用的是原模型。"}])
        with patch.object(self.qa.store, "finish", side_effect=StoreError("写入故障")):
            row = self.ask(_REPORT, key)
            self.assertEqual(row["status"], "unsaved")
            self.assertEqual(row["execution"]["total_tokens"], 17)
            self.assertIsNone(self.read()[0]["execution"]["calls"])
        recovered = self.client.post(self.url + "/recover", headers=self.headers)
        self.assertEqual(recovered.json()["rows"], [row | {"status": "answered"}])
        self.assertEqual(self.client.post(self.url + "/clear", headers=_HEADERS).json()["rows"], [])
        self.assertEqual(self.read(), [])
        self.assertEqual(self.read(other), retained)
        self.assertFalse(self.qa.store.begin(self.trace, key, "清理后无法重建"))
        self.assertEqual(self.model.await_count, 1)

    def test_legacy_unknown_and_allowlist_ignore_private_usage(self):
        self.qa.store.begin(self.trace, "old", "缺少记录的旧轮次")
        self.qa.store.finish(self.trace, "old", model="offline", answer="早期答复", usage={"steps": []})
        self.qa.store.begin(self.trace, "raw", "保留旧表格与凭据剥离")
        usage = {
            "scope": {"issue": _SECRET}, "analysis": {"history": _SECRET}, "configuration": _SECRET,
            "skills": {"report_qa": "1.0.1", "portfolio": _SECRET, _SECRET: _SECRET},
            "qa": {"fallback": True, "mismatches": [_SECRET]}, "kind": _SECRET, "outcome": _SECRET,
            "steps": [{"label": "核对报告与快照", "ms": 0, "prompt": _SECRET}, {"label": _SECRET, "ms": 0}],
            "events": [{"operation": SCENARIO, "status": "ok", "params": _SECRET, "elapsed_ms": 8}],
            "display": [{"title": "公开", "source": "试算", "facts": _SECRET, "tables": [
                {"title": "表", "columns": ["数值"], "rows": [[7]], "params": _SECRET}]}],
            "calls": [{"stage": "explain", "status": "ok", "input_tokens": 10, "model": _SECRET,
                       "actual_model": "https://invalid.example/" + _SECRET, "reasoning_effort": _SECRET,
                       "validation": _SECRET, "instructions": _SECRET, "total_tokens": False}],
        }
        self.qa.store.finish(self.trace, "raw", answer="公开答复", usage=usage)
        old, raw = self.read()
        self.assertEqual(old["execution"]["outcome"], "unknown")
        for name in ("events", "skills", "calls", "total_tokens"):
            self.assertIsNone(old["execution"][name])
        self.assertEqual(raw["steps"], [{"label": "核对报告与快照", "ms": 0}])
        self.assertEqual(raw["display"][0]["tables"][0]["rows"], [[7]])
        self.assertNotIn("usage", raw)
        detail = raw["execution"]
        self.assertEqual(detail["outcome"], "fallback")
        self.assertEqual(detail["skills"][0]["version"], "1.0.1")
        self.assertIsNone(detail["skills"][1]["version"])
        self.assertIsNone(detail["total_tokens"])
        self.assertIsNone(detail["calls"][0]["model"])
        self.assertEqual(detail["calls"][0]["input_tokens"], 10)
        self.assertEqual(detail["calls"][0]["validation"], "unknown")
        self.assertEqual(detail["events"][0], {"operation": SCENARIO, "status": "ok", "elapsed_ms": 8})
        self.assertEqual(self.qa.store.rows(self.trace)[1]["usage"], usage)
