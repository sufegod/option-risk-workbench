"""所有账户和文件均为临时样本，仅在 HTTP 传输层模拟厂商，不发真实请求。"""

import asyncio
import json
import os
import socket
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient

from riskapp import model_admin as admin
from riskapp import models

OLD = "mock-original-credential"
NEW = "mock-another-credential"
PLAN = {"steps": [{"tool": admin.TOOL, "arguments": {}, "run_if": "always"},
                  {"tool": admin.RISK, "arguments": {"mode": "comprehensive"}, "run_if": "always"}]}
READING = {"summary": "模拟市场综合预警为2级。", "market": "认沽翼的隐含波动率相对上升。", "portfolio": "近月认沽空头承压。"}
COMPAT = {"provider": "custom", "api_key": NEW, "endpoint": "https://gateway.example/v1/"}


def addresses(*ips):
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 443)) for ip in ips]


class ModelAdminTests(unittest.TestCase):
    def setUp(self):
        temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.file = temp / "var" / "model_access.json"
        self.enterContext(patch.object(models, "ACCESS_FILE", self.file))
        self.enterContext(patch.object(models, "dotenv_values", return_value={}))
        keys = {k: "" for _, keys in models.PROVIDERS.values() for k in keys}
        keys.update(DEEPSEEK_API_KEY=OLD, OPENAI_ORG_ID="hidden-org", OPENAI_PROJECT_ID="hidden-project")
        self.enterContext(patch.dict(os.environ, keys))
        self.enterContext(patch.object(admin, "_sessions", {}))
        self.dns = self.enterContext(patch.object(asyncio.BaseEventLoop, "getaddrinfo", new_callable=AsyncMock))
        self.dns.return_value = addresses("1.1.1.1")
        self.requests = []
        self.data = [{"id": "Vendor/Chat:A-1"}]
        self.answer = json.dumps(PLAN)
        self.reading = json.dumps(READING)
        self.receipt = {}
        self.actual = None
        self.pages = []
        self.status = 200
        self.reasoning = 0

        async def respond(transport, request):
            self.requests.append(request)
            if self.status != 200:
                return httpx.Response(self.status, headers={"location": "https://127.0.0.1/"},
                                      json={"error": {"message": "error " + OLD + NEW}})
            if request.method == "GET":
                return httpx.Response(200, json=self.pages.pop(0) if self.pages else {"data": self.data})
            payload = json.loads(json.loads(request.content)["messages"][-1]["content"])
            answer = self.reading if payload.get("格式") == "reading-v1" else self.answer
            return httpx.Response(200, json={
                **self.receipt, "id": "demo", "model": self.actual or json.loads(request.content)["model"],
                "object": "chat.completion", "created": 1,
                "choices": [{"index": 0, "finish_reason": "stop",
                             "message": {"role": "assistant", "content": answer}}],
                "usage": {"prompt_tokens": 8, "completion_tokens": 12, "total_tokens": 20,
                          "completion_tokens_details": {"reasoning_tokens": self.reasoning}},
            })

        self.enterContext(patch.object(httpx.AsyncHTTPTransport, "handle_async_request", respond))
        app = FastAPI()
        app.include_router(admin.router)
        self.client = self.enterContext(TestClient(app))

    def post(self, path, body, expected=200):
        response = self.client.post("/api/model-admin/" + path, json=body)
        self.assertNotIn(NEW, response.text)
        self.assertNotIn(OLD, response.text)
        self.assertEqual(response.status_code, expected, response.text)
        return response.json()

    def probe(self, ticket, model="Vendor/Chat:A-1", expected=200):
        return self.post("probe", {"session_id": ticket, "model": model}, expected)

    def sync(self, ticket, *ids, expected=200):
        return self.post("sync", {"session_id": ticket, "models": ids or ["Vendor/Chat:A-1"]}, expected)

    def test_custom_discover_probe_sync_and_runtime(self):
        self.data += [
            {"id": NEW}, {"id": "Other", "name": NEW}, {"id": "Bad<script>"}, None,
            {"id": "Vendor/Chat:A-1"}, {"id": "UnsafeName", "name": "<b>html</b>"},
        ]
        result = self.post("discover", COMPAT)
        ticket = result["session_id"]
        self.assertFalse(self.file.exists())
        self.assertEqual(result["auth"], "accepted")
        self.assertGreaterEqual(result["latency_ms"], 0)
        self.assertEqual([m["name"] for m in result["models"]], ["Vendor/Chat:A-1", "Other", "UnsafeName"])
        row = result["models"][0]
        self.assertEqual((row["thinking"], row["efforts"], row["json_mode"]),
                         ("unknown", ["default"], "unknown"))
        self.assertFalse(row["installed"])
        self.sync(ticket, expected=422)
        self.probe(ticket, "invented", expected=422)
        self.reasoning = 3
        row = self.probe(ticket)
        sample = json.loads(json.loads(self.requests[-1].content)["messages"][-1]["content"])
        self.assertEqual(sample["格式"], "reading-v1")
        self.assertEqual(sample["需要字段"], ["summary", "market", "portfolio"])
        self.assertEqual((row["thinking"], row["json_mode"], row["status"]),
                         ("supported", "supported", "passed"))
        self.assertGreaterEqual(row["latency_ms"], 0)
        self.sync(ticket, "Other", row["id"], expected=422)
        self.sync(ticket, row["id"], row["id"], expected=422)
        self.assertFalse(self.file.exists())
        done = self.sync(ticket)
        provider = done["provider"]
        self.assertRegex(provider, models.LOCAL_PROVIDER)
        self.assertEqual(done["added"], [row["id"]])
        self.assertEqual(done["catalog"], models.provider_catalog())
        self.assertNotIn("endpoint", json.dumps(done["catalog"]))
        self.assertEqual(models.provider_status(provider)["endpoint"], "https://gateway.example/v1")
        self.assertEqual(models._key(provider), NEW)
        self.assertEqual(models._key("deepseek"), OLD)
        if os.name == "nt":
            self.assertNotIn(NEW, self.file.read_text(encoding="utf-8"))
        else:
            self.assertEqual(self.file.stat().st_mode & 0o077, 0)
        self.sync(ticket, expected=410)
        self.assertEqual(models.resolve_selection(provider)["reasoning_effort"], "default")
        run = asyncio.run(models.generate_plan(provider, goal="模拟查询", catalog=admin.CATALOG))
        self.assertEqual(run.steps[0].tool, admin.TOOL)
        self.assertEqual(self.dns.await_count, 4)
        for request in self.requests:
            self.assertEqual(request.url.host, "1.1.1.1")
            self.assertEqual(request.headers["host"], "gateway.example")
            self.assertEqual(request.extensions["sni_hostname"], "gateway.example")
            self.assertEqual(request.headers["authorization"], "Bearer " + NEW)
            self.assertNotIn("openai-organization", request.headers)
            self.assertNotIn("openai-project", request.headers)
            if request.method == "POST":
                body = json.loads(request.content)
                self.assertNotIn("reasoning_effort", body)
                self.assertEqual(body["response_format"], {"type": "json_object"})
        self.assertIn("max_tokens", json.loads(self.requests[1].content))
        self.assertNotIn("max_tokens", json.loads(self.requests[3].content))

    def test_existing_identity_append_only_and_nested_efforts(self):
        self.data = [
            {"id": "deepseek-flash"},
            {"id": "ds-next", "name": "DeepSeek-V5.1-Flash",
             "effort": {"supported_levels": ["low", "high", "max", "fake"], "default_level": "high"}},
            {"id": "ds-chat", "capabilities": {"thinking": False, "json_mode": False}},
        ]
        got = self.post("discover", {"provider": "deepseek"})
        ticket = got["session_id"]
        old, next_model, chat = got["models"]
        self.assertTrue(old["installed"])
        self.assertEqual(old["efforts"], ["none", "low", "high", "max"])
        self.assertEqual(next_model["name"], "DeepSeek-V5.1-Flash")
        self.assertEqual(next_model["efforts"], ["low", "high", "max"])
        self.assertEqual(next_model["default_effort"], "high")
        self.assertEqual(chat["thinking"], "unsupported")
        self.assertEqual(chat["json_mode"], "unsupported")
        self.assertEqual(self.probe(ticket, old["id"])["status"], "passed")
        self.sync(ticket, old["id"], expected=422)
        self.probe(ticket, "ds-next")
        self.assertEqual(json.loads(self.requests[-1].content)["reasoning_effort"], "high")
        done = self.sync(ticket, "ds-next")
        self.assertEqual(done["provider"], "deepseek")
        self.assertEqual(models.resolve_selection("deepseek")["model"], "deepseek-flash")
        self.assertEqual(models.resolve_selection("deepseek", "ds-next", "max")["reasoning_effort"], "max")
        with self.assertRaises(models.ModelAccessError):
            models.resolve_selection("deepseek", "ds-next", "medium")
        record = json.loads(self.file.read_bytes())["deepseek"]
        self.assertEqual(set(record), {"kind", "models"})
        self.assertEqual([m["id"] for m in record["models"]], ["ds-next"])
        self.assertTrue(all(r.headers["authorization"] == "Bearer " + OLD for r in self.requests))

    def test_new_official_account_and_later_append(self):
        self.data = [{"id": "deepseek-flash"}, {"id": "ds-more"}]
        result = self.post("discover", {"provider": "deepseek", "api_key": NEW})
        self.assertEqual(result["name"], "DeepSeek (2)")
        self.assertFalse(result["models"][0]["installed"])
        ticket = result["session_id"]
        self.probe(ticket, "deepseek-flash")
        provider = self.sync(ticket, "deepseek-flash")["provider"]
        self.assertNotEqual(provider, "deepseek")
        self.assertEqual(models._key("deepseek"), OLD)
        self.assertEqual(models._key(provider), NEW)
        first = models.saved_models()[provider].secret
        result = self.post("discover", {"provider": provider})
        self.assertEqual([m["installed"] for m in result["models"]], [True, False])
        self.probe(result["session_id"], "ds-more")
        self.sync(result["session_id"], "ds-more")
        saved = models.saved_models()[provider]
        self.assertEqual(first, saved.secret)
        self.assertEqual([m.id for m in saved.models], ["deepseek-flash", "ds-more"])
        with patch.object(models, "_unprotect_key", side_effect=models.ModelAccessError("不可读")):
            self.assertEqual([p["provider"] for p in models.provider_catalog()], ["deepseek"])
            self.assertFalse(models.provider_status(provider)["configured"])

    def test_official_addresses_and_defaults(self):
        for kind, model, effort in [("kimi", "kimi-k3", "max"), ("gpt", "gpt-4.1-mini", None)]:
            self.data = [{"id": model}]
            ticket = self.post("discover", {"provider": kind, "api_key": NEW})["session_id"]
            self.assertEqual(str(self.requests[-1].url), models.PROVIDERS[kind][0] + "/models")
            self.assertEqual(self.probe(ticket, model)["status"], "passed")
            body = json.loads(self.requests[-1].content)
            self.assertEqual(body.get("reasoning_effort"), effort)
            self.assertIn("max_completion_tokens" if kind == "gpt" else "max_tokens", body)

    def test_cannot_redirect_existing_credentials_or_send_to_private_networks(self):
        for body in [
            {"provider": "deepseek", "endpoint": COMPAT["endpoint"]},
            {"provider": "deepseek", "endpoint": COMPAT["endpoint"], "api_key": NEW},
            {"provider": "custom"}, {"provider": "gpt"}, {"provider": "local_0000000000000000"},
            {**COMPAT, "name": NEW}, {**COMPAT, "api_key": "bad\nkey"},
        ]:
            self.post("discover", body, expected=422)
        for endpoint in ["http://example.com", "https://localhost/v1", "https://user@example.com",
                         "https://a.com?key=123", "https://a.com#host", "https://a.com/../v1",
                         "https://a.com:65536", "https://127.0.0.1", "https://[::1]"]:
            self.post("discover", {**COMPAT, "endpoint": endpoint}, expected=422)
        self.dns.assert_not_awaited()
        for ip in ["10.3.2.1", "127.0.0.1", "::1", "::ffff:127.0.0.1", "169.254.169.254", "224.0.0.1"]:
            self.dns.return_value = addresses("1.1.1.1", ip)
            self.post("discover", COMPAT, expected=422)
        self.assertFalse(self.requests)
        self.dns.return_value = addresses("1.1.1.1")
        ticket = self.post("discover", COMPAT)["session_id"]
        self.dns.return_value = addresses("127.0.0.1")
        self.assertEqual(self.probe(ticket)["status"], "failed")
        self.assertEqual(len(self.requests), 1)

    def test_failed_probe_cancels_previous_success_and_hides_untrusted_data(self):
        for code in [302, 401, 429]:
            self.status = code
            self.post("discover", COMPAT, expected=502)
        self.assertEqual(len(self.requests), 3)
        self.status = 200
        ticket = self.post("discover", COMPAT)["session_id"]
        self.assertEqual(self.probe(ticket)["status"], "passed")
        for invalid in ["not JSON", '{"steps":[]}', json.dumps(PLAN).replace(admin.TOOL, OLD),
                        json.dumps(PLAN).replace("{}", '{"x": 1}'), NEW]:
            self.answer = invalid
            failed = self.probe(ticket)
            self.assertEqual(failed["status"], "failed")
            self.assertEqual(failed["json_mode"], "unknown")
            self.sync(ticket, expected=422)
        for code, error in [(307, "重定向"), (401, "鉴权"), (429, "限流")]:
            self.status = code
            count = len(self.requests)
            failed = self.probe(ticket)
            self.assertEqual(failed["status"], "failed")
            self.assertIn(error, failed["message"])
            self.assertEqual(len(self.requests), count + 1)
        self.assertFalse(self.file.exists())

    def test_discard_timeout_and_credential_change(self):
        first = self.post("discover", COMPAT)["session_id"]
        self.post("discard", {"session_id": first})
        self.probe(first, expected=410)
        second = self.post("discover", COMPAT)["session_id"]
        admin._sessions[second].expires = 0
        self.probe(second, expected=410)
        third = self.post("discover", {"provider": "deepseek"})["session_id"]
        self.probe(third)
        with patch.dict(os.environ, DEEPSEEK_API_KEY=NEW):
            self.sync(third, expected=409)
        self.assertFalse(self.file.exists())

    @unittest.skipUnless(os.name == "nt", "Windows DPAPI")
    def test_tampered_endpoint_cannot_receive_saved_credentials(self):
        ticket = self.post("discover", COMPAT)["session_id"]
        self.probe(ticket)
        provider = self.sync(ticket)["provider"]
        records = models.saved_models()
        records[provider].endpoint = "https://changed.example/v1"
        models.save_models(records)
        self.assertIsNone(models._key(provider))
        self.post("discover", {"provider": provider}, expected=422)
        self.assertEqual(len(self.requests), 3)

    def test_atomic_write_failure_and_concurrent_duplicate(self):
        tickets = [self.post("discover", {"provider": "deepseek"})["session_id"] for _ in range(2)]
        for ticket in tickets:
            self.probe(ticket)
        self.sync(tickets[0])
        before = self.file.read_bytes()
        self.sync(tickets[1], expected=409)
        other = self.post("discover", COMPAT)["session_id"]
        self.probe(other)
        with patch.object(os, "replace", side_effect=OSError(NEW)):
            self.sync(other, expected=503)
        self.assertEqual(before, self.file.read_bytes())
        self.assertEqual(list(self.file.parent.iterdir()), [self.file])
        self.sync(other)
        self.assertEqual(len(models.saved_models()), 2)

    def test_gemini_discovery_native_pages_chat_and_unambiguous_receipt(self):
        self.pages = [
            {"models": [{"name": "models/gemini-4-neon", "inputTokenLimit": 8192,
                         "outputTokenLimit": 2048, "supportedGenerationMethods": ["generateContent"]}],
             "nextPageToken": "next"},
            {"models": [{"name": "models/unknown-version"}]},
        ]
        got = self.post("discover", {"provider": "gemini", "api_key": NEW})
        self.assertEqual([m["id"] for m in got["models"]], ["gemini-4-neon", "unknown-version"])
        self.assertEqual(got["models"][0]["context_length"], 8192)
        self.assertEqual(got["models"][0]["max_output_tokens"], 2048)
        self.assertEqual(got["models"][1]["efforts"], ["default"])
        self.assertEqual(self.requests[1].url.params["pageToken"], "next")
        self.receipt = {"reasoning_effort": "high"}
        ticket = got["session_id"]
        row = self.probe(ticket, "gemini-4-neon")
        self.assertEqual(row["status"], "passed")
        self.assertEqual(row["effort_status"], "default")
        self.assertEqual(len(self.requests), 4)
        for i, req in enumerate(self.requests):
            self.assertEqual(req.url.host, "generativelanguage.googleapis.com")
            self.assertNotIn(NEW, str(req.url))
            if i < 2:
                self.assertEqual(req.url.path, "/v1beta/models")
                self.assertNotIn("authorization", req.headers)
                self.assertEqual(req.headers["x-goog-api-key"], NEW)
            else:
                self.assertEqual(req.url.path, "/v1beta/openai/chat/completions")
                self.assertNotIn("x-goog-api-key", req.headers)
                self.assertEqual(req.headers["authorization"], "Bearer " + NEW)
                self.assertNotIn("reasoning_effort", json.loads(req.content))
        added = self.sync(ticket, "gemini-4-neon")
        selected = models.resolve_selection(added["provider"], "gemini-4-neon", "xhigh")
        self.assertEqual(selected["reasoning_effort"], "xhigh")

    def test_manual_id_reuse_and_update_with_confirmation(self):
        self.status = 403
        self.post("discover", COMPAT, expected=502)
        self.status = 200
        got = self.post("discover", {**COMPAT, "model_id": "Vendor/Chat:A-1"})
        self.assertEqual(got["auth"], "pending")
        self.assertEqual(len(self.requests), 1)
        ticket = got["session_id"]
        self.probe(ticket)
        first = self.sync(ticket)
        provider = first["provider"]
        old = models.saved_models()[provider].secret
        self.data = [{"id": "Vendor/Chat:A-1", "effort": {"supported_levels": ["high"], "default_level": "high"}}]
        second = self.post("discover", COMPAT)
        self.assertTrue(second["models"][0]["installed"])
        ticket = second["session_id"]
        self.receipt = {"reasoning_effort": "high"}
        self.reasoning = 10
        self.assertEqual(self.probe(ticket)["effort_status"], "accepted")
        self.sync(ticket, expected=422)
        self.receipt = {"effective_reasoning_effort": "high"}
        self.assertEqual(self.probe(ticket)["effort_status"], "verified")
        updated = self.post("sync", {"session_id": ticket, "models": ["Vendor/Chat:A-1"],
                                     "confirm_updates": True})
        self.assertEqual(updated["provider"], provider)
        self.assertEqual(updated["added"], [])
        self.assertEqual(updated["updated"], ["Vendor/Chat:A-1"])
        self.assertEqual(models.saved_models()[provider].secret, old)
        self.assertEqual(models.resolve_selection(provider)["reasoning_effort"], "high")
        row = models.saved_models()[provider].models[0]
        self.assertEqual(row.checks["planning"], "passed")
        self.assertEqual(row.checks["report"], "passed")
        self.assertEqual(row.effort_status, "verified")
        self.assertTrue(row.tested_at)
        count = len(self.requests)
        self.post("discover", {**COMPAT, "endpoint": "https://elsewhere.example/v1"}, expected=422)
        self.assertEqual(len(self.requests), count)

    def test_reading_prompt_limits_model_to_requested_business_fields(self):
        for use_book in (False, True):
            with self.subTest(use_book=use_book), patch.object(models, "_complete", new_callable=AsyncMock) as call:
                expected = ["summary", "market"] + (["portfolio"] if use_book else [])
                evidence = {"格式": "reading-v1", "需要字段": expected + ["cases", "watch"]}
                asyncio.run(models.generate_report_text("fixture", evidence=evidence))
                call.assert_awaited_once()
                _, instructions, sample = call.await_args.args
                self.assertEqual(sample["需要字段"], expected)
                self.assertNotIn("cases", instructions)
                self.assertNotIn("watch", instructions)
                self.assertEqual("portfolio" in instructions, use_book)
                self.assertIn("段首判断", instructions)
                self.assertFalse(call.await_args.kwargs["planning"])

    def test_double_test_invalid_order_arguments_and_report_never_sync(self):
        ticket = self.post("discover", COMPAT)["session_id"]
        calls = len(self.requests)
        for plan in (PLAN["steps"][::-1], PLAN["steps"][:1], PLAN["steps"] * 2,
                     [PLAN["steps"][0], {**PLAN["steps"][1], "run_if": "on_alert"}],
                     [PLAN["steps"][0], {**PLAN["steps"][1], "arguments": {"portfolio": "untrusted"}}]):
            self.answer = json.dumps({"steps": plan})
            row = self.probe(ticket)
            self.assertEqual(row["checks"]["planning"], "failed")
            self.assertEqual(row["checks"]["report"], "pending")
            self.sync(ticket, expected=422)
            calls += 1
            self.assertEqual(len(self.requests), calls)
        self.answer = json.dumps(PLAN)
        self.assertEqual(self.probe(ticket)["status"], "passed")
        for report in ({}, {"summary": "模拟2级"}, {**READING, "portfolio": []},
                       {**READING, "watch": "核对近月认沽报价。"}, {**READING, "cases": "补充历史事件。"},
                       {**READING, "portfolio": "近月认沽多头承压。"}, {**READING, "market": "右侧波动率明显回升。"},
                       {**READING, "summary": "模拟市场出现3级预警。"}, {**READING, "leak": NEW}):
            self.reading = json.dumps(report)
            row = self.probe(ticket)
            self.assertEqual(row["checks"]["planning"], "passed")
            self.assertEqual(row["checks"]["report"], "failed")
            self.sync(ticket, expected=422)
        self.assertFalse(self.file.exists())

    def test_rejected_level_requires_explicit_default_retry(self):
        self.data = [{"id": "deepseek-flash"}]
        got = self.post("discover", {"provider": "deepseek"})
        ticket = got["session_id"]
        payload = {"session_id": ticket, "model": "deepseek-flash", "use_default": True}
        self.post("probe", payload, expected=422)
        self.receipt = {"actual_reasoning_effort": "low"}
        row = self.probe(ticket, "deepseek-flash")
        self.assertTrue(row["retry_default"])
        self.assertEqual(row["effort_status"], "mismatch")
        self.assertEqual(row["checks"]["report"], "passed")
        self.assertNotIn("报告解读未通过", row["message"])
        self.sync(ticket, "deepseek-flash", expected=422)
        self.receipt = {}
        row = self.post("probe", payload)
        self.assertEqual(row["efforts"], ["default"])
        for req in self.requests[-2:]:
            self.assertNotIn("reasoning_effort", json.loads(req.content))
        updated = self.post("sync", {"session_id": ticket, "models": ["deepseek-flash"],
                                     "confirm_updates": True})
        self.assertEqual(updated["updated"], ["deepseek-flash"])
        self.assertEqual(models.resolve_selection("deepseek")["reasoning_effort"], "default")

    def test_runtime_drift_rejects_after_restart_then_double_probe_restores(self):
        import subprocess
        import sys

        ticket = self.post("discover", COMPAT)["session_id"]
        self.probe(ticket)
        provider = self.sync(ticket)["provider"]
        old = self.post("discover", {"provider": provider})["session_id"]
        self.probe(old)
        self.actual = "replacement-model-v2"
        with self.assertRaisesRegex(models.ModelAccessError, "实际型号"):
            asyncio.run(models.generate_plan(provider, goal="模拟", catalog=admin.CATALOG))
        self.post("sync", {"session_id": old, "models": ["Vendor/Chat:A-1"], "confirm_updates": True}, expected=409)
        # 真正的新 Python 进程，只读取本轮临时账户，用计数替身封住所有模型外呼。
        code = """
import asyncio, sys
from pathlib import Path
from unittest.mock import AsyncMock
from riskapp import models
models.ACCESS_FILE = Path(sys.argv[1])
models.dotenv_values = lambda *a, **kw: {}
models._run_model = AsyncMock(side_effect=AssertionError("请求未被拦截"))
view = next(r for r in models.provider_catalog() if r['provider'] == sys.argv[2])['models'][0]
assert view['checks']['state'] == 'stale' and not view['tested_at']
try:
    asyncio.run(models.generate_plan(sys.argv[2], goal="模拟", catalog=[]))
except models.ModelAccessError as exc:
    assert "重新测试" in str(exc)
else:
    raise AssertionError("旧记录可用")
models._run_model.assert_not_awaited()
print("stale, requests=0")
"""
        res = subprocess.run([sys.executable, "-X", "utf8", "-B", "-c", code, str(self.file), provider],
                             capture_output=True, timeout=60, check=True)
        self.assertIn(b"stale, requests=0", res.stdout)
        ticket = self.post("discover", {"provider": provider})["session_id"]
        restored = self.probe(ticket)
        self.assertEqual(restored["status"], "passed")
        self.post("sync", {"session_id": ticket, "models": ["Vendor/Chat:A-1"], "confirm_updates": True})
        result = asyncio.run(models.generate_plan(provider, goal="模拟", catalog=admin.CATALOG))
        self.assertEqual(result.actual_model, "replacement-model-v2")

    def use_workbench(self):
        from riskapp.app import app

        root = self.file.parent.parent
        self.enterContext(patch.dict(os.environ, RISKAPP_DATA_DIR=str(root),
                                     RISK_DB_PATH=str(root / "traces.sqlite3")))
        self.client = self.enterContext(TestClient(
            app, base_url="http://127.0.0.1:8765", headers={"X-Workbench-Action": "manage"}
        ))

    def test_workbench_rejects_foreign_origins_and_masks_bad_input(self):
        self.use_workbench()
        path = "/api/model-admin/discover"
        for headers in ({"Origin": "https://foreign.example"}, {"Host": "foreign.example"},
                        {"X-Workbench-Action": ""}):
            response = self.client.post(path, json=COMPAT, headers=headers)
            self.assertEqual(response.status_code, 403)
            self.assertNotIn(NEW, response.text)
        for body in ({**COMPAT, "api_key": [NEW]}, {**COMPAT, "extra": NEW}):
            self.post("discover", body, expected=422)
        bad_json = self.client.post(path, content='{"api_key":"' + NEW,
                                    headers={"Content-Type": "application/json"})
        self.assertEqual(bad_json.status_code, 422)
        self.assertNotIn(NEW, bad_json.text)
        self.assertFalse(self.requests)
        success = self.client.post(path, json=COMPAT)
        self.assertEqual(success.status_code, 200)
        self.assertEqual(success.headers["cache-control"], "no-store")
        self.assertNotIn(NEW, success.text)

    def test_workbench_submit_synced_model_and_block_changes_during_task(self):
        from riskapp.market import save_snapshot

        self.use_workbench()
        first = self.post("discover", COMPAT)["session_id"]
        self.probe(first)
        added = self.sync(first)
        self.assertEqual(self.client.get("/api/models").json(), added["catalog"])
        second = self.post("discover", {"provider": "deepseek"})["session_id"]
        self.probe(second)
        ref = save_snapshot({
            "as_of": "2026-11-13", "source": "simulated", "underlying": "510050",
            "rows": [{"iv": .2}], "provider": "unit", "units": {"iv": "decimal"}, "quality": {"status": "test"}
        })
        submitted = {"data_id": ref, "provider": added["provider"], "model": added["added"][0],
                     "reasoning_effort": "default"}
        started, release = threading.Event(), threading.Event()

        async def controlled(store, trace_id, provider, **inputs):
            store.start_task(trace_id, inputs, provider)
            plan = await models.generate_plan(provider, model=inputs["model"], goal="模拟规划",
                                              reasoning_effort=inputs["reasoning_effort"], catalog=admin.CATALOG)
            store.save_plan(trace_id, [step.model_dump() for step in plan.steps])
            started.set()
            await asyncio.to_thread(release.wait, 10)
            store.finish_task(trace_id, "completed", result={"data_id": ref})

        with patch("riskapp.web_tasks.execute_task", controlled), patch("riskapp.gateway_admin.GatewayClient") as gw:
            try:
                queued = self.client.post("/api/tasks", json=submitted)
                self.assertEqual(queued.status_code, 202)
                self.assertTrue(started.wait(5))
                self.assertEqual(self.requests[-1].headers["authorization"], "Bearer " + NEW)
                self.assertEqual(self.client.post("/api/gateway/check", json={}).status_code, 409)
                update = {"revision": "a" * 64, "timeouts": {"market": 8, "risk": 9, "case": 10, "report": 11}}
                self.assertEqual(self.client.put("/api/gateway/config", json=update).status_code, 409)
                gw.assert_not_called()
                self.sync(second, expected=409)
                self.assertEqual(self.client.get("/api/models").json(), added["catalog"])
            finally:
                release.set()
            url = "/api/tasks/" + queued.json()["trace_id"]
            self.assertIn("event: done", self.client.get(url + "/events").text)
            task = self.client.get(url)
            self.assertEqual(task.json()["status"], "completed")
            self.assertEqual(task.json()["plan"], PLAN["steps"])
            self.assertEqual(task.json()["inputs"]["provider"], added["provider"])
            self.assertNotIn(NEW, task.text)
            self.sync(second)
