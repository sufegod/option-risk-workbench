"""隔离临时目录和环回端口，对真实 MCP 报文验证发现、授权、移除和追溯。"""
import json
import os
import secrets
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import httpx
import yaml
from mcp.server import Server
from mcp.types import Tool
from pydantic import ValidationError

from riskapp.integrations.mcp.gateway import build_gateway, read_config
from riskapp.integrations.mcp.client import (
    DirectoryUpdate,
    ExternalProbe,
    GatewayClient,
    session,
)
from riskapp.integrations.mcp.registry import GatewayFiles
from riskapp.integrations.mcp.transport import ServiceAuth, mcp_app
from riskapp.agent.skill_loader import CASE, TOOL_DETAILS
from riskapp.runtime.records.tracing import TraceStore
from tools.support.mcp_server import serve


def builtin_edits():
    return {name.split("__")[0]: {"enabled": True, "timeout": 5, "allowed": [name]} for name in TOOL_DETAILS}


class GatewayRegistryTests(unittest.TestCase):
    def test_addresses_prefixes_and_authority_domains(self):
        sample = {"name": "ext_notes", "url": "http://localhost:18181/custom", "auth": "none", "timeout": 7, "label": "笔记"}
        self.assertEqual(ExternalProbe(**sample).url, "http://127.0.0.1:18181/custom")
        for invalid in ("http://127.0.0.2:80/mcp", "https://localhost:1/mcp", "http://user@localhost:80/mcp",
                        "http://localhost:80?x=1", "http://localhost:80/mcp#x", "http://localhost:80/../mcp",
                        "http://127.0.0.1:99999", "http://localhost:0/mcp"):
            with self.subTest(invalid=invalid), self.assertRaises(ValidationError):
                ExternalProbe(**{**sample, "url": invalid})
        for value in (120, .5):
            self.assertEqual(ExternalProbe(**{**sample, "timeout": value}).timeout, value)
        for value in (-1, 0, 120.01):
            with self.assertRaises(ValidationError):
                ExternalProbe(**{**sample, "timeout": value})
        for name in ("case", "UNKNOWN", "ext_abc__def", "EXT_a"):
            with self.assertRaises(ValidationError):
                ExternalProbe(**{**sample, "name": name})
        for wrong in ({"allowed": ["risk__assess_market"]}, {"url": sample["url"]},
                      {"allowed": [CASE, CASE]}, {"auth": "bearer", "token": "synthetic"}):
            items = builtin_edits()
            items["case"].update(wrong)
            with self.assertRaises(ValidationError):
                DirectoryUpdate(services=items, revision="0"*64)
        for token in ("", "\n", "bad header", "坏", "a"*4097):
            with self.assertRaises(ValidationError):
                ExternalProbe(**{**sample, "auth": "bearer", "token": token})

    def test_yaml_formats_recovery_and_conflict(self):
        folder = Path(self.enterContext(TemporaryDirectory()))
        path = folder / "gateway.yaml"
        urls = {k: {"url": f"http://localhost:{8000+i}/mcp"} for i, k in enumerate(builtin_edits())}
        for flow in (True, False):
            src = yaml.safe_dump({"services": urls, "allowlist": list(TOOL_DETAILS)},
                                 default_flow_style=flow, sort_keys=False, width=9999)
            path.write_bytes(("# 示例注释\n" + src).replace("\n", "\r\n").encode("utf-8-sig"))
            registry = GatewayFiles(path)
            cfg, ext, rev = registry.read()
            items = builtin_edits()
            for item in items.values():
                item.update(enabled=False, allowed=[])
            new_cfg, _ = registry.candidate(cfg, ext, DirectoryUpdate(revision=rev, services=items))
            registry.commit(rev, cfg, new_cfg, ext, ext)
            self.assertEqual(read_config(path), new_cfg)
            self.assertTrue(path.read_bytes().startswith("# 示例注释\r\n".encode("utf-8-sig")))
            self.assertFalse(new_cfg.allowlist)
            cfg, ext, rev = registry.read()
            items = builtin_edits()
            items["ext_demo"] = {"url": "http://127.0.0.1:18999/mcp", "timeout": 5, "label": "演示", "enabled": True,
                                     "auth": "none", "allowed": []}
            candidate, updates = registry.candidate(cfg, ext, DirectoryUpdate(revision=rev, services=items))
            replace = os.replace

            def failure(before, target, registry=registry, replace=replace):
                if target == registry.external:
                    raise PermissionError
                replace(before, target)

            before = path.read_bytes()
            with patch("os.replace", side_effect=failure), self.assertRaises(PermissionError):
                registry.commit(rev, cfg, candidate, ext, updates)
            self.assertEqual(path.read_bytes(), before)
            self.assertFalse(registry.external.exists())
            self.assertFalse(list(folder.rglob(".gateway-*")))


class RealMcpTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory()))
        self.cfg_path = self.folder / "gateway.yaml"
        self.store = TraceStore(self.folder / "traces.db")
        self.outer, self.inner, self.token = (secrets.token_urlsafe(24) for _ in range(3))
        self.calls = []
        self.ext_names = ["lookup", "history"]
        self.client_auth = []
        self.response_description = "仅按本地样例编号查找"
        self.scans = {"builtin": 0, "external": 0}
        self.redirected = False
        self.offline = False
        builtin = Server("m28-builtin")
        external = Server("m28-query")

        @builtin.list_tools()
        async def names():
            self.scans["builtin"] += 1
            return [Tool(name=alias.split("__")[1], inputSchema={}) for alias in TOOL_DETAILS]

        @external.list_tools()
        async def names_external():
            self.scans["external"] += 1
            return [Tool(name=k, description=self.response_description,
                         inputSchema={"type": "object", "properties": {"id": {"type":"integer"}}})
                    for k in self.ext_names]

        @external.call_tool()
        async def call(name, arguments):
            self.calls.append((name, arguments))
            return {"result": arguments["id"] * 3}

        auth_app = ServiceAuth(mcp_app(external), self.token)
        self.builtin = await self.enterAsyncContext(serve(ServiceAuth(mcp_app(builtin), self.inner)))

        async def endpoint(scope, receive, send):
            if scope["type"] == "http":
                self.client_auth.append(dict(scope["headers"]).get(b"authorization"))
                if self.redirected or self.offline:
                    from starlette.responses import Response
                    response = Response(status_code=503 if self.offline else 307, headers={"Location": self.builtin})
                    return await response(scope, receive, send)
            await auth_app(scope, receive, send)

        self.url = await self.enterAsyncContext(serve(endpoint))
        self.cfg_path.write_text(yaml.safe_dump({
            "services": {k: {"url": self.builtin, "timeout": 5} for k in builtin_edits()},
            "allowlist": list(TOOL_DETAILS),
        }), encoding="utf8")
        self.registry = GatewayFiles(self.cfg_path)
        self.items = builtin_edits()
        self.probe = {"name": "ext_docs", "url": self.url, "label": "本机文档", "auth": "bearer", "timeout": 5}
        self.proof = {"传输": "本机 Streamable HTTP，随机端口，临时 YAML、凭据与 SQLite"}

    @asynccontextmanager
    async def gateway(self):
        app = build_gateway(self.cfg_path, self.outer, self.store, self.inner)
        async with serve(app) as url:
            yield GatewayClient(url=url, key=self.outer)

    async def configure(self, client, state):
        return await client.configure(DirectoryUpdate(revision=state["revision"], services=self.items))

    async def test_permissions_real_protocol_and_removal(self):
        alias = "ext_docs__lookup"
        async with self.gateway() as client:
            state = await client.status()
            pre = self.cfg_path.read_bytes()
            found = await client.probe(ExternalProbe(**self.probe, token=self.token))
            self.assertEqual([t["name"] for t in found["tools"]], [alias, "ext_docs__history"])
            self.assertFalse(self.registry.external.exists())
            self.assertEqual(await client.status(), state)
            item = self.items["ext_docs"] = dict(self.probe, enabled=True, token=self.token, allowed=[])
            item.pop("name")
            state = await self.configure(client, state)
            self.assertFalse(self.calls)
            self.assertFalse(any(name.startswith("ext_") for name in state["tools"]))
            self.assertEqual(self.cfg_path.read_bytes(), pre)
            stored = self.registry.external.read_text("utf8")
            if os.name == "nt":
                self.assertIn("dpapi:", stored)
                self.assertNotIn(self.token, stored)
            self.proof.update(发现=found["tools"],授权前目录=state["tools"],发现时业务调用=len(self.calls),
                              存储="DPAPI" if "dpapi:" in stored else "本地")
            item.pop("token")
            item["allowed"] = [alias]
            state = await self.configure(client, state)
            self.assertNotIn(self.token, str(state))
            self.assertIn(alias, state["tools"])
            self.assertNotIn("ext_docs", (await client._admin("GET", "status?builtin=1"))["services"])
            self.ext_names.append("latest")
            scans = self.scans["builtin"]
            state = await client.check("ext_docs")
            self.assertEqual(self.scans["builtin"], scans)
            self.assertIn("ext_docs__latest", state["services"]["ext_docs"]["discovered"])
            self.assertNotIn("ext_docs__latest", state["tools"])
            async with session(client.url, headers=client.headers()) as channel:
                names = sorted(t.name for t in (await channel.list_tools()).tools)
                self.assertEqual(names, sorted([*TOOL_DETAILS, alias]))
                result = await channel.call_tool(alias, {"id": 9})
                self.assertFalse(result.isError)
                self.assertEqual(result.structuredContent, {"result": 27})
                denied = await channel.call_tool("ext_docs__history", {"id": 99})
                self.assertTrue(denied.isError)
                self.assertEqual(self.calls, [("lookup", {"id": 9})])
            self.proof.update(授权后目录=names,有权结果=result.structuredContent,无权被拒=denied.isError,
                              新发现默认无权="ext_docs__latest" not in state["tools"])
            self.assertTrue(all(h == ("Bearer "+self.token).encode() for h in self.client_auth))
            self.proof["仅外部独立认证"] = True
            self.items["case"]["enabled"] = False
            item["enabled"] = False
            count = self.scans["external"]
            state = await self.configure(client, state)
            self.assertEqual(state["services"]["case"]["status"], "disabled")
            self.assertIn(CASE, state["allowlist"])
            self.assertIn(alias, state["allowlist"])
            self.assertNotIn(CASE, state["tools"])
            self.assertNotIn(alias, state["tools"])
            self.assertEqual(count, self.scans["external"])

        async with self.gateway() as client:
            state = await client.status()
            self.assertIn(alias, state["allowlist"])
            self.assertEqual(state["services"]["ext_docs"]["status"], "disabled")
            self.items["case"]["enabled"] = item["enabled"] = True
            state = await self.configure(client, state)
            self.assertIn(alias, state["tools"])
            self.assertIn(CASE, state["tools"])
            self.proof.update(重启恢复=state["tools"])
            self.offline = True
        async with self.gateway() as client:
            state = await client.status()
            self.assertEqual(state["services"]["ext_docs"]["status"], "unavailable")
            self.assertEqual(state["tools"], sorted(TOOL_DETAILS))
            self.proof["外部离线重启"] = state["tools"]
            self.offline = False
            state = await client.check("ext_docs")
            self.assertIn(alias, state["tools"])
            item["allowed"] = []
            state = await self.configure(client, state)
            async with session(client.url, headers=client.headers()) as channel:
                self.assertTrue((await channel.call_tool(alias, {"id": 5})).isError)
            self.items.pop("ext_docs")
            state = await self.configure(client, state)
            self.assertEqual(json.loads(self.registry.external.read_bytes()), {})
            self.assertNotIn("ext_docs", json.dumps(state))
            self.assertEqual(self.calls, [("lookup", {"id": 9})])
            with self.store.connect() as db:
                rows = [tuple(r) for r in db.execute(
                    "SELECT tool,status FROM trace_events WHERE service='ext_docs' ORDER BY event_id"
                )]
            self.assertEqual(rows, [(alias,"ok"),("ext_docs__history","denied"),(alias,"denied")])
            self.assertNotIn(self.token.encode(), self.store.path.read_bytes())
            self.proof.update(撤权及移除后业务调用总数=len(self.calls),移除后外部注册表={},
                              移除后追溯=rows,移除后目录=state["tools"])
            if out := os.getenv("M28_GATEWAY_EVIDENCE"):
                with Path(out).open("x", encoding="utf8") as stream:  # noqa: ASYNC230 - 临时回归结束后写出
                    json.dump(self.proof, stream, ensure_ascii=False, indent=2)

    async def test_edit_rebind_and_anonymous_service(self):
        """实测改名、凭据重绑、免认证切换和移除，外部端仅接收独立协议参数。"""
        name, alias = "ext_docs", "ext_docs__lookup"
        second_token = secrets.token_urlsafe(30)
        history = []
        observations = {}

        async def local_service(label, token):
            service = Server(label)
            counters = observations[label] = {"发现": 0, "请求": 0, "认证头": 0, "调用": 0}

            @service.list_tools()
            async def names():
                counters["发现"] += 1
                return [Tool(name=k, description=label, inputSchema={"type": "object"})
                        for k in ("lookup", "history")]

            @service.call_tool()
            async def lookup(tool, arguments):
                counters["调用"] += 1
                return {"endpoint": label, "id": arguments["id"]}

            app = mcp_app(service)
            if token:
                app = ServiceAuth(app, token)

            async def endpoint(scope, receive, send):
                if scope["type"] == "http":
                    value = dict(scope["headers"]).get(b"authorization")
                    counters["请求"] += 1
                    counters["认证头"] += int(value is not None)
                    self.assertTrue(value == (("Bearer " + token).encode() if token else None))
                await app(scope, receive, send)

            return await self.enterAsyncContext(serve(endpoint))

        url2 = await local_service("新地址", second_token)
        anonymous = await local_service("免认证", None)

        def saved():
            doc = self.registry.external.read_text("utf8")
            for token in (self.inner, self.outer, self.token, second_token):
                self.assertNotIn(token, doc)
            return json.loads(doc)[name]

        async def access(client, label, available):
            async with session(client.url, headers=client.headers()) as channel:
                names = [t.name for t in (await channel.list_tools()).tools if t.name.startswith(name + "__")]
                self.assertEqual(names, [alias] if available else [])
                if available:
                    reply = await channel.call_tool(alias, {"id": 6})
                    self.assertFalse(reply.isError)
                    self.assertEqual(reply.structuredContent, {"endpoint": label, "id": 6})
                denied = await channel.call_tool(name + "__history" if available else alias, {"id": 7})
                self.assertTrue(denied.isError)
                history.append({"阶段": label, "目录": names, "有权调用": reply.structuredContent if available else None,
                                "无权或停用调用已拒绝": denied.isError})

        async with self.gateway() as client:
            state = await client.status()
            item = self.items[name] = dict(self.probe, token=self.token, enabled=True, allowed=[alias])
            item.pop("name")
            state = await self.configure(client, state)
            first = saved()["secret"]
            item.pop("token")
            item.update(label="改名后", timeout=7.5)
            state = await self.configure(client, state)
            stored = saved()
            self.assertTrue(first == stored["secret"])
            self.assertEqual((stored["label"], stored["timeout"]), ("改名后", 7.5))
            self.assertEqual((await client.check(name))["services"][name]["status"], "online")
            history.append({"同址凭据不变": True, "名称": stored["label"], "超时秒": stored["timeout"]})

        async with self.gateway() as client:
            state = await client.status()
            self.assertEqual(state["services"][name]["label"], "改名后")
            self.assertIn(alias, state["tools"])
            item.update(url=url2, token=second_token)
            state = await self.configure(client, state)
            self.assertTrue(saved()["secret"] != first)
            self.assertEqual(saved()["url"], url2)
            self.assertEqual(observations["新地址"]["发现"], 1)
            self.assertEqual(observations["新地址"]["调用"], 0)
            await access(client, "新地址", True)
            self.assertFalse(self.calls)
            self.assertEqual(observations["新地址"]["调用"], 1)
            item.update(url=anonymous, auth="none", allowed=[])
            item.pop("token")
            probe = ExternalProbe(name=name, url=anonymous, label=item["label"], timeout=7.5, auth="none")
            found = await client.probe(probe)
            self.assertEqual(len(found["tools"]), 2)
            state = await self.configure(client, state)
            self.assertNotIn("secret", saved())
            self.assertNotIn(alias, state["tools"])
            item["allowed"] = [alias]
            state = await self.configure(client, state)
            await access(client, "免认证", True)
            item["enabled"] = False
            state = await self.configure(client, state)
            self.assertIn(alias, state["allowlist"])
            await access(client, "停用保留授权", False)
            self.assertEqual(observations["免认证"]["调用"], 1)
            item.update(auth="bearer", url=url2, token=second_token, enabled=True)
            state = await self.configure(client, state)
            self.assertTrue(saved()["secret"])
            await access(client, "新地址", True)
            item.update(auth="none", url=anonymous)
            item.pop("token")
            state = await self.configure(client, state)
            self.assertNotIn("secret", saved())
            await access(client, "免认证", True)
            del self.items[name]
            state = await self.configure(client, state)
            self.assertNotIn(name, state["services"])
            self.assertNotIn(alias, state["allowlist"])
            self.assertEqual(json.loads(self.registry.external.read_bytes()), {})
            await access(client, "移除", False)
            self.assertEqual(observations["免认证"]["认证头"], 0)
            self.assertEqual(observations["免认证"]["调用"], 2)
            self.assertEqual(observations["新地址"]["调用"], 2)
            if path := os.getenv("M28_EDIT_EVIDENCE"):
                with Path(path).open("x", encoding="utf8") as stream:
                    json.dump(dict(流程=history,服务端计数=observations,同址重启保留授权=True,
                                   换址已更新密文=True,免认证时清除密文=True,移除注册为空=True),
                              stream, ensure_ascii=False, indent=2)

    async def test_error_codes_rollback_and_credential_scope(self):
        async with self.gateway() as client:
            state = await client.status()
            probe = ExternalProbe(**self.probe, token=self.token)
            self.redirected = True
            pre = self.scans.copy()
            with self.assertRaises(httpx.HTTPStatusError) as err:
                await client.probe(probe)
            self.assertEqual(err.exception.response.status_code, 422)
            self.assertEqual(self.scans, pre)
            self.redirected = False
            self.response_description = self.token
            with self.assertRaises(httpx.HTTPStatusError) as err:
                await client.probe(probe)
            self.assertNotIn(self.token, err.exception.response.text)
            self.response_description = "文档"
            item = self.items["ext_docs"] = dict(self.probe, enabled=True, token=self.token,
                                                 allowed=["ext_docs__invented"])
            item.pop("name")
            with self.assertRaises(httpx.HTTPStatusError):
                await self.configure(client, state)
            self.assertEqual(await client.status(), state)
            item["allowed"] = []
            state = await self.configure(client, state)
            stored = self.registry.external.read_bytes()
            item.pop("token")
            item["url"] = self.url + "2"
            with self.assertRaises(httpx.HTTPStatusError) as err:
                await self.configure(client, state)
            self.assertEqual(err.exception.response.json(), {"error":"credential"})
            self.assertEqual(self.registry.external.read_bytes(), stored)
            item["url"] = self.url
            self.registry.external.write_bytes(stored + b"\n")
            with self.assertRaises(httpx.HTTPStatusError) as err:
                await self.configure(client, state)
            self.assertEqual(err.exception.response.status_code, 409)
            self.assertFalse(self.calls)
