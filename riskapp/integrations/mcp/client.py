"""Agent 连接统一网关；网关使用同一传输方式访问本地子服务。"""
import asyncio
import os
import re
from contextlib import asynccontextmanager
from datetime import timedelta
from typing import Annotated, Literal

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from riskapp.integrations.mcp.contracts import ToolRequest
from riskapp.integrations.mcp.qa_tools import QA_TOOL_DETAILS, QAError, invoke_qa
from riskapp.integrations.mcp.types import GatewayError, GatewayResult
from riskapp.agent.skill_loader import TOOL_DETAILS

DEFAULT_URL = "http://127.0.0.1:8770/mcp"
SERVICE_NAMES = tuple(dict.fromkeys(alias.split("__", 1)[0] for alias in TOOL_DETAILS))
BUILTIN_TITLES = {name: fields[0] for name, fields in TOOL_DETAILS.items()} | QA_TOOL_DETAILS
Timeout = Annotated[float, Field(gt=0, le=120, allow_inf_nan=False)]
Revision = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
EXTERNAL_PREFIX = r"ext_[a-z][a-z0-9]{0,23}"
TOOL_NAME = r"[a-zA-Z0-9._-]{1,128}"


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


def external_url(value: str) -> str:
    """只接受显式本机 HTTP 端口和路径，不把查询参数或用户信息写入配置。"""
    match = re.fullmatch(r"(?i:http://(?:127\.0\.0\.1|localhost)):([0-9]{1,5})(/[A-Za-z0-9._~/-]*)?", value)
    if (not match or not 1 <= int(match[1]) <= 65535
            or any(part in {".", ".."} for part in (match[2] or "").split("/"))):
        raise ValueError("请填写本机 Streamable HTTP 服务地址")
    # 访问 localhost 时不依赖系统的名称解析结果。
    return f"http://127.0.0.1:{int(match[1])}{match[2] or '/'}"


class ServiceSettings(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)
    timeout: Timeout
    url: str | None = Field(default=None, max_length=512)
    label: str | None = Field(default=None, max_length=48)
    auth: Literal["none", "bearer"] | None = None
    token: str | None = Field(default=None, repr=False, max_length=4096)

    @field_validator("url")
    @classmethod
    def check_url(cls, url):
        return external_url(url) if url is not None else None

    def check_external(self):
        if not self.url or not self.label or not self.label.strip() or not self.label.isprintable() or not self.auth:
            raise ValueError("外部服务信息不完整")
        if self.token is not None and (self.auth != "bearer" or not re.fullmatch(r"[\x21-\x7e]+", self.token)):
            raise ValueError("请检查外部服务的认证配置")


class ExternalProbe(ServiceSettings):
    name: str = Field(pattern="^" + EXTERNAL_PREFIX + "$")

    @model_validator(mode="after")
    def validate_probe(self):
        self.check_external()
        return self


class ServiceEdit(ServiceSettings):
    enabled: bool
    allowed: list[str] = Field(max_length=256)


class DirectoryUpdate(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)
    revision: Revision
    services: dict[str, ServiceEdit] = Field(max_length=36)

    @field_validator("services")
    @classmethod
    def check_services(cls, values):
        if not set(SERVICE_NAMES) <= values.keys():
            raise ValueError("不能删除内置服务")
        for name, item in values.items():
            if name in SERVICE_NAMES:
                if any(v is not None for v in (item.url, item.auth, item.label, item.token)):
                    raise ValueError("不能修改内置服务的地址或认证")
                if not set(item.allowed) <= BUILTIN_TITLES.keys():
                    raise ValueError("内置服务工具未知")
            elif re.fullmatch(EXTERNAL_PREFIX, name):
                item.check_external()
            else:
                raise ValueError("服务标识不正确")
            if len(item.allowed) != len(set(item.allowed)) or any(
                not re.fullmatch(name + "__" + TOOL_NAME, alias) for alias in item.allowed
            ):
                raise ValueError("授权列表重复或不属于该服务")
        return values


@asynccontextmanager
async def session(url, *, headers=None, timeout=30):
    async with asyncio.timeout(timeout):
        async with httpx.AsyncClient(headers=headers, timeout=timeout, trust_env=False, follow_redirects=False) as http:
            async with streamable_http_client(url, http_client=http) as (read, write, _):
                async with ClientSession(read, write, read_timeout_seconds=timedelta(seconds=timeout)) as client:
                    await client.initialize()
                    yield client


async def discover(url, *, headers=None, timeout=30):
    tools = []
    cursors = set()
    async with session(url, headers=headers, timeout=timeout) as client:
        page = await client.list_tools()
        tools.extend(page.tools)
        while page.nextCursor:
            if page.nextCursor in cursors or len(cursors) >= 256:
                raise ValueError("工具目录分页异常")
            cursors.add(page.nextCursor)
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
        except Exception as exc:  # noqa: BLE001 屏蔽协议层原始错误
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
        if request.tool in QA_TOOL_DETAILS:
            raise QAError("denied")
        headers = self.headers()
        headers["X-Trace-ID"] = request.trace_id
        try:
            timeout = self._call_timeouts.get(request.tool, self.timeout)
            return await invoke(local_url(self.url), request.tool, request, headers=headers, timeout=timeout)
        except GatewayError:
            raise
        except Exception as exc:  # noqa: BLE001 屏蔽协议层原始错误
            raise GatewayError(f"网关调用失败（{transport_error(exc)}）") from None

    async def call_qa(self, tool, *, trace_id, request_id, data_id, params):
        """仅连接独立问答入口。不得调用正式目录、转发正式请求或回落到其他工具。"""
        request = {"tool": tool, "trace_id": trace_id, "request_id": str(request_id),
                   "data_id": data_id, "params": params}
        try:
            url = local_url(self.url).removesuffix("/mcp") + "/qa/mcp"
        except ValueError:
            raise QAError("unavailable") from None
        headers = self.headers() if self.key else {}
        if tool in QA_TOOL_DETAILS:
            headers["X-QA-Tool"] = tool
        if re.fullmatch(r"[a-f0-9-]{36}", request["request_id"]):
            headers["X-QA-Request-ID"] = request["request_id"]
        return await invoke_qa(url, tool, request, headers=headers,
                               timeout=125 if self._default_timeout else self.timeout)

    async def _admin(self, method, action, body=None):
        url = local_url(self.url).removesuffix("/mcp") + "/admin/" + action
        timeout = 125 if self._default_timeout and method != "GET" else self.timeout
        async with httpx.AsyncClient(trust_env=False, timeout=timeout) as http:
            reply = await http.request(method, url, headers=self.headers(), json=body)
            reply.raise_for_status()
            return reply.json()

    async def refresh(self):
        return await self._admin("POST", "refresh")

    async def status(self, *, builtin=False):
        return await self._admin("GET", "status?builtin=1" if builtin else "status")

    async def check(self, name=None):
        return await self._admin("POST", "check", {"name": name} if name is not None else None)

    async def probe(self, update: ExternalProbe):
        return await self._admin("POST", "probe", update.model_dump(exclude_none=True))

    async def configure(self, update: TimeoutUpdate | DirectoryUpdate):
        return await self._admin("PUT", "config", update.model_dump(exclude_none=True))
