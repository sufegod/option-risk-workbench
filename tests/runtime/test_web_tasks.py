import asyncio
import json
import os
import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from fastapi.testclient import TestClient

from riskapp.app import app
from riskapp.market.snapshots import save_snapshot
from riskapp.reports.archive import report_directory


class WebTaskTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch("riskapp.runtime.workbench.tasks.check_analysis_tools"))
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {"RISKAPP_DATA_DIR": str(self.root),
                               "RISK_DB_PATH": str(self.root / "tasks.sqlite3")}))
        self.client = self.enterContext(TestClient(app))
        snap = {"as_of": "2026-11-13", "source": "simulated", "underlying": "510050", "rows": [{"iv": .2}],
                "provider": "unit", "units": {"iv": "decimal"}, "quality": {"status": "test"}}
        self.ref = save_snapshot(snap)
        self.old_ref = save_snapshot({**snap, "as_of": "2026-11-12"})
        (self.root / "scenarios.json").write_text(json.dumps({"normal": self.ref}))
        self.body = {"data_id": self.ref, "provider": "kimi", "goal": "测试综合分析", "mode": "comprehensive"}

    def test_manifest_and_latest_real_version(self):
        real = {"source": "real", "as_of": "2026-11-12", "rows": [{"iv": .13}], "provider": "unit",
                "underlying": "510050", "units": {"iv": "decimal"}, "quality": {"status": "test"}}
        save_snapshot(real)
        latest = save_snapshot({**real, "rows": [{"iv": .14}]})
        rows = self.client.get("/api/samples").json()
        self.assertEqual([row["data_id"] for row in rows], [self.ref, latest])
        self.assertEqual(rows[0]["scenario"], "normal")

    def test_async_task_replay_download_and_durable_history(self):
        proceed = threading.Event()
        async def controlled(store, trace_id, provider, **inputs):
            store.start_task(trace_id, inputs, provider)
            store.event(trace_id, "plan", "accepted")
            await asyncio.to_thread(proceed.wait, 5)
            directory = report_directory(trace_id)
            directory.mkdir(parents=True)
            (directory / "report.json").write_text(json.dumps({"trace_id": trace_id}))
            (directory / "report.md").write_text("模拟报告", encoding="utf-8")
            path = (directory / "report.json").relative_to(self.root).as_posix()
            store.event(trace_id, "task", "completed")
            store.finish_task(trace_id, "completed", report_path=path, result={"data_id": inputs["data_id"]})

        with patch("riskapp.runtime.workbench.tasks.provider_status", return_value={"configured": True}), \
             patch("riskapp.runtime.workbench.tasks.execute_task", controlled):
            submit = self.client.post("/api/tasks", json=self.body)
            self.assertEqual(submit.status_code, 202)
            trace = submit.json()["trace_id"]
            url = "/api/tasks/" + trace
            detail = self.client.get(url).json()
            self.assertIn(detail["status"], {"queued", "running"})
            self.assertEqual(detail["inputs"]["as_of"], "2026-11-13")
            self.assertEqual(detail["inputs"]["source"], "simulated")
            self.assertEqual(self.client.get(url + "/report.md").status_code, 404)
            proceed.set()
            stream = self.client.get(url + "/events")
            self.assertIn("text/event-stream", stream.headers["content-type"])
            events = self.client.get(url + "/timeline").json()
            self.assertEqual([e["event_type"] for e in events], ["plan", "task"])
            self.assertEqual(stream.text.count("event: trace"), 2)
            self.assertIn('event: done\ndata: {"status": "completed"}', stream.text)
            resume = self.client.get(url + "/events", headers={"Last-Event-ID": str(events[0]["event_id"])})
            self.assertEqual(resume.text.count("event: trace"), 1)
            self.assertIn(f'id: {events[1]["event_id"]}\n', resume.text)
            self.assertEqual(self.client.get(url + "/report.json").json()["trace_id"], trace)
            self.assertEqual(self.client.get(url + "/report.md").content.decode(), "模拟报告")
        with TestClient(app) as reopened:
            self.assertEqual(reopened.get("/api/tasks").json()[0]["trace_id"], trace)
            self.assertEqual(reopened.get(url).json()["status"], "completed")

    def test_submission_preconditions_and_startup_failure(self):
        with patch("riskapp.runtime.workbench.tasks.provider_status", return_value={"configured": False}):
            self.assertEqual(self.client.post("/api/tasks", json={**self.body, "provider": "gpt"}).status_code, 503)
        with patch("riskapp.runtime.workbench.tasks.provider_status", return_value={"configured": True}):
            self.assertEqual(self.client.post("/api/tasks", json={**self.body, "source": "real"}).status_code, 422)
            self.assertEqual(self.client.post("/api/tasks", json={**self.body, "data_id": "missing"}).status_code, 404)
            self.assertEqual(self.client.post("/api/tasks", json=self.body, headers={"origin":"https://other"}).status_code, 403)
            self.assertEqual(self.client.get("/api/tasks").json(), [])
            with patch("riskapp.runtime.workbench.tasks.execute_task", side_effect=RuntimeError("测试启动失败")):
                trace = self.client.post("/api/tasks", json=self.body).json()["trace_id"]
                url = "/api/tasks/" + trace
                self.assertIn('event: done\ndata: {"status": "failed"}', self.client.get(url + "/events").text)
                self.assertEqual(self.client.get(url).json()["status"], "failed")
            self.assertEqual(self.client.get("/api/tasks/absent/events").status_code, 404)
