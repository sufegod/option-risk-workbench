"""模型名称随任务和报告保存。使用临时库、合成场景及受控模型回复。"""
import asyncio
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from riskapp.integrations.models import client as models
from riskapp.integrations.models import storage as model_store
from riskapp.runtime.workbench import tasks as web_tasks
from riskapp.agent.executor import REPORT, execute_task
from riskapp.reports.archive import archive_report, model_identity
from riskapp.runtime.records.tracing import TraceStore
from tests.reports.test_narrative import Gateway, example
from tools.support.agent_fakes import fixed_planner


CHOICE = {"provider": "local_abcdef0123456789", "model": "fixture", "reasoning_effort": "high"}
NAMES = {"provider_name": "演示账户", "model_name": "当时的模型名称"}


class ArchivingGateway(Gateway):
    async def call(self, request):
        response = await super().call(request)
        if request.tool == REPORT:
            response.payload["report_path"] = archive_report(response.payload["report"])
        return response


class HistoryTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, RISKAPP_DATA_DIR=str(self.root),
                                     RISK_DB_PATH=str(self.root / "tasks.sqlite3")))
        self.enterContext(patch.object(models, "ACCESS_FILE", self.root / "unused.json"))
        self.names = self.enterContext(patch.object(models, "selection_names", return_value=dict(NAMES)))
        self.remember = self.enterContext(patch.object(model_store, "remember"))
        self.enterContext(patch.object(web_tasks, "provider_status", return_value={"configured": True}))
        for module in (web_tasks, models):
            self.enterContext(patch.object(module, "resolve_selection", return_value=dict(CHOICE)))
        self.app = FastAPI(lifespan=web_tasks.lifespan)
        self.app.include_router(web_tasks.router)

    def test_queued_identity_survives_account_change_and_reopening(self):
        risk, _ = example()
        gateway = ArchivingGateway(risk, False)
        self.enterContext(patch.object(web_tasks, "freeze_simulation", return_value=("m17-simulated-test", risk)))
        self.enterContext(patch("riskapp.agent.executor.GatewayClient", return_value=gateway))

        async def planner(provider, *, model, reasoning_effort, **settings):
            reply = await fixed_planner()(provider, **settings)
            reply.actual_model = "fixture-2026"
            return reply

        async def narrator(provider, *, model, reasoning_effort, evidence):
            self.assertNotIn(NAMES["provider_name"], str(evidence))
            return SimpleNamespace(text="{}", total_tokens=5, actual_model="fixture-2026")

        self.enterContext(patch("riskapp.agent.executor.generate_plan", planner))
        self.enterContext(patch("riskapp.agent.executor.generate_report_text", narrator))
        body = {**CHOICE, "workbench": {"market": "simulated", "scenario": "S02",
                                        "strength": "strong", "portfolio": "P02"}}
        with TestClient(self.app) as client:
            # 请求不能伪造服务器已确认的账户名称。
            self.assertEqual(client.post("/api/tasks", json={**body, **NAMES}).status_code, 422)
            self.remember.assert_not_called()
            response = client.post("/api/tasks", json=body)
            self.assertEqual(response.status_code, 202)
            self.remember.assert_called_once_with(CHOICE)
            url = "/api/tasks/" + response.json()["trace_id"]
            self.assertIn("event: done", client.get(url + "/events").text)
            self.names.assert_called_once_with(CHOICE["provider"], CHOICE["model"])
            report = client.get(url + "/report.json").json()
            md = client.get(url + "/report.md").text
        # 新会话已无法查到原账户。历史展示和下载均不应再依赖当前配置。
        self.names.side_effect = AssertionError("读取历史时不应访问模型目录")
        with TestClient(self.app) as client:
            task = client.get(url).json()
            self.assertEqual(task["status"], "completed")
            self.assertEqual(client.get("/api/tasks").json()[0]["inputs"], task["inputs"])
            self.assertEqual(client.get(url + "/report.json").json(), report)
            self.assertEqual(client.get(url + "/report.md").text, md)
        analysis = report["analysis"]
        for prop, value in NAMES.items():
            for row in (task["inputs"], task["result"], analysis):
                self.assertEqual(row[prop], value)
            self.assertIn(value, md)
        self.assertEqual(analysis["provider"], CHOICE["provider"])
        self.assertEqual(analysis["requested_model"], CHOICE["model"])
        self.assertEqual(analysis["reasoning_effort"], CHOICE["reasoning_effort"])
        self.assertEqual([c["actual_model"] for c in analysis["model_calls"]], ["fixture-2026"] * 2)
        self.assertIn("fixture-2026", md)

    def test_direct_execution_saves_names_even_if_planning_fails(self):
        async def broken(*args, **kwargs):
            raise models.ModelAccessError("模拟失败")

        from riskapp.agent.executor import ExecutionError
        from tools.support.agent_fakes import FixedGateway
        store = TraceStore()
        with self.assertRaisesRegex(ExecutionError, "模拟失败"):
            asyncio.run(execute_task(trace_id="m17-direct", as_of="2026-11-30", source="simulated",
                                     data_id="m17-direct-test", store=store, gateway=FixedGateway(),
                                     planner=broken, **CHOICE))
        for prop, value in NAMES.items():
            self.assertEqual(store.get_task("m17-direct")["inputs"][prop], value)

    def test_failed_preference_write_preserves_accepted_task_and_legacy_inputs(self):
        self.remember.side_effect = OSError("受控写入错误")
        self.enterContext(patch.object(web_tasks, "load_snapshot", return_value={"as_of": "2026-11-30",
                                                                                "source": "real"}))
        self.enterContext(patch.object(web_tasks, "execute_task", side_effect=RuntimeError("受控启动失败")))
        self.enterContext(patch.object(web_tasks, "check_analysis_tools"))
        with TestClient(self.app) as client:
            store = self.app.state.traces
            legacy = {"provider": "kimi", "goal": "历史分析"}
            store.start_task("legacy", legacy, "kimi")
            store.finish_task("legacy", "completed")
            response = client.post("/api/tasks", json={**CHOICE, "data_id": "m17-local-test"})
            self.assertEqual(response.status_code, 202)
            trace = response.json()["trace_id"]
            self.assertIn("event: done", client.get(f"/api/tasks/{trace}/events").text)
            self.assertEqual(store.get_task(trace)["inputs"]["provider_name"], NAMES["provider_name"])
            self.assertIn("preference", [e["event_type"] for e in store.events(trace)])
            self.assertEqual(client.get("/api/tasks/legacy").json()["inputs"], legacy)

    def test_report_identity_handles_legacy_and_custom_names(self):
        old = {"provider": "kimi", "requested_model": "fixture"}
        self.assertEqual(model_identity(old), "厂商 kimi，请求模型 fixture")
        updated = dict(old, provider_name="![提示](url)", model_name="新版")
        self.assertNotIn("![提示](url)", model_identity(updated))
        self.assertIn("新版（fixture）", model_identity(updated))
