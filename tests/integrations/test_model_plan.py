import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import httpx

from riskapp.integrations.models.client import select_mode
from riskapp.integrations.models.client import ModelAccessError, provider_catalog, resolve_selection, validate_plan
from tools.regression.check_m05 import check_outbound


class PlanValidationTests(unittest.TestCase):
    catalog = [
        {"name": name, "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False}}
        for name in ("risk__assess_market", "case__search_cases")
    ]

    def parse(self, *steps, required=()):
        raw = {"steps": [{"tool": name, "arguments": args, "run_if": when} for name, args, when in steps]}
        return validate_plan(json.dumps(raw), self.catalog, required)

    def test_valid_risk_then_conditional_case(self):
        self.assertEqual(len(self.parse(("risk__assess_market", {}, "always"),
                                        ("case__search_cases", {}, "on_alert")).steps), 2)

    def test_unknown_tools_bad_parameters_and_bad_conditions(self):
        for step in [("unknown", {}, "always"), ("risk__assess_market", {"bad": 1}, "always"),
                     ("case__search_cases", {}, "always"), ("case__search_cases", {}, "on_alert"),
                     ("risk__assess_market", {}, "on_alert"), ("risk__assess_market", {}, "sometimes")]:
            with self.subTest(step=step), self.assertRaises(ValueError):
                self.parse(step)

    def test_omitted_required_tool(self):
        with self.assertRaises(ValueError):
            self.parse(("risk__assess_market", {}, "always"), required=["case__search_cases"])


def setUpModule():
    root = Path(unittest.enterModuleContext(TemporaryDirectory()))
    unittest.enterModuleContext(patch("riskapp.integrations.models.client.ACCESS_FILE", root / "models.json"))


class SelectionTests(unittest.TestCase):
    def test_no_provider_or_only_configured(self):
        with patch("riskapp.integrations.models.client._key", return_value=None):
            self.assertEqual(provider_catalog(), [])
        with patch("riskapp.integrations.models.client._key", side_effect=lambda p: None if p == "gpt" else "internal-fixture"):
            catalog = provider_catalog()
            self.assertEqual([p["provider"] for p in catalog], ["deepseek", "kimi"])
            self.assertEqual([len(p["models"]) for p in catalog], [2,3])
            for p in catalog:
                for m in p["models"]:
                    self.assertEqual(m["default_effort"],"max" if p["provider"]=="kimi" else "high")
                    self.assertEqual(m["efforts"], (["none"] if p["provider"]=="deepseek" else [])
                                     + ["low","high","max"])
            self.assertNotIn("internal-fixture", json.dumps(catalog))
            self.assertNotIn("endpoint", json.dumps(catalog))
        with patch("riskapp.integrations.models.client._key", return_value="internal-fixture"):
            self.assertIn("gpt", [p["provider"] for p in provider_catalog()])

    def test_defaults_and_invalid_combinations(self):
        self.assertEqual(resolve_selection("deepseek"), {"provider":"deepseek","model":"deepseek-flash",
                                                         "reasoning_effort":"high"})
        self.assertEqual(resolve_selection("kimi"), {"provider":"kimi","model":"kimi-k3.1-pro",
                                                     "reasoning_effort":"max"})
        for choice in (("deepseek","kimi-k3","high"),("kimi","kimi-k3","none"),("deepseek",None,"xhigh"),
                       ("kimi","kimi-k3.1-pro","medium"),("gpt",None,"max"),("unknown",None,None),
                       ("deepseek","",None),("kimi",None,"")):
            with self.subTest(choice=choice), self.assertRaises(ModelAccessError):
                resolve_selection(*choice)


class RequestTests(unittest.IsolatedAsyncioTestCase):
    async def test_reserved_gpt_default_sends_no_effort(self):
        seen = []

        async def intercept(transport, request):
            seen.append(json.loads(request.content))
            return httpx.Response(200, json={
                "id": "fixture", "model": "gpt-4.1-mini", "object": "chat.completion", "created": 1,
                "choices": [{"index": 0, "finish_reason": "stop", "message": {
                    "role": "assistant", "content": '{"mode":"surface"}'}}],
                "usage": {"prompt_tokens": 6, "completion_tokens": 4, "total_tokens": 10},
            })

        with patch("riskapp.integrations.models.client._key", return_value="fixture"), \
                patch.object(httpx.AsyncHTTPTransport, "handle_async_request", intercept):
            reply = await select_mode("gpt", goal="曲面", descriptions={"surface":"曲面"})
        self.assertEqual(reply.reasoning_effort, "default")
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0]["model"], "gpt-4.1-mini")
        self.assertFalse({"reasoning_effort", "thinking"} & seen[0].keys())

    async def test_all_17_combinations_through_agents_sdk(self):
        rows = await check_outbound()
        self.assertEqual(sum(r["verified_payloads"] for r in rows), 51)
