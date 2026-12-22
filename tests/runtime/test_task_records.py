"""任务记录测试只使用临时库，不连接真实网关和模型。"""
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

from fastapi.testclient import TestClient

from riskapp.app import app
from riskapp.integrations.mcp.qa_tools import HISTORY

_URL = "/api/records/search"
_HEADERS = {"X-Report-QA": "local"}
_PRIVATE = "只限详情的私密信息"


class RecordSearchTests(unittest.TestCase):
    def setUp(self):
        folder = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, RISKAPP_DATA_DIR=str(folder),
                                     RISK_DB_PATH=str(folder / "tasks.sqlite3")))
        self.client = self.enterContext(TestClient(app, base_url="http://127.0.0.1"))
        self.qa = app.state.report_qa
        self.tasks = app.state.traces

    def search(self, headers=_HEADERS, **body):
        response = self.client.post(_URL, json=body, headers=headers)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertNotIn(_PRIVATE, response.text)
        return response.json()

    def analysis(self, key, status="completed", day="2026-12-18", goal="", source="real"):
        info = {"as_of": day, "provider": "local-xx", "model": "other-model", "source": source,
                "goal": goal, "private": _PRIVATE, "workbench": {"portfolio": "P05",
                                                                  "quantities": {_PRIVATE: 12}}}
        if source == "simulated":
            info["simulation"] = {"version": "SIM-DESK-V2", "scenario": "S03", "portfolio": "P02",
                                  "positions": [_PRIVATE], "strength": "light"}
        self.tasks.start_task(key, info, "offline")
        if status != "running":
            self.tasks.finish_task(key, status, elapsed_ms=2108,
                                   report_path=_PRIVATE if status in ("completed", "partial") else None,
                                   result={"report": {"alert_level": 0, "valid_indicator_count": 4,
                                                      "narrative": _PRIVATE}, "model": "offline"})

    def ask(self, key, question="这轮结果如何？", request=None, outcome="answered", usage=None):
        identity = request or str(uuid4())
        store = self.qa.store
        self.assertTrue(store.begin(key, identity, question, _PRIVATE))
        if outcome != "pending":
            self.assertTrue(store.finish(key, identity, elapsed_ms=1234, answer=_PRIVATE,
                                         detail=_PRIVATE if outcome in ("partial", "failed") else "",
                                         usage=usage if usage is not None else {"outcome": outcome,
                                             "kind": "calculation", "events": [{"operation": HISTORY, "status": "ok"}],
                                             "scope": _PRIVATE}))
        return identity

    def test_empty_and_analysis_only_do_not_create_qa(self):
        self.assertEqual(self.search()["counts"], {"all": 0, "analysis": 0, "qa": 0})
        self.analysis("failed", status="failed")
        self.tasks.event("only-trace", "tool", "ok")
        result = self.search()
        self.assertFalse(self.qa.store.path.exists())
        self.assertEqual(result["counts"], {"all": 1, "analysis": 1, "qa": 0})
        self.assertFalse(result["rows"][0]["task"]["report_path"])
        self.assertEqual(result["rows"][0]["qa_count"], 0)
        self.assertEqual(self.search(status="failed")["total"], 1)

    def test_mix_exact_original_round_search_and_clear(self):
        self.analysis("web-a", goal="近端偏斜")
        self.analysis("web-b", status="partial")
        self.ask("web-a")
        duplicate = self.ask("web-a", "画一下 RR25 的走势")
        self.ask("web-b", "使用同一个请求号", duplicate)
        result = self.search(q="rr25")
        self.assertEqual(result["counts"], {"all": 1, "analysis": 0, "qa": 1})
        turn, = result["rows"]
        self.assertEqual((turn["round"], turn["qa_count"], turn["operation"]), (2, 2, HISTORY))
        self.assertEqual((turn["trace_id"], turn["request_id"]), ("web-a", duplicate))
        self.assertEqual((turn["alert_level"], turn["valid_indicator_count"]), (0, 4))
        self.assertEqual(turn["question"], "画一下 RR25 的走势")
        self.assertEqual(self.search(q="偏斜")["rows"][0]["kind"], "analysis")
        self.assertEqual(self.search(q="web-b")["counts"], {"all": 2, "analysis": 1, "qa": 1})
        self.assertEqual(self.search(q=duplicate)["counts"], {"all": 2, "analysis": 0, "qa": 2})
        self.assertEqual(self.search(trace_id="web-a", kind="qa")["total"], 2)
        self.assertEqual(self.search(trace_id="web-b", kind="qa")["rows"][0]["question"], "使用同一个请求号")
        self.assertEqual(self.qa.sessions, {})
        self.assertEqual(self.client.post("/api/report-qa/web-a/clear", headers=_HEADERS).status_code, 200)
        self.assertEqual(self.search(q="RR25")["rows"], [])
        self.assertEqual(self.search(trace_id="web-a")["rows"][0]["qa_count"], 0)
        self.assertEqual(self.search()["counts"], {"all": 3, "analysis": 2, "qa": 1})
        self.assertEqual(self.qa.sessions, {})

    def test_source_day_and_state_filters_and_missing_parent(self):
        self.analysis("old")
        self.analysis("sim", source="simulated")
        self.analysis("unavailable", status="failed")
        self.ask("old", usage={"kind": "report", "qa": {"kept": 2, "replaced": 0, "fallback": False}})
        self.ask("old", outcome="partial")
        self.ask("sim", outcome="fallback")
        self.ask("sim", outcome="clarification")
        self.ask("sim", outcome="rule")
        self.ask("unavailable")
        self.ask("orphan")
        self.assertEqual(self.search(source="simulated")["counts"], {"all": 4, "analysis": 1, "qa": 3})
        self.assertEqual(self.search(day="2026-12-18")["counts"], {"all": 4, "analysis": 2, "qa": 2})
        self.assertEqual(self.search(source="simulated", day="2026-12-18")["total"], 0)
        self.assertEqual(self.search(source="real", status="completed", kind="qa")["rows"][0]["outcome"], "answered")
        self.assertEqual(self.search(status="partial")["total"], 2)
        self.assertEqual(self.search(status="fallback")["total"], 1)
        self.assertEqual(self.search(status="clarification")["total"], 1)
        self.assertEqual(self.search(status="rule")["total"], 1)
        self.assertEqual(self.search(status="failed")["total"], 1)
        self.assertEqual(self.search(kind="qa")["total"], 5)
        self.assertTrue(self.search(source="simulated")["rows"][0]["task"]["inputs"]["simulation"])

    def test_pagination_tie_breaker_and_new_qa_for_older_report(self):
        for i in range(60):
            self.analysis(f"web-{i:03d}")
        with self.tasks.connect() as db:
            db.execute("UPDATE tasks SET created_at='2001-01-01T00:00:00.123+00:00'")
            db.execute("UPDATE tasks SET created_at='2000-12-31T00:00:00.123+00:00' WHERE trace_id='web-000'")
        for _ in range(7):
            self.ask("web-000", question="走势")
        self.assertNotIn("web-000", {r["trace_id"] for r in self.tasks.recent()})
        first = self.search()
        self.assertEqual(first["total"], 67)
        self.assertEqual([r["round"] for r in first["rows"][:7]], list(range(7, 0, -1)))
        self.assertEqual(first["rows"][0]["qa_count"], 7)
        self.assertEqual(first["pages"], 4)
        self.assertEqual(len(first["rows"]), 20)
        self.analysis("new")
        self.ask("web-000", question="补充提问")
        with self.tasks.connect() as db:
            db.execute("UPDATE tasks SET created_at='2001-01-01T00:00:00.123+00:00' WHERE trace_id='new'")
        anchor = first["anchor"]
        pages = [first] + [self.search(page=i, anchor=anchor) for i in (2, 3, 4)]
        keys = [(r["trace_id"], r.get("request_id")) for p in pages for r in p["rows"]]
        self.assertEqual(len(set(keys)), 67)
        self.assertNotIn(("new", None), keys)
        self.assertEqual(self.search()["total"], 69)
        self.assertEqual(len(self.search(page=2000)["rows"]), 9)

    def test_generation_and_coverage_are_separate_from_completion(self):
        self.analysis("ordinary")
        self.analysis("local")
        self.tasks.finish_task("local", "completed", report_path=_PRIVATE,
                               result={"risk": {"valid_indicator_count": 5, "alert_level": 2},
                                       "report": {"reading": {"generation": "local"}}})
        self.ask("local", outcome="mixed")
        result = self.search(status="fallback")
        self.assertEqual(result["counts"], {"all": 2, "analysis": 1, "qa": 1})
        row, = self.search(status="fallback", kind="analysis")["rows"]
        self.assertEqual((row["trace_id"], row["status"], row["generation"]), ("local", "completed", "local"))
        self.assertEqual(self.search(status="completed")["total"], 2)
        self.assertEqual(self.search(status="partial")["total"], 2)

    def test_pending_unavailable_store_active_unsaved_and_no_session_leak(self):
        for trace in ("pending", "interrupted", "recoverable"):
            self.analysis(trace)
        self.qa.running["pending"] = self.ask("pending", outcome="pending")
        self.ask("interrupted", outcome="pending")
        req = self.ask("recoverable", outcome="pending")
        session = self.qa.open("recoverable")
        self.qa.unsaved["recoverable"] = (req, {"answer": _PRIVATE, "elapsed_ms": 999,
                                              "usage": {"kind": "report", "outcome": "answered"}}, [])
        self.assertEqual(self.search(status="running")["rows"][0]["trace_id"], "pending")
        self.assertEqual(self.search(status="failed", kind="qa")["total"], 2)
        protected = self.search(headers={**_HEADERS, "X-QA-Session": session}, status="partial")
        self.assertEqual(protected["rows"][0]["status"], "unsaved")
        self.assertEqual(protected["rows"][0]["elapsed_ms"], 999)
        self.assertNotIn(session, str(protected))
        self.qa.store.path.write_bytes(b"not a sqlite database")
        result = self.search()
        self.assertEqual(result["counts"], {"all": None, "analysis": 3, "qa": None})
        self.assertTrue(result["notice"])
        self.assertTrue(all(r["qa_count"] is None for r in result["rows"]))
        self.assertEqual(self.search(kind="qa")["total"], 0)

    def test_local_access_and_literal_search_terms(self):
        self.analysis("protected")
        self.ask("protected", "普通问题")
        self.ask("protected", "超过99%且_未触发")
        for headers in ({}, {**_HEADERS, "Origin": "https://example.invalid"},
                        {**_HEADERS, "Host": "example.invalid"}):
            self.assertEqual(self.client.post(_URL, headers=headers, json={}).status_code, 403)
        for invalid in ({"q": "q" * 2001}, {"kind": "all", "other": _PRIVATE},
                        {"q": _PRIVATE, "page": 0}, {"anchor": _PRIVATE}, {"day": "2026-02-31"}):
            result = self.client.post(_URL, json=invalid, headers=_HEADERS)
            self.assertEqual(result.status_code, 422)
            self.assertNotIn(_PRIVATE, result.text)
        self.assertEqual(self.search(q="%")["total"], 1)
        self.assertEqual(self.search(q="_")["total"], 1)
        self.assertEqual(self.search(q="' OR 1=1 --")["total"], 0)
