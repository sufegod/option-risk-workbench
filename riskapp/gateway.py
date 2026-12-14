"""根据 YAML 发现工具，从同一目录执行白名单检查与路由。"""
import argparse
import asyncio
import os
import re
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit

import uvicorn
import yaml
from mcp.server import Server
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from starlette.responses import JSONResponse
from starlette.routing import Route

from riskapp.gateway_client import discover, invoke, transport_error
from riskapp.gateway_transport import ServiceAuth, mcp_app
from riskapp.gateway_types import GatewayError, RequestArguments
from riskapp.tracing import TraceStore


class Service(BaseModel):
    model_config = ConfigDict(extra="forbid")
    url: str
    enabled: bool = True
    timeout: float = Field(default=10, gt=0, le=120)

    @field_validator("url")
    @classmethod
    def check_local_url(cls, value):
        url = urlsplit(value)
        if (url.scheme != "http" or url.hostname not in {"127.0.0.1", "localhost"}
                or not url.port or url.username or url.password or url.query or url.fragment or url.path != "/mcp"):
            raise ValueError("服务地址必须为本机 http://127.0.0.1:端口/mcp")
        return value


class Registry(BaseModel):
    model_config = ConfigDict(extra="forbid")
    services: dict[str, Service]
    allowlist: set[str]

    @field_validator("services")
    @classmethod
    def check_names(cls, values):
        if any(not re.fullmatch(r"[a-z][a-z0-9]*", name) for name in values):
            raise ValueError("服务名仅允许小写字母和数字")
        return values


def read_config(path):
    # YAML 的重复键默认会被覆盖，此处明确拒绝以免同一服务意外重定向。
    class UniqueKeys(yaml.SafeLoader):
        def construct_mapping(self, node, deep=False):
            keys = [self.construct_object(key) for key, _ in node.value]
            if len(set(keys)) != len(keys):
                raise ValueError("配置存在重复键")
            return super().construct_mapping(node, deep)

    return Registry.model_validate(yaml.load(Path(path).read_text(encoding="utf-8-sig"), Loader=UniqueKeys))


def trace_for(raw):
    if isinstance(raw, str) and re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", raw):
        return raw
    return "gateway-" + uuid.uuid4().hex


def build_gateway(config_path, key, traces, service_key):
    if not key:
        raise ValueError("缺少 GATEWAY_API_KEY")
    if not service_key:
        raise ValueError("缺少 RISK_SERVICE_KEY")
    outbound_headers = {"Authorization": "Bearer " + service_key}
    server = Server("option-risk-gateway")
    refresh_lock = asyncio.Lock()
    routes = {}
    allowed = set()

    async def refresh():
        nonlocal routes, allowed
        async with refresh_lock:
            config = read_config(config_path)
            new_routes = {}
            status = {}

            async def scan(name, service):
                if not service.enabled:
                    status[name] = {"status": "disabled", "tool_count": 0}
                    return
                try:
                    tools = await discover(service.url, headers=outbound_headers, timeout=service.timeout)
                    for tool in tools:
                        alias = name + "__" + tool.name
                        new_routes[alias] = (service, name, tool)
                    status[name] = {"status": "online", "tool_count": len(tools)}
                except Exception as exc:
                    status[name] = {"status": "unavailable", "error": transport_error(exc), "tool_count": 0}

            await asyncio.gather(*(scan(name, service) for name, service in config.services.items()))
            routes, allowed = new_routes, config.allowlist
            return {"services": status, "tools": sorted(routes.keys() & allowed)}

    @server.list_tools()
    async def list_tools():
        return [routes[alias][2].model_copy(update={"name": alias}) for alias in sorted(routes.keys() & allowed)]

    @server.call_tool(validate_input=False)
    async def call_tool(name, arguments):
        raw = arguments.get("request", {})
        trace_id = trace_for(raw.get("trace_id") if isinstance(raw, dict) else None)
        if name not in allowed:
            label = name if re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", name) else None
            traces.event(trace_id, "tool", "denied", tool=label, summary="工具不在白名单")
            raise GatewayError("工具不在白名单")
        started = time.monotonic()
        service_name = name.split("__", 1)[0]
        try:
            request = RequestArguments.model_validate(arguments).request
            if request.tool != name or request.trace_id != trace_id:
                raise GatewayError("调用工具名或追踪编号与约定不符")
            if name not in routes:
                raise GatewayError("当前目录中没有可用的目标服务")
            service, service_name, tool = routes[name]
            result = await invoke(service.url, tool.name, request, headers=outbound_headers, timeout=service.timeout)
        except Exception as exc:
            if isinstance(exc, GatewayError):
                note = str(exc)
            elif isinstance(exc, ValidationError):
                note = "工具输入或输出不符合约定"
            else:
                note = f"下游服务不可用（{transport_error(exc)}）"
            traces.event(trace_id, "tool", "failed", service=service_name, tool=name,
                         summary=note, elapsed_ms=round(1000 * (time.monotonic() - started)))
            raise GatewayError(note) from None
        traces.event(trace_id, "tool", "ok", service=service_name, tool=name,
                     data_id=result.data_id, summary=result.summary[:500],
                     elapsed_ms=round(1000 * (time.monotonic() - started)))
        return result.model_dump(mode="json")

    async def refresh_http(request):
        try:
            return JSONResponse(await refresh())
        except (OSError, ValueError, yaml.YAMLError):
            return JSONResponse({"error": "服务配置无效，保留上次目录"}, status_code=400)

    def audit_denial(trace_id, path, supplied):
        endpoint = path if path in {"/mcp", "/admin/refresh"} else "其他入口"
        reason = "凭证不匹配" if supplied else "无凭证"
        traces.event(trace_for(trace_id), "auth", "denied", summary=f"{endpoint} {reason}")

    app = mcp_app(server, on_start=refresh, routes=[Route("/admin/refresh", refresh_http, methods=["POST"])])
    return ServiceAuth(app, key, audit_denial)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="启动统一 MCP Gateway")
    parser.add_argument("--config", default="config/gateway.yaml")
    parser.add_argument("--port", type=int, default=8770)
    args = parser.parse_args()
    uvicorn.run(build_gateway(args.config, os.environ.get("GATEWAY_API_KEY"), TraceStore(),
                              os.environ.get("RISK_SERVICE_KEY")),
                host="127.0.0.1", port=args.port, access_log=False)
