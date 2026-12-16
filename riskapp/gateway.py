"""根据 YAML 发现工具，从同一目录执行白名单检查与路由。"""
import argparse
import asyncio
import os
import re
import tempfile
import time
import uuid
from hashlib import sha256
from pathlib import Path

import uvicorn
import yaml
from mcp.server import Server
from pydantic import BaseModel, ConfigDict, ValidationError, field_validator
from starlette.responses import JSONResponse
from starlette.routing import Route

from riskapp.gateway_client import (
    SERVICE_NAMES,
    Timeout,
    TimeoutUpdate,
    discover,
    invoke,
    local_url,
    transport_error,
)
from riskapp.gateway_transport import ServiceAuth, mcp_app
from riskapp.gateway_types import GatewayError, RequestArguments
from riskapp.skill_catalog import TOOL_DETAILS
from riskapp.tracing import TraceStore, now


class Service(BaseModel):
    model_config = ConfigDict(extra="forbid")
    url: str
    enabled: bool = True
    timeout: Timeout = 10

    @field_validator("url")
    @classmethod
    def check_local_url(cls, value):
        return local_url(value)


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


def _load_yaml(raw):
    # YAML 的重复键默认会被覆盖，此处明确拒绝以免同一服务意外重定向。
    class UniqueKeys(yaml.SafeLoader):
        def construct_mapping(self, node, deep=False):
            keys = [self.construct_object(key) for key, _ in node.value]
            if len(set(keys)) != len(keys):
                raise ValueError("配置存在重复键")
            return super().construct_mapping(node, deep)

    return yaml.load(raw.decode("utf-8-sig"), Loader=UniqueKeys)


def read_config(path):
    return Registry.model_validate(_load_yaml(Path(path).read_bytes()))


class ConfigConflict(Exception):
    """用户打开设置之后，运行目录或磁盘配置已变化。"""


def _edit_timeouts(raw, config, timeouts):
    # 按 YAML 节点位置原地替换数值，保留原注释、换行、排列和所有只读字段。
    text = raw.decode("utf-8")
    root = yaml.compose(text, Loader=yaml.SafeLoader)
    services = next(node for key, node in root.value if key.value == "services")
    expected = config.model_copy(deep=True)
    edits = []
    for key, service in services.value:
        name = key.value
        if name not in timeouts or timeouts[name] == config.services[name].timeout:
            continue
        seconds = timeouts[name]
        expected.services[name].timeout = seconds
        value = str(int(seconds)) if seconds.is_integer() else yaml.safe_dump(seconds).splitlines()[0]
        node = next((node for field, node in service.value if field.value == "timeout"), None)
        if node is not None:
            edits.append((node.start_mark.index, node.end_mark.index, value))
        else:
            # 旧配置可省略 timeout，插入在第一个字段之前。
            mark = service.value[0][0].start_mark
            newline = "\r\n" if "\r\n" in text else "\n"
            separator = ", " if service.flow_style else newline + " " * mark.column
            edits.append((mark.index, mark.index, "timeout: " + value + separator))
    for start, end, replacement in sorted(edits, reverse=True):
        text = text[:start] + replacement + text[end:]
    changed = text.encode("utf-8")
    if Registry.model_validate(_load_yaml(changed)) != expected:
        raise ValueError("更新涉及超时以外的字段")
    return changed, expected


