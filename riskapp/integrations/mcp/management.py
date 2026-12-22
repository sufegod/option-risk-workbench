"""工作台只展示脱敏目录。发现、授权与当前可路由性分别记录。"""
import json
import re
from typing import Literal

import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError

from riskapp.integrations.mcp.client import (
    BUILTIN_TITLES,
    EXTERNAL_PREFIX,
    SERVICE_NAMES,
    TOOL_NAME,
    DirectoryUpdate,
    ExternalProbe,
    GatewayClient,
    Revision,
    Timeout,
    TimeoutUpdate,
    external_url,
    local_url,
)
from riskapp.integrations.mcp.qa_tools import QA_TOOL_DETAILS
from riskapp.integrations.mcp.types import GatewayError

router = APIRouter(prefix="/api/gateway")
INVALID_UPDATE = "请核对服务、工具授权和超时设置。超时须大于 0 秒且不超过 120 秒。"
LABELS = {"market": "市场数据", "risk": "风险计算", "case": "历史案例", "report": "报告归档"}
ERRORS = {
    "timeout": "连接超时，请检查服务或调整超时。",
    "credential": "无法读取本机凭据，请重新填写该服务的凭据。",
    "auth": "服务认证未通过，请核对该服务的凭据。",
    "http": "服务返回异常状态，请核对地址。",
    "connection": "无法连接本机服务，请检查进程和端口。",
    "protocol": "工具发现失败，请检查 Streamable HTTP 接口。",
}


class ServiceStatus(BaseModel):
    model_config = ConfigDict(strict=True)
    url: str
    enabled: bool
    status: Literal["online", "disabled", "unavailable"]
    timeout: Timeout
    external: bool = False
    auth: Literal["none", "bearer"] = "none"
    label: str = ""
    error: str | None = None
    checked_at: str | None = None
    discovered: dict[str, str] = Field(default_factory=dict)


def _is_alias(name, alias):
    return isinstance(alias, str) and re.fullmatch(name + "__" + TOOL_NAME, alias) is not None


def _description(value):
    return " ".join(value.split())[:500] if isinstance(value, str) else ""


def _reason(service, discovered, allowed, available):
    if available:
        return ""
    if not service.enabled:
        return "服务已停用"
    if not allowed:
        return "工具未授权"
    if service.status != "online":
        return "服务不可用"
    return "网关未建立路由" if discovered else "未发现该工具"


class Directory(BaseModel):
    revision: Revision
    checked_at: AwareDatetime
    services: dict[str, ServiceStatus]
    allowlist: set[str]
    tools: set[str]
    directory_version: int = 1

    def public(self, url):
        names = list(SERVICE_NAMES)
        if self.directory_version == 2:
            names.extend(sorted(n for n, s in self.services.items()
                                if s.external and re.fullmatch(EXTERNAL_PREFIX, n)))
        services = []
        for name in names:
            s = self.services[name]
            external = name not in SERVICE_NAMES
            aliases = (sorted(a for a in s.discovered.keys() | self.allowlist if _is_alias(name, a))
                       if external else [a for a in BUILTIN_TITLES if a.startswith(name + "__")])
            tools = []
            for alias in aliases:
                allowed = alias in self.allowlist
                discovered = s.enabled and s.status == "online" and (
                    alias in s.discovered if self.directory_version == 2 else alias in self.tools
                )
                available = discovered and allowed and alias in self.tools
                desc = _description(s.discovered.get(alias)) if external else BUILTIN_TITLES[alias]
                tools.append({"name": alias, "allowed": allowed, "discovered": discovered, "available": available,
                              "description": desc, "integrated": not external,
                              **({"scope": "qa"} if alias in QA_TOOL_DETAILS else {}),
                              "reason": _reason(s, discovered, allowed, available)})
            services.append({
                "name": name, "label": s.label[:48] if external else LABELS[name], "external": external,
                "url": external_url(s.url) if external else local_url(s.url), "enabled": s.enabled,
                "status": s.status, "timeout": s.timeout, "auth": s.auth if external else "none",
                "error": ERRORS.get(s.error, "连接失败，请检查服务。") if s.status == "unavailable" else "",
                "checked_at": s.checked_at or self.checked_at.isoformat(), "tools": tools,
            })
        return {"url": local_url(url), "checked_at": self.checked_at.isoformat(),
                "revision": self.revision, "services": services}


async def _response(client, operation, *, probe=None):
    try:
        raw = await operation
        if probe:
            tools = [{"name": item["name"], "description": _description(item.get("description"))}
                     for item in raw["tools"] if _is_alias(probe.name, item.get("name"))]
            data = {"tools": tools}
        else:
            data = Directory.model_validate(raw).public(client.url)
        return JSONResponse(data, headers={"Cache-Control": "no-store"})
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 409:
            raise HTTPException(409, "网关忙或配置已变更。请稍后检查连接，如有未保存的修改，请先撤销。") from None
        if exc.response.status_code == 422:
            try:
                code = exc.response.json().get("error")
            except (AttributeError, ValueError):
                code = None
            raise HTTPException(422, ERRORS.get(code, INVALID_UPDATE) if isinstance(code, str) else INVALID_UPDATE) from None
        if exc.response.status_code == 400:
            raise HTTPException(503, "请检查网关配置及文件读写权限，已保留上次目录。") from None
    except (GatewayError, httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError):
        pass
    raise HTTPException(503, "无法读取本机网关，请检查网关进程及连接配置。")


@router.get("/status")
async def gateway_status(builtin: bool = False):
    client = GatewayClient()
    if builtin:
        return await _response(client, client.status(builtin=True))
    return await _response(client, client.status())


async def _body(request, message):
    if not request.query_params:
        try:
            result = json.loads((await request.body()).strip() or b"{}")
            if isinstance(result, dict):
                return result
        except ValueError:
            pass
    raise HTTPException(422, message)


@router.post("/check")
async def check_gateway(request: Request):
    message = "检查连接只接受已登记的服务标识。"
    data = await _body(request, message)
    client = GatewayClient()
    if not data:
        return await _response(client, client.check())
    name = data.get("name")
    if set(data) != {"name"} or not isinstance(name, str) or (
        name not in SERVICE_NAMES and not re.fullmatch(EXTERNAL_PREFIX, name)
    ):
        raise HTTPException(422, message)
    return await _response(client, client.check(name))


@router.post("/probe")
async def probe_service(request: Request):
    """仅作连接和工具发现。不得从此路由提交工具调用。"""
    message = "请核对外部服务标识、名称、本机 HTTP 地址、超时与认证方式。"
    data = await _body(request, message)
    try:
        probe = ExternalProbe.model_validate(data)
    except ValidationError:
        raise HTTPException(422, message) from None
    client = GatewayClient()
    return await _response(client, client.probe(probe), probe=probe)


@router.put("/config")
async def configure_gateway(request: Request):
    # 错误正文不回显用户提交的令牌、地址等字段。
    data = await _body(request, INVALID_UPDATE)
    try:
        schema = TimeoutUpdate if "timeouts" in data else DirectoryUpdate
        update = schema.model_validate(data)
    except ValidationError:
        raise HTTPException(422, INVALID_UPDATE) from None
    client = GatewayClient()
    return await _response(client, client.configure(update))
