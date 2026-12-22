"""Q13 使用临时 YAML、双层本机 MCP 及隔离数据库。仅替换归档正文和耗时的金融计算。"""
import asyncio
import os
import secrets
import sqlite3
import threading
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import Mock, patch
from uuid import uuid4

import httpx
import yaml
from starlette.responses import Response

from riskapp.integrations.mcp.gateway import build_gateway
from riskapp.integrations.mcp.management import Directory
from riskapp.integrations.mcp.client import DirectoryUpdate, GatewayClient, discover, session
from riskapp.integrations.mcp.qa_tools import HISTORY, QA_TOOL_DETAILS, SCENARIO, QAError
from riskapp.runtime.launcher.stack import DesktopStack
from riskapp.qa.records.storage import QAStore
from riskapp.integrations.mcp.services import build_service
from riskapp.agent.skill_loader import REPORT, RISK, TOOL_DETAILS
from riskapp.runtime.records.tracing import TraceStore
from tools.support.mcp_server import serve

HIST_PARAMS = {"operation": "similar", "metrics": ["rr25_change"], "period": "months", "count": 12}
SIM_PARAMS = {"quantities": [[1, -1]]}
SECRET = "private-marker-not-for-audit"


class QAGatewayTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        if parent := os.getenv("QA_GATEWAY_EVIDENCE_DIR"):
            self.root = Path(parent) / self._testMethodName
            self.root.mkdir(parents=True)
        else:
            self.root = Path(self.enterContext(TemporaryDirectory()))
        self.store = TraceStore(self.root / "tasks.sqlite3")
        self.audit = self.root / "qa_audit.sqlite3"
        self.qa_store = QAStore(self.root / "report_qa.sqlite3")
        self.key, self.inner = secrets.token_hex(20), secrets.token_hex(20)
        self.context = {"trace_id": "web-" + uuid4().hex, "request_id": str(uuid4()), "data_id": "mkt-test-snapshot"}
        trace, data = self.context["trace_id"], self.context["data_id"]
        self.store.start_task(trace, {"data_id": data})
        self.store.finish_task(trace, "completed", result={"data_id": data})
        self.qa_store.begin(trace, self.context["request_id"], SECRET)
        self.before = self.snapshot()
        self.writers = [self.enterContext(patch.object(TraceStore, method, side_effect=AssertionError(method)))
                        for method in ("start_task", "queue_task", "save_plan", "event", "finish_task")]
        self.enterContext(patch.dict(os.environ, RISKAPP_DATA_DIR=str(self.root),
                                     RISK_DB_PATH=str(self.store.path), RISK_SERVICE_KEY=self.inner))
        self.report = self.enterContext(patch("riskapp.qa.evidence.cards._report", return_value={"data_id": data}))
        self.history = self.enterContext(patch("riskapp.qa.calculations.history.history_stats", return_value={"hits": 3}))
        self.compare = self.enterContext(patch("riskapp.qa.calculations.scenario.scenario_compare", return_value={"net": 22}))
        self.services, self.urls = {}, {}
        for name in ("market", "risk", "case", "report"):
            self.services[name] = build_service(name)
            self.urls[name] = await self.enterAsyncContext(serve(self.services[name]))
        self.config = self.root / "gateway.yaml"
        self.write_config()
        self.gateway = build_gateway(self.config, self.key, self.store, self.inner)
        self.url = await self.enterAsyncContext(serve(self.gateway))
        self.client = GatewayClient(self.url, self.key)
        self.qa_url = self.url.removesuffix("/mcp") + "/qa/mcp"

    def write_config(self, *, legacy=False):
        allowed = list(TOOL_DETAILS)
        if not legacy:
            allowed.extend(QA_TOOL_DETAILS)
        self.config.write_text(yaml.safe_dump({
            "services": {name: {"url": url, "timeout": 5} for name, url in self.urls.items()},
            "allowlist": allowed,
        }), encoding="utf8")

    def snapshot(self):
        with self.store.connect() as db:
            return [list(map(tuple, db.execute(f"SELECT * FROM {name}"))) for name in ("tasks", "trace_events")]

    def events(self):
        with closing(sqlite3.connect(self.audit.as_uri() + "?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            return [dict(row) for row in db.execute("SELECT * FROM qa_tool_events ORDER BY event_id")]

    async def asyncTearDown(self):
        for writer in self.writers:
            writer.assert_not_called()
        self.assertEqual(self.snapshot(), self.before)
        if self.audit.is_file():
            for marker in (SECRET, self.key, self.inner, "quantities", "rr25_change"):
                self.assertNotIn(marker.encode(), self.audit.read_bytes())
            for event in self.events():
                self.assertNotEqual(event["status"], "running")
                self.assertIsNone(event["ticket_digest"])
                self.assertGreaterEqual(event["elapsed_ms"], 0)

    async def call(self, tool=HISTORY, client=None, **kw):
        request = self.context | {"params": HIST_PARAMS if tool == HISTORY else SIM_PARAMS} | kw
        return await (client or self.client).call_qa(tool, **request)

    async def edit(self, *, disabled=(), revoked=(), case_timeout=5):
        state = await self.client.status()
        items = {
            name: {"enabled": name not in disabled, "timeout": case_timeout if name == "case" else 5,
                   "allowed": [key for key in (*TOOL_DETAILS, *QA_TOOL_DETAILS)
                               if key.startswith(name + "__") and key not in revoked]}
            for name in self.urls
        }
        return await self.client.configure(DirectoryUpdate(revision=state["revision"], services=items))

    async def names(self):
        return {t.name for t in await discover(self.qa_url, headers=self.client.headers())}

    async def test_independent_grants_and_legacy_startup(self):
        self.assertEqual(await self.names(), set(QA_TOOL_DETAILS))
        self.assertEqual({t["name"] for t in await self.client.list_tools()}, set(TOOL_DETAILS))
        self.assertEqual(await self.call(), {"hits": 3})
        self.assertEqual(await self.call(SCENARIO), {"net": 22})
        self.history.assert_called_once_with(self.report.return_value, HIST_PARAMS)
        self.history.return_value = {"daily": ["1" * 1024] * 300}
        self.assertEqual(await self.call(), self.history.return_value)
        self.assertTrue(all(e["status"] == "ok" and e["request_id"] == self.context["request_id"]
                            and e["data_id"] == self.context["data_id"] for e in self.events()))
        state = await self.edit(revoked=[HISTORY, RISK])
        self.assertEqual(await self.names(), {SCENARIO})
        self.assertNotIn(RISK, {t["name"] for t in await self.client.list_tools()})
        view = Directory.model_validate(state).public(self.url)
        by_alias = {tool["name"]: tool for svc in view["services"] for tool in svc["tools"]}
        self.assertTrue(by_alias[SCENARIO]["available"])
        self.assertEqual(by_alias[SCENARIO]["scope"], "qa")
        self.assertEqual(by_alias[RISK]["reason"], "工具未授权")
        self.assertEqual(by_alias[HISTORY]["reason"], "工具未授权")
        with self.assertRaisesRegex(QAError, "未授权"):
            await self.call()
        self.assertEqual(self.history.call_count, 2)
        self.assertEqual(await self.call(SCENARIO), {"net": 22})
        await self.edit(disabled=["risk"])
        with self.assertRaisesRegex(QAError, "暂不可用"):
            await self.call(SCENARIO)
        self.assertEqual([e["status"] for e in self.events()][-3:], ["denied", "ok", "unavailable"])
        self.write_config(legacy=True)
        await self.client.check()
        self.assertEqual(await self.names(), set())
        self.assertEqual({t["name"] for t in await self.client.list_tools()}, set(TOOL_DETAILS))

        async def old_process(*args, **kwargs):
            rows = await discover(*args, **kwargs)
            return [t for t in rows if t.name not in ("history_stats", "scenario_compare")]

        self.write_config()
        with patch("riskapp.integrations.mcp.gateway.discover", side_effect=old_process):
            state = await self.client.check()
        self.assertEqual(await self.names(), set())
        self.assertEqual(set(state["tools"]), set(TOOL_DETAILS))
        stack = DesktopStack(self.config, 58775, 58776, Mock(), threading.Event())
        with patch.object(stack, "_alive", return_value=True), patch("riskapp.runtime.launcher.stack._get", return_value=state):
            self.assertTrue(stack._probe("gateway", 58775))
            self.assertEqual(stack.expected, set(TOOL_DETAILS))
            state["tools"].remove(RISK)
            self.assertFalse(stack._probe("gateway", 58775))

    async def test_refuse_wrong_scope_raw_service_and_unbound_requests(self):
        with patch("riskapp.integrations.mcp.gateway.invoke") as formal, patch("riskapp.integrations.mcp.gateway.Directory.external_call") as external:
            for tool in (REPORT, RISK, "ext_demo__lookup"):
                with self.assertRaisesRegex(QAError, "未授权"):
                    await self.call(tool)
            raw = {"qa": {**self.context, "tool": HISTORY, "params": HIST_PARAMS}}
            async with session(self.url, headers=self.client.headers()) as client:
                self.assertTrue((await client.call_tool(HISTORY, raw)).isError)
                self.assertTrue((await client.call_tool(REPORT, raw)).isError)
            formal.assert_not_awaited()
            external.assert_not_awaited()
        async with session(self.urls["case"], headers={"Authorization": "Bearer " + self.inner}) as client:
            for meta in (None, {"qa_ticket": "a" * 64}):
                reply = await client.call_tool("history_stats", raw, meta=meta)
                self.assertTrue(reply.isError)
                self.assertEqual(reply.structuredContent["status"], "denied")
        self.assertEqual([e["status"] for e in self.events()], ["denied"] * 5)
        with patch("riskapp.integrations.mcp.gateway.invoke_qa") as downstream:
            for tool, params in ((HISTORY, {**HIST_PARAMS, "query": SECRET}), (HISTORY, {**HIST_PARAMS, "count": 501}),
                                 (SCENARIO, {"quantities": [[True]]}), (SCENARIO, {**SIM_PARAMS, "path": SECRET})):
                with self.assertRaisesRegex(QAError, "参数"):
                    await self.call(tool, params=params)
            downstream.assert_not_awaited()
        for mismatch in ({"trace_id": "another"}, {"request_id": str(uuid4())}, {"data_id": "another"}):
            with self.assertRaisesRegex(QAError, "核对"):
                await self.call(**mismatch)
        self.qa_store.clear(self.context["trace_id"])
        with self.assertRaisesRegex(QAError, "核对"):
            await self.call()
        self.assertFalse(self.qa_store.rows(self.context["trace_id"]))
        self.report.assert_not_called()
        self.history.assert_not_called()
        self.compare.assert_not_called()

    async def test_auth_errors_failed_handler_and_no_fallback(self):
        for key in ("", "bad-key"):
            with self.assertRaisesRegex(QAError, "认证"):
                await self.call(client=GatewayClient(self.url, key))
        with (patch.object(self.services["case"], "expected", b"Bearer changed"),
              self.assertRaisesRegex(QAError, "认证")):
            await self.call()
        with (patch.object(self.services["case"], "app", Response(SECRET, status_code=503)),
              self.assertRaisesRegex(QAError, "暂不可用")):
            await self.call()
        self.history.assert_not_called()
        self.history.side_effect = RuntimeError(SECRET)
        with self.assertRaisesRegex(QAError, "计算失败"):
            await self.call()
        self.compare.assert_not_called()
        self.assertEqual([e["status"] for e in self.events()], ["auth", "auth", "auth", "unavailable", "failed"])
        self.assertTrue(all(e["trace_id"] is None for e in self.events()[:2]))
        self.assertEqual(await self.call(SCENARIO), {"net": 22})

    async def test_timeout_concurrency_and_healthy_formal_service(self):
        running, release = threading.Event(), threading.Event()

        def slow(*args):
            running.set()
            release.wait(20)
            return {"hits": 4}

        self.history.side_effect = slow
        await self.edit(case_timeout=1.5)
        worker = asyncio.create_task(self.call())
        try:
            self.assertTrue(await asyncio.to_thread(running.wait, 5))
            with self.assertRaisesRegex(QAError, "超时"):
                await worker
            self.assertEqual(self.events()[-1]["status"], "timeout")
            # 恢复常规超时，下一次请求应显式报告占用，不依赖机器的网络延迟。
            await self.edit()
            with self.assertRaisesRegex(QAError, "正在计算"):
                await self.call()
            self.assertEqual(self.events()[-1]["status"], "busy")
            self.assertEqual(await self.call(SCENARIO), {"net": 22})
            self.assertEqual({t["name"] for t in await self.client.list_tools()}, set(TOOL_DETAILS))
            async with httpx.AsyncClient(trust_env=False, timeout=2) as http:
                response = await http.get(self.urls["case"].replace("/mcp", "/internal/health"),
                                          headers={"Authorization": "Bearer " + self.inner})
                self.assertEqual(response.json()["status"], "ok")
        finally:
            release.set()
            await asyncio.gather(worker, return_exceptions=True)
        self.assertEqual(self.history.call_count, 1)

    async def test_audit_failure_isolated_from_formal_catalog(self):
        self.audit.mkdir()
        with self.assertRaisesRegex(QAError, "记录暂时无法保存"):
            await self.call()
        self.history.assert_not_called()
        self.assertEqual({t["name"] for t in await self.client.list_tools()}, set(TOOL_DETAILS))
