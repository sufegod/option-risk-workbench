"""网页只公开本机业务目录和可修改的超时，配置文件由运行中的网关管理。"""
from typing import Literal

import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import AwareDatetime, BaseModel, ConfigDict, ValidationError

from riskapp.gateway_client import (
    SERVICE_NAMES,
    GatewayClient,
    Revision,
    Timeout,
    TimeoutUpdate,
    local_url,
)
from riskapp.gateway_types import GatewayError
from riskapp.skill_catalog import TOOL_DETAILS

router = APIRouter(prefix="/api/gateway")
INVALID_UPDATE = "请为四项服务填写大于 0 且不超过 120 秒的超时时间，仅支持修改超时。"


class ServiceStatus(BaseModel):
    model_config = ConfigDict(strict=True)
    url: str
    enabled: bool
    status: Literal["online", "disabled", "unavailable"]
    timeout: Timeout


class Directory(BaseModel):
    revision: Revision
    checked_at: AwareDatetime
    services: dict[str, ServiceStatus]
    allowlist: set[str]
    tools: set[str]

    def public(self, url):
        # 重新投影，网关返回的额外服务、工具、原始错误与描述均不出现在网页中。
        services = []
        for name in SERVICE_NAMES:
            service = self.services[name]
            tools = []
            for alias in TOOL_DETAILS:
                if alias.startswith(name + "__"):
                    allowed = alias in self.allowlist
                    available = service.enabled and service.status == "online" and allowed and alias in self.tools
                    tools.append({"name": alias, "allowed": allowed, "available": available})
            services.append({"name": name, "url": local_url(service.url), "enabled": service.enabled,
                             "status": service.status, "timeout": service.timeout, "tools": tools})
        return {"url": local_url(url), "checked_at": self.checked_at.isoformat(),
                "revision": self.revision, "services": services}


async def _response(client, operation):
    try:
        directory = Directory.model_validate(await operation)
        return JSONResponse(directory.public(client.url), headers={"Cache-Control": "no-store"})
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 409:
            raise HTTPException(409, "网关忙或配置已变更。请稍后检查连接，如有未保存的修改，请先撤销。") from None
        if exc.response.status_code == 422:
            raise HTTPException(422, INVALID_UPDATE) from None
        if exc.response.status_code == 400:
            raise HTTPException(503, "请检查网关配置及文件读写权限，已保留上次目录。") from None
    except (GatewayError, httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError):
        pass
    raise HTTPException(503, "无法读取本机网关，请检查网关进程及连接配置。")


@router.get("/status")
async def gateway_status():
    client = GatewayClient()
    return await _response(client, client.status())


@router.post("/check")
async def check_gateway(request: Request):
    if request.query_params or (await request.body()).strip() not in (b"", b"{}"):
        raise HTTPException(422, "检查连接无需传入地址或其他参数。")
    client = GatewayClient()
    return await _response(client, client.check())


@router.put("/config")
async def configure_gateway(request: Request):
    # 自行处理验证异常，避免框架在 422 正文中回显误填的密钥、地址等输入。
    try:
        update = TimeoutUpdate.model_validate_json(await request.body())
    except ValidationError:
        raise HTTPException(422, INVALID_UPDATE) from None
    if request.query_params:
        raise HTTPException(422, INVALID_UPDATE)
    client = GatewayClient()
    return await _response(client, client.configure(update))
