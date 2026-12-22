"""使用模拟 HTTP 响应和临时账户配置复演模型管理，隔离真实密钥和厂商服务。"""
import asyncio
import json
import os
import socket
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient

from riskapp.integrations.models import management as admin
from riskapp.integrations.models import client as models

OLD = "mock-original-credential"
NEW = "mock-another-credential"
PLAN = {"steps": [{"tool": admin.TOOL, "arguments": {}, "run_if": "always"},
                  {"tool": admin.RISK, "arguments": {"mode": "comprehensive"}, "run_if": "always"}]}
READING = {"summary": "模拟市场综合预警为2级。", "market": "认沽翼的隐含波动率相对上升。", "portfolio": "近月认沽空头承压。"}
COMPAT = {"provider": "custom", "api_key": NEW, "endpoint": "https://gateway.example/v1/"}


def addresses(*ips):
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 443)) for ip in ips]


class ModelAdminFixture(unittest.TestCase):
    """在临时目录里通过管理接口执行发现、探测和同步。"""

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

    def use_workbench(self):
        from riskapp.app import app

        root = self.file.parent.parent
        self.enterContext(patch.dict(os.environ, RISKAPP_DATA_DIR=str(root),
                                     RISK_DB_PATH=str(root / "traces.sqlite3")))
        self.client = self.enterContext(TestClient(
            app, base_url="http://127.0.0.1:8765", headers={"X-Workbench-Action": "manage"}
        ))
