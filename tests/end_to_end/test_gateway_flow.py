"""仅测试 M28 业务入口、网关目录与归档边界。模型和网关使用受控响应。"""
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from riskapp.runtime.workbench import tasks as web_tasks
from riskapp.agent.executor import CASE, MARKET, REPORT, RISK, ExecutionError, execute_task
from riskapp.integrations.mcp.types import GatewayError
from riskapp.reports.archive import CASE_NAMES
from riskapp.runtime.records.tracing import TraceStore
from tools.support.agent_fakes import FixedGateway, fixed_narrator, fixed_planner


EXTERNAL = "ext_book__search_cases"
REQUIRED = [MARKET, RISK, REPORT]


def directory(tool, state):
    tools = [MARKET, RISK, CASE, REPORT, EXTERNAL]
    service = tool.split("__")[0]
    rows = {name.split("__")[0]: {"enabled": True, "status": "online"} for name in tools}
    if state in ("disabled", "unavailable"):
        rows[service] = {"enabled": state != "disabled", "status": state}
    return {
        "services": rows,
        "allowlist": [t for t in tools if state != "unauthorized" or t != tool],
        "tools": [t for t in tools if state == "online" or t != tool],
    }


class WorkbenchEntry(TestCase):
    def setUp(self):
        tmp = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, RISKAPP_DATA_DIR=str(tmp), RISK_DB_PATH=str(tmp / "tasks.sqlite3")))
        self.enterContext(patch.object(web_tasks, "provider_status", return_value={"configured": True}))
        self.enterContext(patch.object(web_tasks, "resolve_selection", return_value={"model": "test"}))
        self.enterContext(patch.object(web_tasks.models, "selection_names", return_value={}))
        self.worker = self.enterContext(patch.object(web_tasks, "execute_task"))
        self.freeze = self.enterContext(patch.object(web_tasks, "freeze_simulation"))
        app = FastAPI(lifespan=web_tasks.lifespan)
        app.include_router(web_tasks.router)
        self.client = self.enterContext(TestClient(app))
        self.payload = {"provider": "kimi", "workbench": {"market": "simulated", "scenario": "S01",
                                                           "strength": "standard"}}

    def test_missing_required_rejected_before_snapshot_or_worker(self):
        for tool in REQUIRED:
            for state, expected in (("disabled", "停用"), ("unauthorized", "未授权"), ("unavailable", "离线")):
                with self.subTest(tool=tool, state=state), \
                        patch("riskapp.agent.executor.GatewayClient.status", return_value=directory(tool, state)):
                    result = self.client.post("/api/tasks", json=self.payload)
                    self.assertEqual(result.status_code, 503)
                    self.assertIn(expected, result.json()["detail"])
                    self.assertIn(tool, result.json()["detail"])
                    self.assertNotIn(EXTERNAL, result.text)
        self.assertEqual(self.client.get("/api/tasks").json(), [])
        self.worker.assert_not_called()
        self.freeze.assert_not_called()

    def test_gateway_error_does_not_disclose_error_body(self):
        with patch("riskapp.agent.executor.GatewayClient.status", side_effect=GatewayError("private-probe-1234")):
            result = self.client.post("/api/tasks", json=self.payload)
        self.assertEqual(result.status_code, 503)
        self.assertIn("网关", result.json()["detail"])
        self.assertNotIn("private-probe", result.text)
        self.freeze.assert_not_called()
        self.worker.assert_not_called()


class OptionalCase(IsolatedAsyncioTestCase):
    def setUp(self):
        self.store = TraceStore(Path(self.enterContext(TemporaryDirectory())) / "tasks.sqlite3")

    async def run_task(self, trace, gw, plan=None):
        return await execute_task(
            trace_id=trace, as_of="2024-08-06", source="real", data_id="day-market-snapshot-1",
            gateway=gw, store=self.store, provider="offline", planner=plan or fixed_planner(),
            narrator=fixed_narrator,
        )

    async def test_unavailable_or_unapproved_tool_never_sent_to_model(self):
        for state in ("disabled", "unauthorized", "unavailable"):
            raw = directory(CASE, state)
            gw = FixedGateway()
            gw.status = AsyncMock(return_value=raw)
            gw.list_tools = AsyncMock(return_value=[{"name": name, "description": "untrusted payload"}
                                                    for name in raw["tools"]])

            async def plan(provider, **payload):
                self.assertEqual([t["name"] for t in payload["catalog"]], REQUIRED)
                self.assertEqual(payload["required_tools"], REQUIRED)
                self.assertNotIn(EXTERNAL, str(payload))
                self.assertNotIn("untrusted payload", str(payload))
                return await fixed_planner()(provider, **payload)

            task = await self.run_task("skipped-" + state, gw, plan)
            self.assertEqual(task["status"], "partial")
            report = task["result"]["report"]
            self.assertEqual(report["alert_level"], 2)
            self.assertEqual(report["case"]["status"], state)
            self.assertIn(CASE_NAMES[state], report["case"]["reason"])
            self.assertEqual(report["case"]["matches"], [])
            self.assertEqual([t["tool"] for t in gw.calls], REQUIRED)
            self.assertIn("跳过", report["analysis"]["skill_reasons"]["case_review"])

    async def test_no_market_alert_never_claims_service_failure(self):
        for level, outcome in ((None, "unevaluable"), (0, "no_alert")):
            gw = FixedGateway(level, omit_case=True)
            gw.status = AsyncMock(return_value=directory(CASE, "disabled"))
            task = await self.run_task("no-alert-" + outcome, gw)
            self.assertEqual(task["result"]["report"]["case"]["status"], outcome)
            gw.status.assert_not_awaited()
            self.assertEqual([t["tool"] for t in gw.calls], REQUIRED)

    async def test_permissions_changed_between_planning_and_call(self):
        for state, failure in (("unauthorized", "denied"), ("disabled", "offline"), ("unavailable", "offline")):
            gw = FixedGateway(case=failure)
            gw.status = AsyncMock(return_value=directory(CASE, state))
            task = await self.run_task("changed-" + state, gw)
            self.assertEqual(task["status"], "partial")
            self.assertEqual(task["result"]["report"]["case"]["status"], state)
            self.assertEqual(task["result"]["report"]["alert_level"], 2)
        gw = FixedGateway(case="denied")
        gw.status = AsyncMock(return_value=directory(CASE, "online"))
        with self.assertRaisesRegex(ExecutionError, "白名单"):
            await self.run_task("unexpected-denial", gw)
        self.assertNotIn(REPORT, [t["tool"] for t in gw.calls])

    async def test_essential_tool_removed_after_preflight(self):
        for missing in REQUIRED:
            gw = FixedGateway()
            gw.list_tools = AsyncMock(return_value=[{"name": t} for t in directory(missing, "disabled")["tools"]])
            planner = AsyncMock()
            with self.assertRaisesRegex(ExecutionError, missing):
                await self.run_task("removed-" + missing, gw, planner)
            planner.assert_not_awaited()
            self.assertEqual(gw.calls, [])