def _save_timeouts(path, config, revision, update):
    raw = path.read_bytes()
    if revision != update.revision or sha256(raw).hexdigest() != revision:
        raise ConfigConflict
    if not update.timeouts.keys() <= config.services.keys():
        raise ConfigConflict
    changed, candidate = _edit_timeouts(raw, config, update.timeouts)
    if changed == raw:
        return config, revision
    # 先校验完整候选配置，再在原目录原子替换。任一步失败均保留原文件和内存目录。
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".gateway-", delete=False) as temp:
            temp_path = Path(temp.name)
            temp.write(changed)
            temp.flush()
            os.fsync(temp.fileno())
        if path.read_bytes() != raw:
            raise ConfigConflict
        os.replace(temp_path, path)
        temp_path = None
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)
    return candidate, sha256(changed).hexdigest()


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
    config_path = Path(config_path).resolve()
    server = Server("option-risk-gateway")
    refresh_lock = asyncio.Lock()
    routes = {}
    config = Registry(services={}, allowlist=set())
    revision = checked_at = None
    status = {}
    active_calls = 0

    async def refresh():
        nonlocal routes, config, revision, checked_at, status
        async with refresh_lock:
            raw = config_path.read_bytes()
            candidate = Registry.model_validate(_load_yaml(raw))
            new_routes = {}
            new_status = {}

            async def scan(name, service):
                if not service.enabled:
                    new_status[name] = {"status": "disabled", "tool_count": 0}
                    return
                try:
                    tools = await discover(service.url, headers=outbound_headers, timeout=service.timeout)
                    for tool in tools:
                        alias = name + "__" + tool.name
                        new_routes[alias] = (name, tool)
                    new_status[name] = {"status": "online", "tool_count": len(tools)}
                except Exception as exc:
                    new_status[name] = {"status": "unavailable", "error": transport_error(exc), "tool_count": 0}

            await asyncio.gather(*(scan(name, service) for name, service in candidate.services.items()))
            if active_calls or raw != config_path.read_bytes():
                raise ConfigConflict
            routes, config, status = new_routes, candidate, new_status
            revision, checked_at = sha256(raw).hexdigest(), now()
            return {"services": status, "tools": sorted(routes.keys() & config.allowlist)}

    @server.list_tools()
    async def list_tools():
        result = []
        for alias in sorted(routes.keys() & config.allowlist):
            service_name, tool = routes[alias]
            meta = {**(tool.meta or {}), "riskapp/timeout": config.services[service_name].timeout}
            result.append(tool.model_copy(update={"name": alias, "meta": meta}))
        return result

    @server.call_tool(validate_input=False)
    async def call_tool(name, arguments):
        nonlocal active_calls
        raw = arguments.get("request", {})
        trace_id = trace_for(raw.get("trace_id") if isinstance(raw, dict) else None)
        if name not in config.allowlist:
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
            service_name, tool = routes[name]
            service = config.services[service_name]
            active_calls += 1
            try:
                result = await invoke(service.url, tool.name, request, headers=outbound_headers, timeout=service.timeout)
            finally:
                active_calls -= 1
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

    def snapshot():
        services = {}
        for name in SERVICE_NAMES:
            if name in config.services:
                service = config.services[name]
                services[name] = {"url": service.url, "timeout": service.timeout, "enabled": service.enabled,
                                  "status": status[name]["status"]}
        return {"services": services, "checked_at": checked_at, "revision": revision,
                "allowlist": sorted(config.allowlist & TOOL_DETAILS.keys()),
                "tools": sorted(routes.keys() & config.allowlist & TOOL_DETAILS.keys())}

    async def admin_http(request):
        nonlocal config, revision
        try:
            if request.method == "PUT":
                try:
                    update = TimeoutUpdate.model_validate_json(await request.body())
                except ValidationError:
                    return JSONResponse({"error": "超时配置无效"}, status_code=422)
            if request.method in {"PUT", "POST"} and (active_calls or refresh_lock.locked()):
                return JSONResponse({"error": "网关忙，请稍后重试"}, status_code=409)
            if request.method == "PUT":
                async with refresh_lock:
                    config, revision = _save_timeouts(config_path, config, revision, update)
            elif request.method == "POST":
                result = await refresh()
                if request.url.path == "/admin/refresh":
                    return JSONResponse(result)
            return JSONResponse(snapshot(), headers={"Cache-Control": "no-store"})
        except ConfigConflict:
            return JSONResponse({"error": "配置已变更，请重新检查连接"}, status_code=409)
        except (OSError, ValueError, TypeError, yaml.YAMLError):
            return JSONResponse({"error": "服务配置无效，保留上次目录"}, status_code=400)

    endpoints = {"/admin/status": "GET", "/admin/check": "POST", "/admin/config": "PUT", "/admin/refresh": "POST"}

    def audit_denial(trace_id, path, supplied):
        endpoint = path if path == "/mcp" or path in endpoints else "其他入口"
        reason = "凭证不匹配" if supplied else "无凭证"
        traces.event(trace_for(trace_id), "auth", "denied", summary=f"{endpoint} {reason}")

    app = mcp_app(server, on_start=refresh,
                  routes=[Route(path, admin_http, methods=[method]) for path, method in endpoints.items()])
    return ServiceAuth(app, key, audit_denial)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="启动统一 MCP Gateway")
    parser.add_argument("--config", default="config/gateway.yaml")
    parser.add_argument("--port", type=int, default=8770)
    args = parser.parse_args()
    uvicorn.run(build_gateway(args.config, os.environ.get("GATEWAY_API_KEY"), TraceStore(),
                              os.environ.get("RISK_SERVICE_KEY")),
                host="127.0.0.1", port=args.port, access_log=False)
