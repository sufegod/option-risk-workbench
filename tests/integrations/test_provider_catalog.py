"""M16 在本机模拟服务声明及 SDK 回执。所有凭据均为测试占位符。"""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

from riskapp.integrations.models import client as models
from riskapp.integrations.models import providers as pc


class CapabilityTests(unittest.TestCase):
    def test_key_hints_do_not_guess_custom_owners(self):
        self.assertEqual(pc.identify("sk-ms-sample"), ["kimi"])
        self.assertEqual(pc.identify("sk-proj-sample"), ["gpt"])
        self.assertEqual(pc.identify("AIzaSample"), ["gemini"])
        self.assertEqual(pc.identify("sk-sample"), ["deepseek", "gpt"])
        self.assertEqual(pc.identify("sk-ant-sample"), [])
        self.assertEqual(pc.identify("arbitrary"), [])
        self.assertEqual({r["kind"] for r in pc.provider_choices()}, set(models.PROVIDERS) | {"custom"})

    def test_deepseek_aliases_and_protocol_specific_capabilities(self):
        item = pc.describe("deepseek", {
            "id": "deepseek-flash",
            "context_window": 110000, "max_output_tokens": 8192,
            "input_modalities": ["text"], "output_modalities": ["text"],
            "effort": {"supported_levels": ["minimal", "low", "medium", "high", "xhigh", "max"],
                       "default_level": "medium"},
            "api_capabilities": {"anthropic_messages": {"tools": False}},
        })
        self.assertEqual(item["efforts"], ["none", "low", "high", "max"])
        self.assertEqual(item["default_effort"], "high")
        self.assertEqual((item["context_length"], item["max_output_tokens"]), (110000, 8192))
        self.assertEqual(item["capabilities"]["vision"], {"status": "unsupported", "source": "服务声明"})
        self.assertEqual(item["capabilities"]["tools"]["status"], "supported")

    def test_new_declaration_beats_static_config(self):
        old = models._base_specs()["deepseek"].models[0]
        item = pc.describe("deepseek", {
            "id": old.id, "supports_disable_reasoning": False,
            "effort": {"supported_levels": ["low", "high"], "default_level": "low"},
            "capabilities": {"json_mode": False},
        }, old)
        self.assertEqual(item["efforts"], ["low", "high"])
        self.assertEqual(item["default_effort"], "low")
        self.assertEqual(item["json_mode"], "unsupported")
        disabled = pc.describe("deepseek", {"id": old.id, "supports_reasoning": False}, old)
        self.assertEqual(disabled["efforts"], ["default"])
        self.assertEqual(disabled["thinking"], "unsupported")

    def test_no_inferred_compatibility_by_brand_or_untrusted_claim(self):
        item = pc.describe("custom", {
            "id": "gemini-4-neon", "context_length": -1, "max_output_tokens": True,
            "effort": {"supported_levels": ["faster", {}, None, "higHest"], "default_level": "xhigh"},
            "capabilities": {"tools": False, "planning": True, "report": True, "supports_json_mode": "true"},
        })
        self.assertEqual(item["efforts"], ["default"])
        self.assertEqual(item["json_mode"], "unknown")
        self.assertEqual(item["capabilities"]["planning"]["status"], "unknown")
        self.assertEqual(item["capabilities"]["report"]["status"], "unknown")
        self.assertEqual(item["capabilities"]["tools"]["status"], "unsupported")
        self.assertIsNone(item["context_length"])
        self.assertIsNone(item["max_output_tokens"])

    def test_gemini_known_and_unknown(self):
        item = pc.describe("gemini", {
            "id": "gemini-4-neon", "inputTokenLimit": 10000, "outputTokenLimit": 8200,
            "supportedGenerationMethods": ["generateContent"], "thinking": True,
        })
        self.assertEqual(item["efforts"], ["default", "low", "medium", "high", "xhigh"])
        self.assertEqual((item["context_length"], item["max_output_tokens"]), (10000, 8200))
        self.assertEqual(item["default_effort"], "default")
        other = pc.describe("gemini", {"id": "gemini-3-flash-preview"})
        self.assertEqual(other["efforts"], ["default", "minimal", "low", "medium", "high"])
        new = pc.describe("gemini", {"id": "gemini-new", "thinking": True})
        self.assertEqual(new["efforts"], ["default"])
        self.assertEqual(new["thinking"], "supported")
        self.assertEqual(new["capabilities"]["reasoning_control"]["status"], "unknown")

    def test_kimi_and_openai_have_distinct_defaults(self):
        item = pc.describe("kimi", {
            "id": "kimi-k3.1-pro", "supports_image_in": True, "supports_reasoning": True,
            "context_length": 2048,
        })
        self.assertEqual(item["efforts"], ["low", "high", "max"])
        self.assertEqual(item["default_effort"], "max")
        self.assertEqual(item["capabilities"]["vision"]["status"], "supported")
        self.assertEqual(item["context_length"], 2048)
        self.assertEqual(pc.describe("gpt", {"id": "gpt-5.4"})["default_effort"], "none")
        self.assertEqual(pc.describe("gpt", {"id": "gpt-5.5"})["default_effort"], "medium")
        self.assertEqual(pc.describe("gpt", {"id": "gpt-4.1-mini"})["efforts"], ["default"])

    def test_explicit_disable_declaration_outweighs_local_defaults(self):
        common = {"id": "kimi-k3.1-pro", "reasoning_efforts": ["none", "low", "max"]}
        self.assertEqual(pc.describe("kimi", common)["efforts"], ["none", "low", "max"])
        denied = pc.describe("kimi", {**common, "supports_disable_reasoning": False})
        self.assertEqual(denied["efforts"], ["low", "max"])
        self.assertEqual(pc.describe("gemini", {"id": "gemini-4-neon", "supports_disable_reasoning": True})
                         ["efforts"], ["default", "none", "low", "medium", "high", "xhigh"])
        self.assertEqual(pc.describe("deepseek", {"id": "deepseek-flash", "reasoning_efforts": ["low", "high"]})
                         ["efforts"], ["low", "high"])

    def test_builtin_update_requires_both_checks_and_respects_disabled_flag(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(models, "ACCESS_FILE", root / "test.json"))
        built_in = models._base_specs()
        name = built_in["deepseek"].default
        target = models.ModelTarget("deepseek", models.PROVIDERS["deepseek"][0], "test-credential")
        update = models.ModelSpec(id=name, name="自测更新", efforts=["low"], default_effort="low",
                                  tested_at="2026-12-15", checks={"planning": "passed", "protocol": pc.PROTOCOL,
                                                                  "binding": models.check_binding(target, name)})
        record = models.SavedModels(kind="deepseek", models=[update])
        models.save_models({"deepseek": record})
        with self.assertRaisesRegex(models.ModelAccessError, "重新测试"):
            models.resolve_selection("deepseek")
        update.checks["report"] = "passed"
        models.save_models({"deepseek": record})
        self.assertEqual(models.resolve_selection("deepseek")["reasoning_effort"], "low")
        built_in["deepseek"].models[0].enabled = False
        with patch.object(models, "_base_specs", return_value=built_in), self.assertRaises(models.ModelAccessError):
            models.resolve_selection("deepseek", name)

    def test_binding_requires_same_model_protocol_and_service(self):
        provider = "local_0000000000000000"
        target = models.ModelTarget("custom", "https://gateway.example/v1", "test-only")
        item = models.ModelSpec(id="chat", name="模拟", efforts=["low"], default_effort="low",
                                tested_at="2026-12-15", checks={"planning": "passed", "report": "passed",
                                                               "protocol": pc.PROTOCOL,
                                                               "binding": models.check_binding(target, "chat")})
        original = models.SavedModels(kind="custom", models=[item], name="账户", endpoint=target.endpoint)
        self.assertEqual(models._checked_spec(provider, original, item), item)
        for changed in ("id", "protocol", "endpoint"):
            with self.subTest(changed=changed):
                record = original.model_copy(deep=True)
                if changed == "id":
                    record.models[0].id = "chat-v2"
                elif changed == "protocol":
                    record.models[0].checks["protocol"] = "unverified"
                else:
                    record.endpoint = "https://another.example/v1"
                view = models._checked_spec(provider, record, record.models[0])
                self.assertEqual(view.checks, {"state": "stale"})
                self.assertEqual(view.tested_at, "")

    def test_late_response_preserves_new_sync_and_other_accounts(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(models, "ACCESS_FILE", root / "demo.json"))
        old = models.ModelSpec(id="deepseek-flash", name="原版本", efforts=["low"], default_effort="low",
                               tested_at="2026-12-15", checks={"revision": "old"})
        latest = old.model_copy(deep=True)
        latest.checks["revision"] = "new"
        records = {"deepseek": models.SavedModels(kind="deepseek", models=[latest]),
                   "kimi": models.SavedModels(kind="kimi", models=[old])}
        models.save_models(records)
        models._invalidate_model("deepseek", old)
        self.assertEqual(models.saved_models(), records)
        models._invalidate_model("deepseek", latest)
        self.assertEqual(models.saved_models()["kimi"], records["kimi"])
        self.assertEqual(models.saved_models()["deepseek"].models[0].checks, {"state": "stale"})

    def test_atomic_replace_failure_blocks_only_original_receipt(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(models, "ACCESS_FILE", root / "demo.json"))
        target = models.ModelTarget("deepseek", models.PROVIDERS["deepseek"][0], "fixture")
        item = models.ModelSpec(id="deepseek-flash", name="测试型号", efforts=["low"], default_effort="low",
                                tested_at="2026-12-15", checks={"revision": "1", "protocol": pc.PROTOCOL,
                                                               "planning": "passed", "report": "passed",
                                                               "binding": models.check_binding(target, "deepseek-flash")})
        records = {"deepseek": models.SavedModels(kind="deepseek", models=[item])}
        models.save_models(records)
        before = models.ACCESS_FILE.read_bytes()
        with patch.object(os, "replace", side_effect=PermissionError), self.assertRaisesRegex(
            models.ModelAccessError, "失效标记"
        ):
            models._invalidate_model("deepseek", item)
        self.assertEqual(models.ACCESS_FILE.read_bytes(), before)
        with patch.object(models, "_changed_versions", set()), self.assertRaisesRegex(
            models.ModelAccessError, "重新测试"
        ):
            models.resolve_selection("deepseek")
        item.checks["revision"] = "2"
        models.save_models(records)
        self.assertEqual(models.resolve_selection("deepseek")["reasoning_effort"], "low")


class TransportTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.requests = []
        self.target = models.ModelTarget("gemini", models.PROVIDERS["gemini"][0], "fake-local-credential")
        self.status = 200
        self.content = {
            "model": "gemini-4-neon", "id": "fixture", "object": "chat.completion", "created": 1,
            "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "{}"}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 20, "total_tokens": 30,
                      "completion_tokens_details": {"reasoning_tokens": 12}},
        }

        async def intercept(transport, request):
            self.requests.append(request)
            return httpx.Response(self.status, json=self.content)

        self.enterContext(patch.object(httpx.AsyncHTTPTransport, "handle_async_request", intercept))

    def send(self, effort):
        return models._run_model(self.target, {
            "provider": "local_0000000000000000", "model": "gemini-4-neon", "reasoning_effort": effort,
        }, "只返回 JSON。", {}, planning=False, probe=True)

    async def test_google_auth_channel_and_confirmed_service_only(self):
        async with models.model_http(self.target, 2) as http:
            await http.get("https://generativelanguage.googleapis.com/v1beta/models?pageToken=sample")
            with self.assertRaises(models.ModelAccessError):
                await http.get("https://other.example/v1beta/models")
        await self.send("default")
        listing, generation = self.requests
        self.assertNotIn("authorization", listing.headers)
        self.assertEqual(listing.headers["x-goog-api-key"], self.target.key)
        self.assertEqual(generation.headers["authorization"], "Bearer " + self.target.key)
        self.assertNotIn("x-goog-api-key", generation.headers)
        self.assertEqual(str(generation.url), self.target.endpoint + "/chat/completions")
        self.assertNotIn("reasoning_effort", json.loads(generation.content))

    async def test_only_explicit_receipt_can_confirm_effort(self):
        self.content["reasoning_effort"] = "xhigh"
        reply = await self.send("xhigh")
        self.assertEqual(reply.reasoning_tokens, 12)
        self.assertIsNone(reply.actual_effort)
        self.content["effective_reasoning_effort"] = "XHIGH"
        reply = await self.send("xhigh")
        self.assertEqual(reply.actual_effort, "xhigh")
        self.assertEqual(json.loads(self.requests[-1].content)["reasoning_effort"], "xhigh")

    async def test_new_openai_account_cannot_inherit_existing_environment_scope(self):
        target = models.ModelTarget("gpt", models.PROVIDERS["gpt"][0], "separate-test-key")
        selection = {"provider": "local_0000000000000000", "model": "gpt-5.4", "reasoning_effort": "none"}
        with patch.dict(os.environ, OPENAI_ORG_ID="org-local-only", OPENAI_PROJECT_ID="proj-local-only"):
            await models._run_model(target, selection, "JSON", {}, planning=True, probe=True)
        request = self.requests[-1]
        self.assertEqual(json.loads(request.content)["reasoning_effort"], "none")
        self.assertEqual(request.headers["authorization"], "Bearer " + target.key)
        self.assertNotIn("openai-project", request.headers)
        self.assertNotIn("openai-organization", request.headers)

    async def test_change_in_actual_model_requires_retest(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(models, "ACCESS_FILE", root / "demo.json"))
        self.enterContext(patch.object(models, "_key", return_value="test-credential"))
        self.enterContext(patch.object(models, "_changed_versions", set()))
        target = models.model_target("deepseek")
        item = models.ModelSpec(id="deepseek-flash", name="模拟", efforts=["high"], default_effort="high",
                                tested_at="2026-12-15", checks={"planning": "passed", "report": "passed",
                                                               "protocol": pc.PROTOCOL, "actual_model": "version-a",
                                                               "binding": models.check_binding(target, "deepseek-flash")})
        models.save_models({"deepseek": models.SavedModels(kind="deepseek", models=[item])})
        self.content["model"] = "version-b"
        with self.assertRaisesRegex(models.ModelAccessError, "实际型号"):
            await models.select_mode("deepseek", goal="模拟", descriptions={})
        stored = models.saved_models()["deepseek"].models[0]
        self.assertEqual(stored.checks, {"state": "stale"})
        self.assertEqual(stored.tested_at, "")
        self.assertFalse(stored.capabilities)
        models._changed_versions.clear()
        with self.assertRaisesRegex(models.ModelAccessError, "重新测试"):
            await models.select_mode("deepseek", goal="模拟", descriptions={})
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(models.provider_catalog()[0]["models"][0]["checks"], {"state": "stale"})
        item.checks["actual_model"] = "version-b"
        models.save_models({"deepseek": models.SavedModels(kind="deepseek", models=[item])})
        reply = await models.select_mode("deepseek", goal="模拟", descriptions={})
        self.assertEqual(reply.actual_model, "version-b")

    async def test_kimi_budget_and_truncation(self):
        target = models.ModelTarget("kimi", models.PROVIDERS["kimi"][0], "test-only")
        select = {"provider": "kimi", "model": "kimi-k3.1-pro", "reasoning_effort": "max"}
        for planning in (True, False):
            await models._run_model(target, select, "JSON", {}, planning=planning, probe=True)
            self.assertEqual(json.loads(self.requests[-1].content)["max_tokens"], 16000)
        self.content["choices"][0]["finish_reason"] = "length"
        with self.assertRaisesRegex(models.ModelAccessError, "截断"):
            await models._run_model(target, select, "JSON", {}, planning=False, probe=True)

    async def test_rejection_is_distinct_from_generic_errors(self):
        for code, param, expected in [(400, "reasoning_effort", True), (422, "reasoning.effort", True),
                                      (400, "max_tokens", False), (429, "reasoning_effort", False)]:
            with self.subTest(code=code, param=param):
                self.content = {"error": {"param": param, "message": "error"}}
                self.status = code
                with self.assertRaises(models.ModelAccessError) as cm:
                    await self.send("xhigh")
                self.assertEqual(cm.exception.effort_rejected, expected)
