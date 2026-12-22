"""为记录回归与页面复演提供同一套本地问答接口、模型替身和临时存储。"""
import json
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from fastapi.testclient import TestClient

from riskapp.integrations.models import client as models
from riskapp.qa import orchestrator as report_qa
from riskapp.app import app
from tools.support.qa_positions import fixture

_MODEL = {"provider": "original", "model": "offline", "reasoning_effort": "medium"}
_HEADERS = {"X-Report-QA": "local"}
_REPORT = "本次报告使用什么模型？"
_SECRET = "sk-test-DO-NOT-RETURN"


def reply(obj, total=17):
    return models.ModelReply(**_MODEL, actual_model="offline-v1", actual_effort="medium",
                             text=json.dumps(obj, ensure_ascii=False), latency_ms=7, input_tokens=11,
                             output_tokens=6, reasoning_tokens=1, total_tokens=total)


class QARecordFixture(unittest.TestCase):
    """隔离任务库和问答库，封装报告创建、提问和只读回查。"""

    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, RISKAPP_DATA_DIR=str(self.root),
                                     RISK_DB_PATH=str(self.root / "tasks.sqlite3")))
        self.client = self.enterContext(TestClient(app, base_url="http://127.0.0.1"))
        self.qa, self.tasks = app.state.report_qa, app.state.traces
        self.trace = "web-" + uuid4().hex
        self.url = self.create_report(self.trace)
        self.headers = {**_HEADERS, "X-QA-Session": self.qa.open(self.trace)}
        self.report = fixture() | {"model": "offline", "triggers": [], "case": {}}
        self.enterContext(patch.object(report_qa, "_report", return_value=self.report))
        self.enterContext(patch.object(report_qa, "_binding", return_value=(_MODEL, "offline-v1")))
        self.model = self.enterContext(patch.object(models, "_complete", new_callable=AsyncMock))
        self.gateway = self.enterContext(patch("riskapp.qa.analysis.GatewayClient"))
        self.tool = self.gateway.return_value.call_qa = AsyncMock()

    def create_report(self, trace):
        self.tasks.start_task(trace, {"data_id": "shared", "as_of": "2026-11-30", **_MODEL}, "original")
        self.tasks.finish_task(trace, "completed", report_path="report.json",
                               result={"report": {"narrative": "报告原文"}, "model_calls": [{"model": "offline"}]})
        return "/api/report-qa/" + trace

    def ask(self, q, key=None):
        data = {"question": q, "request_id": key or str(uuid4())}
        response = self.client.post(self.url + "/ask", headers=self.headers, json=data)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertNotIn(_SECRET, response.text)
        return next(r for r in response.json()["rows"] if r["request_id"] == data["request_id"])

    def read(self, url=None):
        result = self.client.get(url or self.url, headers=_HEADERS)
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.headers["cache-control"], "no-store")
        self.assertNotIn(_SECRET, result.text)
        return result.json()["rows"]

    def fingerprint(self):
        return self.tasks.get_task(self.trace), self.tasks.events(self.trace), self.tasks.recent(50)
