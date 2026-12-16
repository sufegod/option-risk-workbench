"""Agent 连接统一网关；网关使用同一传输方式访问本地子服务。"""
import asyncio
import os
import re
from contextlib import asynccontextmanager
from datetime import timedelta
from typing import Annotated

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from pydantic import BaseModel, ConfigDict, Field, field_validator

from riskapp.contracts import ToolRequest
from riskapp.gateway_types import GatewayError, GatewayResult
from riskapp.skill_catalog import TOOL_DETAILS

DEFAULT_URL = "http://127.0.0.1:8770/mcp"
SERVICE_NAMES = tuple(dict.fromkeys(alias.split("__", 1)[0] for alias in TOOL_DETAILS))
Timeout = Annotated[float, Field(gt=0, le=120, allow_inf_nan=False)]
Revision = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


def local_url(value: str) -> str:
    match = re.fullmatch(r"(?i:http://(?:127\.0\.0\.1|localhost)):([0-9]{1,5})/mcp", value, re.ASCII)
    if not match or not 1 <= int(match[1]) <= 65535:
        raise ValueError("服务地址必须为本机 http://127.0.0.1:端口/mcp")
    return value


class TimeoutUpdate(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    revision: Revision
    timeouts: dict[str, Timeout]

    @field_validator("timeouts")
    @classmethod
    def check_services(cls, values):
        if set(values) != set(SERVICE_NAMES):
            raise ValueError("请提交四项业务服务的超时秒数")
        return values


@asynccontextmanager
async def session(url, *, headers=None, timeout=30):
    async with asyncio.timeout(timeout):
        async with httpx.AsyncClient(headers=headers, timeout=timeout, trust_env=False) as http:
            async with streamable_http_client(url, http_client=http) as (read, write, _):
                async with ClientSession(read, write, read_timeout_seconds=timedelta(seconds=timeout)) as client:
                    await client.initialize()
                    yield client


async def discover(url, *, headers=None, timeout=30):
    tools = []
    async with session(url, headers=headers, timeout=timeout) as client:
        page = await client.list_tools()
        tools.extend(page.tools)
        while page.nextCursor:
            page = await client.list_tools(cursor=page.nextCursor)
            tools.extend(page.tools)
    return tools


def transport_error(exc: BaseException) -> str:
    if isinstance(exc, BaseExceptionGroup):
        return transport_error(exc.exceptions[0])
    if isinstance(exc, httpx.HTTPStatusError):
        return f"HTTP {exc.response.status_code}"
    if isinstance(exc, (httpx.TimeoutException, TimeoutError)):
        return "连接超时"
    return type(exc).__name__


async def invoke(url, name, request, *, headers=None, timeout=30):
    async with session(url, headers=headers, timeout=timeout) as client:
        response = await client.call_tool(name, {"request": request.model_dump(mode="json")})
    if response.isError:
        note = next((part.text for part in response.content if part.type == "text"), "工具返回错误")
        raise GatewayError(note[:400])
    result = GatewayResult.model_validate(response.structuredContent)
    if (result.trace_id, result.as_of, result.tool, result.source) != (
        request.trace_id, request.as_of, request.tool, request.source
    ):
        raise GatewayError("工具响应与请求的任务上下文不一致")
    return result


class GatewayClient:
    def __init__(self, url=None, key=None, timeout=None):
        self.url = url or os.environ.get("GATEWAY_URL", DEFAULT_URL)
        self.key = os.environ.get("GATEWAY_API_KEY") if key is None else key
        self.timeout = 45 if timeout is None else timeout
        self._default_timeout = timeout is None
        self._call_timeouts = {}

    def headers(self):
        if not self.key:
            raise GatewayError("缺少本地 GATEWAY_API_KEY")
        return {"Authorization": f"Bearer {self.key}"}

    async def list_tools(self):
        try:
            tools = await discover(local_url(self.url), headers=self.headers(), timeout=self.timeout)
        except GatewayError:
            raise
        except Exception as exc:
            raise GatewayError(f"网关目录读取失败（{transport_error(exc)}）") from None
        # 任务先发现工具再执行。只为确有需要的工具预留网关转发时间，尊重显式指定的客户端上限。
        if self._default_timeout:
            self._call_timeouts.clear()
            for tool in tools:
                seconds = (tool.meta or {}).get("riskapp/timeout")
                if isinstance(seconds, (int, float)) and self.timeout - 5 < seconds <= 120:
                    self._call_timeouts[tool.name] = seconds + 5
        return [tool.model_dump(mode="json", exclude_none=True) for tool in tools]

    async def call(self, request: ToolRequest) -> GatewayResult:
        headers = self.headers()
        headers["X-Trace-ID"] = request.trace_id
        try:
            timeout = self._call_timeouts.get(request.tool, self.timeout)
            return await invoke(local_url(self.url), request.tool, request, headers=headers, timeout=timeout)
        except GatewayError:
            raise
        except Exception as exc:
            raise GatewayError(f"网关调用失败（{transport_error(exc)}）") from None

    async def _admin(self, method, action, body=None):
        url = local_url(self.url).removesuffix("/mcp") + "/admin/" + action
        timeout = 125 if self._default_timeout and action in {"check", "refresh"} else self.timeout
        async with httpx.AsyncClient(trust_env=False, timeout=timeout) as http:
            reply = await http.request(method, url, headers=self.headers(), json=body)
            reply.raise_for_status()
            return reply.json()

    async def refresh(self):
        return await self._admin("POST", "refresh")

    async def status(self):
        return await self._admin("GET", "status")

    async def check(self):
        return await self._admin("POST", "check")

    async def configure(self, update: TimeoutUpdate):
        return await self._admin("PUT", "config", update.model_dump())
