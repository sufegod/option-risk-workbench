"""隔离网关、临时 YAML 和 SQLite，覆盖网页至鉴权网关的真实 ASGI 请求。"""
import asyncio
import json
import os
import unittest
from functools import partial, wraps
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import httpx
import yaml
from fastapi import FastAPI
from mcp.types import Tool

from riskapp.integrations.mcp.contracts import ToolRequest
from riskapp.integrations.mcp.gateway import build_gateway, read_config
from riskapp.integrations.mcp.management import router
from riskapp.integrations.mcp.client import GatewayClient
from riskapp.integrations.mcp.types import GatewayResult
from riskapp.agent.skill_loader import MARKET, REPORT, TOOL_DETAILS
from riskapp.runtime.records.tracing import TraceStore

GATEWAY = "http://127.0.0.1:18770/mcp"
PRIVATE = "private-test-marker"
API = "/api/gateway"
TIMES = {"market": 0.5, "risk": 120, "case": 12, "report": 17}


def with_gateway(test):
    # MCP 管理器要求在同一个协程中进入和退出生命周期。
    @wraps(test)
    async def run(self):
        async with self.gateway.router.lifespan_context(self.gateway):
            await test(self)
    return run


class GatewayAdminTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        folder = Path(self.enterContext(TemporaryDirectory()))
        self.path = folder / "custom.yaml"
        self.urls = {name: f"http://localhost:{port}/mcp" for port, name in enumerate(TIMES, start=18771)}
        self.data = {"services": {name: {"url": url, "timeout": 10} for name, url in self.urls.items()},
                     "allowlist": list(TOOL_DETAILS)}
        self.write_config()
        self.enterContext(patch.dict(os.environ, GATEWAY_URL=GATEWAY, GATEWAY_API_KEY="outer-test-key"))
        self.discover = self.enterContext(patch("riskapp.integrations.mcp.gateway.discover", side_effect=self.discover_tools))
        self.invoke = self.enterContext(patch("riskapp.integrations.mcp.gateway.invoke"))
        gateway = build_gateway(self.path, "outer-test-key", TraceStore(folder / "traces.db"), "inner-test-key")
        self.gateway = gateway.app
        transport = httpx.ASGITransport(app=gateway)
        self.direct = await self.enterAsyncContext(httpx.AsyncClient(transport=transport, base_url=GATEWAY[:-4]))
        web = FastAPI()
        web.include_router(router)
        self.web = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=web), base_url="http://127.0.0.1:8765",
            headers={"X-Workbench-Action": "manage"}))
        # 保留真实 HTTP 序列化、网关鉴权和 MCP 报文，只将本机套接字换为 ASGI 传输。
        self.http = self.enterContext(patch("riskapp.integrations.mcp.client.httpx.AsyncClient",
                                            side_effect=partial(httpx.AsyncClient, transport=transport)))
        self.original = self.path.read_bytes()
        self.update = {"revision": sha256(self.original).hexdigest(), "timeouts": TIMES}

    def write_config(self):
        self.path.write_text(yaml.safe_dump(self.data, sort_keys=False), encoding="utf-8")

    async def discover_tools(self, url, *, headers, timeout):
        self.assertEqual(headers, {"Authorization": "Bearer inner-test-key"})
        service = next(name for name, target in self.urls.items() if target == url)
        names = [alias.split("__")[1] for alias in TOOL_DETAILS if alias.startswith(service + "__")]
        return [Tool(name=name, description=PRIVATE, inputSchema={}) for name in names + [PRIVATE]]

    async def status(self):
        response = await self.web.get(API + "/status")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["cache-control"], "no-store")
        for secret in (PRIVATE, "outer-test-key", "inner-test-key", "custom.yaml"):
            self.assertNotIn(secret, response.text)
        return response.json()

    @with_gateway
    async def test_discovery_rejects_business_arguments_and_remote_addresses(self):
        before = await self.status()
        probe = {"name": "ext_docs", "url": "http://127.0.0.1:18789/mcp", "auth": "bearer",
                 "label": "资料服务", "token": PRIVATE, "timeout": 10}
        for route, payload in (
            ("/probe", dict(probe, arguments={"n": 10})),
            ("/probe", dict(probe, url="https://example.org/mcp")),
            ("/probe", dict(probe, url="http://localhost:8765/mcp?token=" + PRIVATE)),
            ("/check", {"name": "case", "tool": "search_cases"}),
            ("/check?name=case", {}),
        ):
            with self.subTest(route=route):
                result = await self.web.post(API + route, json=payload)
                self.assertEqual(result.status_code, 422)
                self.assertNotIn(PRIVATE, result.text)
        self.assertEqual(before, await self.status())
        self.assertEqual(self.discover.await_count, 4)
        self.invoke.assert_not_awaited()

    @with_gateway
    async def test_status_and_check_distinguish_enabled_allowed_and_available(self):
        before = await self.status()
        self.assertEqual(before["url"], GATEWAY)
        self.assertEqual(before["revision"], self.update["revision"])
        self.assertEqual([row["name"] for row in before["services"]], list(TIMES))
        self.assertTrue(all(row["tools"][0]["available"] for row in before["services"]))
        self.data["services"]["risk"]["enabled"] = False
        self.data["allowlist"].remove(MARKET)
        self.write_config()
        self.assertEqual(await self.status(), before)
        self.assertEqual(self.discover.await_count, 4)

        async def offline(url, **kwargs):
            if url == self.urls["report"]:
                raise httpx.ConnectError(PRIVATE)
            return await self.discover_tools(url, **kwargs)

        self.discover.side_effect = offline
        response = await self.web.post(API + "/check")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), await self.status())
        market, risk, case, report = response.json()["services"]
        self.assertEqual(market["status"], "online")
        self.assertEqual(len(market["tools"]), 1)
        self.assertEqual(market["tools"][0], {"name": MARKET, "allowed": False, "available": False,
                         "discovered": True, "integrated": True, "description": TOOL_DETAILS[MARKET][0],
                         "reason": "工具未授权"})
        self.assertFalse(risk["enabled"])
        self.assertEqual(risk["status"], "disabled")
        self.assertFalse(risk["tools"][0]["available"])
        self.assertTrue(case["tools"][0]["available"])
        self.assertTrue(report["enabled"])
        self.assertEqual(report["status"], "unavailable")
        self.assertEqual(report["tools"], [{"name": REPORT, "allowed": True, "available": False,
                         "discovered": False, "integrated": True, "description": TOOL_DETAILS[REPORT][0],
                         "reason": "服务不可用"}])
        self.assertEqual(self.discover.await_count, 7)
        self.invoke.assert_not_awaited()
        legacy = await GatewayClient().refresh()
        self.assertEqual(legacy["tools"], [case["tools"][0]["name"]])
        self.assertEqual(legacy["services"]["risk"], {"status": "disabled", "tool_count": 0})

    @with_gateway
    async def test_persist_timeout_and_use_it_for_the_next_mcp_call(self):
        before = await self.status()
        result = await self.web.put(API + "/config", json=self.update)
        self.assertEqual(result.status_code, 200)
        current = await self.status()
        self.assertEqual(result.json(), current)
        self.assertEqual(current["checked_at"], before["checked_at"])
        self.assertEqual(current["revision"], sha256(self.path.read_bytes()).hexdigest())
        self.assertEqual({r["name"]: r["timeout"] for r in current["services"]}, TIMES)
        for name, timeout in TIMES.items():
            self.data["services"][name]["timeout"] = timeout
        self.assertEqual(yaml.safe_load(self.path.read_bytes()), self.data)
        self.assertEqual(read_config(self.path).services["risk"].timeout, 120)
        self.assertEqual(self.discover.await_count, 4)
        self.assertEqual((await self.web.put(API + "/config", json=self.update)).status_code, 409)

        client = GatewayClient()
        tools = await client.list_tools()
        self.assertEqual([t["name"] for t in tools], sorted(TOOL_DETAILS))
        req = ToolRequest(trace_id="gateway-test", tool=MARKET, source="simulated", as_of="2026-11-12")
        self.invoke.return_value = GatewayResult(**req.model_dump(exclude={"arguments", "data_id"}),
                                                 data_id="isolated", summary="完成")
        self.assertEqual((await client.call(req)).summary, "完成")
        self.assertEqual(self.invoke.await_args.kwargs["timeout"], 0.5)
        self.assertEqual(self.invoke.await_args.args[:2], (self.urls["market"], "get_iv_surface"))
        self.assertEqual(self.invoke.await_args.kwargs["headers"], {"Authorization": "Bearer inner-test-key"})
        # 默认客户端只为超过原上限的服务延长外层等待，手工设定的上限优先。
        risk = req.model_copy(update={"tool": "risk__assess_market"})
        limited = GatewayClient(timeout=7)
        await limited.list_tools()
        with patch("riskapp.integrations.mcp.client.invoke") as forward:
            await client.call(risk)
            self.assertEqual(forward.await_args.kwargs["timeout"], 125)
            await client.call(req)
            self.assertEqual(forward.await_args.kwargs["timeout"], 45)
            await limited.call(risk)
            self.assertEqual(forward.await_args.kwargs["timeout"], 7)

    @with_gateway
    async def test_update_preserves_format_and_inserts_missing_optional_timeout(self):
        text = ("# 注释\r\nservices:\r\n"
                f'  market: {{url: "{self.urls["market"]}"}}\r\n'
                f'  risk:\r\n    url: "{self.urls["risk"]}" # 只读\r\n'
                f'  case: {{url: "{self.urls["case"]}", timeout: 10}}\r\n'
                f'  report: {{url: "{self.urls["report"]}", timeout: 10}}\r\n'
                "allowlist: [" + ", ".join(TOOL_DETAILS) + "]\r\n")
        self.path.write_bytes(text.encode("utf-8-sig"))
        current = (await self.web.post(API + "/check")).raise_for_status().json()
        update = {**self.update, "revision": current["revision"]}
        saved = (await self.web.put(API + "/config", json=update)).raise_for_status().json()
        expected = (text.replace("market: {url:", "market: {timeout: 0.5, url:")
                    .replace("risk:\r\n    url:", "risk:\r\n    timeout: 120\r\n    url:")
                    .replace("timeout: 10", "timeout: 12", 1).replace("timeout: 10", "timeout: 17"))
        self.assertEqual(self.path.read_bytes(), expected.encode("utf-8-sig"))
        with patch("riskapp.integrations.mcp.gateway.os.replace") as replace:
            update["revision"] = saved["revision"]
            self.assertEqual((await self.web.put(API + "/config", json=update)).json(), saved)
            replace.assert_not_called()

    @with_gateway
    async def test_busy_gateway_rejects_config(self):
        ready, release = asyncio.Event(), asyncio.Event()

        async def slow_tool(url, name, request, **kwargs):
            ready.set()
            await release.wait()
            return GatewayResult(**request.model_dump(exclude={"arguments", "data_id"}),
                                 data_id="isolated", summary="完成")

        self.invoke.side_effect = slow_tool
        req = ToolRequest(trace_id="busy", tool=MARKET, source="simulated", as_of="2026-11-12")
        task = asyncio.create_task(GatewayClient().call(req))
        try:
            await asyncio.wait_for(ready.wait(), 3)
            self.assertEqual((await self.web.put(API + "/config", json=self.update)).status_code, 409)
            self.assertEqual((await self.web.post(API + "/check")).status_code, 409)
            self.assertEqual(self.path.read_bytes(), self.original)
        finally:
            release.set()
            await task
        self.assertEqual((await self.web.put(API + "/config", json=self.update)).status_code, 200)

    @with_gateway
    async def test_conflicts_bad_yaml_and_failed_replace_preserve_running_state(self):
        before = await self.status()
        changed = self.original + b"\n# external change"
        self.path.write_bytes(changed)
        self.assertEqual((await self.web.put(API + "/config", json=self.update)).status_code, 409)
        self.assertEqual(self.path.read_bytes(), changed)
        self.path.write_bytes(self.original + b"\nservices: {}")
        self.assertEqual((await self.web.post(API + "/check")).status_code, 503)
        self.assertEqual(await self.status(), before)
        self.path.write_bytes(self.original)
        with patch("riskapp.integrations.mcp.gateway.os.replace", side_effect=PermissionError(PRIVATE)):
            response = await self.web.put(API + "/config", json=self.update)
        self.assertEqual(response.status_code, 503)
        self.assertNotIn(PRIVATE, response.text)
        self.assertEqual(self.path.read_bytes(), self.original)
        self.assertEqual(await self.status(), before)
        # 已生成候选文件但尚未替换时，外部编辑也必须保留。
        with patch("riskapp.integrations.mcp.gateway.os.fsync", side_effect=lambda fd: self.path.write_bytes(changed)):
            self.assertEqual((await self.web.put(API + "/config", json=self.update)).status_code, 409)
        self.assertEqual(self.path.read_bytes(), changed)
        self.assertEqual(await self.status(), before)
        self.assertFalse(list(self.path.parent.glob(".gateway-*")))

    @with_gateway
    async def test_reject_address_secret_and_invalid_updates_without_echo_or_request(self):
        bad = [dict(self.update, **{field: PRIVATE}) for field in ("url", "enabled", "allowlist", "key", "revision")]
        bad.extend(dict(self.update, timeouts=dict(TIMES, risk=value))
                   for value in (-1, 0, True, "1", None, 121, float("nan"), float("inf")))
        bad.extend([dict(self.update, timeouts={"market": 5}), dict(self.update, timeouts=dict(TIMES, extra=1))])
        for body in bad:
            result = await self.web.put(API + "/config", content=json.dumps(body))
            self.assertEqual(result.status_code, 422)
            self.assertNotIn(PRIVATE, result.text)
        self.assertEqual((await self.web.post(API + "/check", json={"url": PRIVATE})).status_code, 422)
        for url in ("http://example.com:80/mcp", "http://secret@localhost:80/mcp",
                    "http://localhost:80/mcp?key=" + PRIVATE, "http://localhost:99999/mcp"):
            with patch.dict(os.environ, GATEWAY_URL=url):
                response = await self.web.get(API + "/status")
                self.assertEqual(response.status_code, 503)
                self.assertNotIn(PRIVATE, response.text)
        self.http.assert_not_called()
        self.assertEqual(self.path.read_bytes(), self.original)

    @with_gateway
    async def test_gateway_auth_and_public_error_filter(self):
        for method, path in (("GET", "/admin/status"), ("POST", "/admin/check"), ("PUT", "/admin/config")):
            for token in ("", "Bearer inner-test-key", "Bearer " + PRIVATE):
                response = await self.direct.request(method, path, headers={"Authorization": token})
                self.assertEqual(response.status_code, 401)
                self.assertNotIn(PRIVATE, response.text)
                await asyncio.sleep(0)
        headers = GatewayClient().headers()
        response = await self.direct.put("/admin/config", headers=headers, json=dict(self.update, key=PRIVATE))
        self.assertEqual(response.status_code, 422)
        self.assertNotIn(PRIVATE, response.text)
        self.assertEqual(self.path.read_bytes(), self.original)
        original = await self.status()
        raw = await GatewayClient().status()
        raw["allowlist"].append(PRIVATE)
        raw["tools"].append(PRIVATE)
        raw["services"][PRIVATE] = dict(raw["services"]["market"])
        raw["services"]["market"]["error"] = PRIVATE
        with patch.object(GatewayClient, "status", return_value=raw):
            self.assertEqual(await self.status(), original)
            raw["services"]["market"]["url"] = "http://localhost:80/mcp?key=" + PRIVATE
            response = await self.web.get(API + "/status")
            self.assertEqual(response.status_code, 503)
            self.assertNotIn(PRIVATE, response.text)
