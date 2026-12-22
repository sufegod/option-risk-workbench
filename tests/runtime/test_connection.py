import asyncio
import os
import threading
import unittest
from unittest.mock import patch
from uuid import uuid4

from tests.runtime import test_web_tasks


class ConnectionTests(unittest.TestCase):
    setUp = test_web_tasks.WebTaskTests.setUp

    def test_receipt_lookup_and_idempotency(self):
        started, release = threading.Event(), threading.Event()

        async def hold(**kwargs):
            started.set()
            await asyncio.to_thread(release.wait, 5)

        before = self.client.get("/api/health")
        self.assertEqual(before.headers["cache-control"], "no-store")
        key = str(uuid4())
        url = "/api/submissions/" + key
        headers = {"X-Submission-ID": key}
        self.assertEqual(self.client.get(url).json(), {"trace_id": None})
        with patch("riskapp.runtime.workbench.tasks.provider_status", return_value={"configured": True}), \
                patch("riskapp.integrations.models.storage.remember"), \
                patch("riskapp.runtime.workbench.tasks.execute_task", side_effect=hold) as worker:
            try:
                posted = self.client.post("/api/tasks", json=self.body, headers=headers).json()
                self.assertTrue(started.wait(2))
                live = self.client.get("/api/health").json()
                self.assertEqual(live["instance_id"], before.json()["instance_id"])
                self.assertTrue(live["busy"])
                receipt = self.client.get(url)
                self.assertEqual(receipt.json(), {"trace_id": posted["trace_id"]})
                self.assertEqual(receipt.headers["cache-control"], "no-store")
                self.assertEqual(self.client.get(url, headers={"Origin": "https://other.test"}).status_code, 403)
                repeat = self.client.post("/api/tasks", json=self.body, headers=headers)
                self.assertEqual(repeat.json(), {**posted, "reused": True})
                conflict = self.client.post("/api/tasks", json={**self.body, "goal": "改动"}, headers=headers)
                self.assertEqual(conflict.status_code, 409)
                self.assertEqual(worker.call_count, 1)
                self.assertEqual(len(self.client.get("/api/tasks").json()), 1)
            finally:
                release.set()

    def test_interruption_is_limited_to_orphaned_web_tasks(self):
        from riskapp.runtime.records.tracing import TraceStore, _exited

        db = TraceStore()
        self.assertFalse(_exited(os.getpid()))
        db.queue_task("old", {}, "kimi")
        for key in ("dead", "alive", "ok"):
            db.queue_task(key, {}, "kimi", submission=(key, "hash"))
        db.finish_task("ok", "completed", result={})
        self.assertEqual(db.queue_task("duplicate", {}, "kimi", submission=("alive", "hash"))["trace_id"], "alive")
        with db.connect() as conn:
            conn.execute("UPDATE web_submissions SET owner_pid=1234567 WHERE trace_id!='alive'")
        with patch("riskapp.runtime.records.tracing._exited", side_effect=lambda pid, birth: pid == 1234567):
            db.close_interrupted()
            db.close_interrupted()
        self.assertEqual([db.status(k) for k in ("old", "dead", "alive", "ok")],
                         ["queued", "failed", "queued", "completed"])
        self.assertEqual(len(self.client.get("/api/tasks/dead/timeline").json()), 1)

    @unittest.skipUnless(os.name == "nt", "Windows 进程创建时间")
    def test_pid_reuse_and_unknown_identity(self):
        from riskapp.runtime.records.tracing import TraceStore, _birth_ms, _exited

        pid, birth = os.getpid(), _birth_ms()
        self.assertIsInstance(birth, int)
        self.assertFalse(_exited(pid, birth))
        self.assertTrue(_exited(pid, birth - 1000))
        with patch("riskapp.runtime.records.tracing._birth_ms", return_value=None):
            self.assertFalse(_exited(pid, birth - 1000))
        store = TraceStore()
        for key in ["reused", "live"]:
            store.queue_task(key, {}, "kimi", submission=(key, "fingerprint"))
        with store.connect() as db:
            db.execute("UPDATE web_submissions SET owner_birth_ms=owner_birth_ms-1000 WHERE trace_id='reused'")
        store.close_interrupted()
        self.assertEqual((store.status("reused"), store.status("live")), ("failed", "queued"))
