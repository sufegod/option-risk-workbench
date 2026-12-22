"""根据本机配置发现工具。目录、授权检查与转发共用一次发布的运行快照。"""
import argparse
import asyncio
import json
import os
import re
import secrets
import time
import uuid
from dataclasses import dataclass, field
from urllib.parse import urlsplit

import anyio
import httpx
import uvicorn
import yaml
from mcp.server import Server
from mcp.types import Tool
from pydantic import ValidationError
from starlette.responses import JSONResponse
from starlette.routing import Route

from riskapp.integrations.mcp.client import (
    BUILTIN_TITLES,
    SERVICE_NAMES,
    TOOL_NAME,
    DirectoryUpdate,
    ExternalProbe,
    TimeoutUpdate,
    discover,
    invoke,
    session,
    transport_error,
)
from riskapp.integrations.mcp.qa_tools import (
    QA_TOOL_DETAILS,
    QAAudit,
    QAError,
    check_request,
    invoke_qa,
    qa_success,
)
from riskapp.integrations.mcp.registry import (
    ConfigConflict,
    DiscoveryFailed,
    ExternalService,
    GatewayFiles,
    external_service,
    read_config,
)
from riskapp.integrations.mcp.transport import ServiceAuth, mcp_app
from riskapp.integrations.mcp.types import GatewayError, RequestArguments
from riskapp.runtime.records.tracing import TraceStore, now

__all__ = ["build_gateway", "read_config"]


def trace_for(raw):
    if isinstance(raw, str) and re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", raw):
        return raw
    return "gateway-" + uuid.uuid4().hex


def _safe_error(exc):
    if isinstance(exc, BaseExceptionGroup):
        return _safe_error(exc.exceptions[0])
    if isinstance(exc, DiscoveryFailed):
        return str(exc)
    if isinstance(exc, httpx.HTTPStatusError):
        return "auth" if exc.response.status_code in (401, 403) else "http"
    if isinstance(exc, (httpx.TimeoutException, TimeoutError)):
        return "timeout"
    if isinstance(exc, (OSError, httpx.NetworkError)):
        return "connection"
    return "protocol"


@dataclass
class Discovery:
    status: str
    tools: dict[str, Tool] = field(default_factory=dict)
    error: str | None = None
    checked_at: str = field(default_factory=now)

    def descriptions(self, external):
        return {alias: (tool.description or "")[:1000] if external else BUILTIN_TITLES[alias]
                for alias, tool in self.tools.items() if external or alias in BUILTIN_TITLES}


class Directory:
    def __init__(self, path, key, service_key):
        self.files = GatewayFiles(path)
        self.key = key
        self.service_key = service_key
        self.lock = asyncio.Lock()
        self.active_calls = 0

    def _publish(self, cfg, external, revision, scans):
        self.builtin, self.external, self.revision = cfg, external, revision
        self.services = {**cfg.services, **external}
        self.scans = scans
        self.checked_at = max((item.checked_at for item in scans.values()), default=now())
        # 外部服务的授权只能来自外部注册表，YAML 中的同名项不能绕过授权。
        self.allowed = {alias for alias in cfg.allowlist if alias.split("__", 1)[0] in cfg.services}
        self.allowed.update(alias for item in external.values() for alias in item.allowed)
        self.routes = {alias: (name, tool) for name, scan in scans.items()
                       for alias, tool in scan.tools.items() if alias in self.allowed}

    def _token(self, name, service, cfg):
        if not isinstance(service, ExternalService):
            return self.service_key
        ports = {urlsplit(item.url).port for item in cfg.services.values()}
        ports.add(urlsplit(os.environ.get("GATEWAY_URL", "http://127.0.0.1:8770/mcp")).port)
        if urlsplit(service.url).port in ports:
            raise DiscoveryFailed("protocol")
        token = service.token(name)
        if token in (self.key, self.service_key):
            raise DiscoveryFailed("credential")
        return token

    @staticmethod
    def _headers(token):
        return {"Authorization": "Bearer " + token} if token else {}

    @staticmethod
    def _echoes_secret(item, token):
        if not token:
            return False
        encoded = json.dumps(token)[1:-1]
        payload = item.model_dump_json(exclude_none=True)
        # 短值可能同时出现在 JSON 的字段名里。始终防止原样或带 Bearer 的凭据回显。
        return ((len(token) >= 6 and encoded in payload) or '"'+encoded+'"' in payload
                or 'Bearer '+encoded in payload or token in (getattr(item, "description", "") or ""))

    async def _scan(self, name, service, cfg, startup=False):
        if not service.enabled:
            return Discovery("disabled")
        try:
            token = self._token(name, service, cfg)
            external = isinstance(service, ExternalService)
            # 外部离线不能拖住内置服务启动，此后手动检查按用户配置的完整超时执行。
            timeout = min(2, service.timeout) if external and startup else service.timeout
            tools = await discover(service.url, headers=self._headers(token), timeout=timeout)
            if external and len(tools) > 256:
                return Discovery("unavailable", error="protocol")
            found = {}
            for tool in tools:
                alias = name + "__" + tool.name
                if not re.fullmatch(TOOL_NAME, tool.name) or alias in found:
                    return Discovery("unavailable", error="protocol")
                if external and self._echoes_secret(tool, token):
                    return Discovery("unavailable", error="credential")
                found[alias] = tool
            return Discovery("online", found)
        except Exception as exc:  # noqa: BLE001 单个服务发现失败不影响其他服务
            return Discovery("unavailable", error=_safe_error(exc))

    async def refresh(self, name=None, *, startup=False):
        async with self.lock:
            if name is None:
                cfg, external, revision = self.files.read()
                pending = {**cfg.services, **external}
                scans = {}
            else:
                cfg, external, revision = self.builtin, self.external, self.revision
                self.files.unchanged(revision)
                if name not in self.services:
                    raise ConfigConflict
                pending = {name: self.services[name]}
                scans = self.scans.copy()
            results = await asyncio.gather(*(self._scan(k, v, cfg, startup) for k, v in pending.items()))
            scans.update(zip(pending, results))
            if self.active_calls:
                raise ConfigConflict
            self.files.unchanged(revision)
            self._publish(cfg, external, revision, scans)
            return {"services": {k: {"status": scan.status, "tool_count": len(scan.tools),
                                     **({"error": scan.error} if scan.error else {})}
                                 for k, scan in scans.items()}, "tools": sorted(self.routes)}

    async def start(self):
        await self.refresh(startup=True)

    async def probe(self, item):
        async with self.lock:
            self.files.unchanged(self.revision)
            service = external_service(item.name, item, self.external.get(item.name))
            scan = await self._scan(item.name, service, self.builtin)
            if scan.error:
                raise DiscoveryFailed(scan.error)
            return {"tools": [{"name": key, "description": description}
                              for key, description in scan.descriptions(True).items()]}

    async def configure(self, update):
        async with self.lock:
            if self.revision != update.revision:
                raise ConfigConflict
            self.files.unchanged(self.revision)
            cfg, external = self.files.candidate(self.builtin, self.external, update)

            async def changed(name, item):
                old = self.services.get(name)
                # 已启用的内置服务、单独改超时或撤权不需要再连接。
                if name in external:
                    replaced = not old or (old.url, old.auth, old.secret) != (item.url, item.auth, item.secret)
                    granted = set(item.allowed) if replaced else set(item.allowed).difference(old.allowed)
                    if not replaced and not item.enabled:
                        if not granted <= self.scans[name].tools.keys():
                            raise DiscoveryFailed("protocol")
                        return self.scans[name] if not old.enabled else Discovery("disabled")
                    if replaced or granted:
                        scan = await self._scan(name, item.model_copy(update={"enabled": True}), cfg)
                        if scan.error or not granted <= scan.tools.keys():
                            raise DiscoveryFailed(scan.error or "protocol")
                        return scan if item.enabled else Discovery("disabled")
                if old.enabled != item.enabled:
                    return await self._scan(name, item, cfg)
                return self.scans[name]

            pending = {**cfg.services, **external}
            results = await asyncio.gather(*(changed(k, v) for k, v in pending.items()), return_exceptions=True)
            for result in results:
                if isinstance(result, BaseException):
                    raise result
            if self.active_calls:
                raise ConfigConflict
            revision = self.files.commit(self.revision, self.builtin, cfg, self.external, external)
            self._publish(cfg, external, revision, dict(zip(pending, results)))

    def snapshot(self, *, builtin=False):
        services = {}
        for name in (SERVICE_NAMES if builtin else (*SERVICE_NAMES, *self.external)):
            if name not in self.services:
                continue
            item = self.services[name]
            scan = self.scans[name]
            ext = name in self.external
            services[name] = {
                "url": item.url, "timeout": item.timeout, "enabled": item.enabled,
                "status": scan.status, "external": ext, "label": item.label if ext else name.title(),
                "auth": item.auth if ext else "none", "checked_at": scan.checked_at,
                "discovered": scan.descriptions(ext), **({"error": scan.error} if scan.error else {}),
            }
        public = self.allowed.intersection(BUILTIN_TITLES)
        if not builtin:
            public.update(alias for item in self.external.values() for alias in item.allowed)
        return {"directory_version": 2, "services": services, "checked_at": self.checked_at,
                "revision": self.revision, "allowlist": sorted(public),
                "tools": sorted(self.routes.keys() & public)}

    async def external_call(self, name, service, tool, arguments):
        token = self._token(name, service, self.builtin)
        # 外部 MCP 使用自身的原生参数和结果，不混入金融工具请求、行情、模型配置或内部凭据。
        async with session(service.url, headers=self._headers(token), timeout=service.timeout) as client:
            result = await client.call_tool(tool.name, arguments)
        if result.isError or self._echoes_secret(result, token):
            raise GatewayError("外部服务未返回可用结果")
        return result


def build_gateway(config_path, key, traces, service_key):
    if not key:
        raise ValueError("缺少 GATEWAY_API_KEY")
    if not service_key:
        raise ValueError("缺少 RISK_SERVICE_KEY")
    directory = Directory(config_path, key, service_key)
    server = Server("option-risk-gateway")
    qa_server = Server("option-risk-report-qa")
    audit = QAAudit(traces.path)

    def published_tools(qa):
        result = []
        for alias, (name, tool) in sorted(directory.routes.items()):
            if (alias in QA_TOOL_DETAILS) != qa:
                continue
            meta = {**(tool.meta or {}), "riskapp/timeout": directory.services[name].timeout}
            result.append(tool.model_copy(update={"name": alias, "meta": meta}))
        return result

    @server.list_tools()
    async def list_tools():
        return published_tools(False)

    @qa_server.list_tools()
    async def list_qa_tools():
        return published_tools(True)

    @qa_server.call_tool(validate_input=False)
    async def call_qa(name, arguments):
        # 问答没有通往正式工具或外部服务的分支。先记审计，审计库异常时暂停本次计算。
        started = time.monotonic()
        event_id = None
        status = "failed"
        directory.active_calls += 1
        try:
            if name not in QA_TOOL_DETAILS or name not in directory.allowed:
                raise QAError("denied")
            if name not in directory.routes:
                raise QAError("unavailable")
            service_name, tool = directory.routes[name]
            service = directory.builtin.services[service_name]
            request = (await asyncio.to_thread(check_request, name, arguments)).model_dump()
            ticket = secrets.token_hex(32)
            with anyio.CancelScope(shield=True):
                event_id = await audit.event("running", name, request, ticket=ticket)
            payload = await invoke_qa(service.url, tool.name, request, ticket=ticket,
                                      headers=directory._headers(service_key), timeout=service.timeout)
            result = qa_success(request, payload)
            status = "ok"
        except QAError as exc:
            status = exc.status
            result = exc.response()
        except asyncio.CancelledError:
            status = "timeout"
            raise
        except Exception:  # noqa: BLE001 网关不得回显原始请求、凭据或服务异常
            result = QAError("failed").response()
        finally:
            directory.active_calls -= 1
            if status != "audit" or event_id is not None:
                with anyio.CancelScope(shield=True):
                    try:
                        await audit.event(status, name, arguments.get("qa"), event_id=event_id, started=started)
                    except QAError as exc:
                        result = exc.response()
        return result

    @server.call_tool(validate_input=False)
    async def call_tool(name, arguments):
        raw_qa = arguments.get("qa")
        if name in QA_TOOL_DETAILS or (isinstance(raw_qa, dict) and "request_id" in raw_qa
                                       and "trace_id" in raw_qa and "tool" in raw_qa):
            await audit.event("denied", name, raw_qa)
            return QAError("denied").response()
        service_name = name.split("__", 1)[0]
        external = service_name.startswith("ext_")
        raw = arguments.get("request", {})
        trace_id = trace_for(raw.get("trace_id") if isinstance(raw, dict) and not external else None)
        if name not in directory.allowed:
            label = name if re.fullmatch(r"[A-Za-z0-9_.-]{1,160}", name) else None
            traces.event(trace_id, "tool", "denied", service=service_name if label else None,
                         tool=label, summary="工具不在白名单")
            raise GatewayError("工具不在白名单")
        started = time.monotonic()
        try:
            if name not in directory.routes:
                raise GatewayError("当前目录中没有可用的目标服务")
            service_name, tool = directory.routes[name]
            service = directory.services[service_name]
            directory.active_calls += 1
            try:
                if external:
                    result = await directory.external_call(service_name, service, tool, arguments)
                else:
                    request = RequestArguments.model_validate(arguments).request
                    if request.tool != name or request.trace_id != trace_id:
                        raise GatewayError("调用工具名或追踪编号与约定不符")
                    result = await invoke(service.url, tool.name, request,
                                          headers=directory._headers(service_key), timeout=service.timeout)
            finally:
                directory.active_calls -= 1
        except Exception as exc:  # noqa: BLE001 仅记录下游错误的脱敏摘要
            if isinstance(exc, GatewayError):
                note = str(exc)
            elif external:
                note = f"外部服务不可用（{_safe_error(exc)}）"
            elif isinstance(exc, ValidationError):
                note = "工具输入或输出不符合约定"
            else:
                note = f"下游服务不可用（{transport_error(exc)}）"
            traces.event(trace_id, "tool", "failed", service=service_name, tool=name,
                         summary=note, elapsed_ms=round(1000 * (time.monotonic() - started)))
            raise GatewayError(note) from None
        traces.event(trace_id, "tool", "ok", service=service_name, tool=name,
                     data_id=None if external else result.data_id,
                     summary="外部工具调用完成" if external else result.summary[:500],
                     elapsed_ms=round(1000 * (time.monotonic() - started)))
        return result if external else result.model_dump(mode="json")

    async def admin_http(request):
        path = request.url.path
        try:
            if request.method != "GET" and (directory.active_calls or directory.lock.locked()):
                return JSONResponse({"error": "网关忙，请稍后重试"}, status_code=409)
            if request.method != "GET":
                try:
                    body = json.loads(await request.body() or b"{}")
                    if not isinstance(body, dict):
                        raise TypeError
                    if path == "/admin/config":
                        schema = DirectoryUpdate if "services" in body else TimeoutUpdate
                        body = schema.model_validate(body)
                    elif path == "/admin/probe":
                        body = ExternalProbe.model_validate(body)
                    elif body and (path != "/admin/check" or set(body) != {"name"}
                                   or not isinstance(body["name"], str)):
                        raise ValueError
                except (TypeError, ValueError):
                    return JSONResponse({"error": "配置无效"}, status_code=422)
                if path == "/admin/config":
                    await directory.configure(body)
                elif path == "/admin/probe":
                    return JSONResponse(await directory.probe(body), headers={"Cache-Control": "no-store"})
                else:
                    result = await directory.refresh(body.get("name"))
                    if path == "/admin/refresh":
                        return JSONResponse(result)
            return JSONResponse(directory.snapshot(builtin=request.query_params.get("builtin") == "1"),
                                headers={"Cache-Control": "no-store"})
        except DiscoveryFailed as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)
        except ConfigConflict:
            return JSONResponse({"error": "配置已变更，请重新检查连接"}, status_code=409)
        except (OSError, ValueError, TypeError, yaml.YAMLError):
            return JSONResponse({"error": "服务配置无效，保留上次目录"}, status_code=400)

    endpoints = {"/admin/status": "GET", "/admin/check": "POST", "/admin/config": "PUT",
                 "/admin/refresh": "POST", "/admin/probe": "POST"}

    def audit_denial(trace_id, path, supplied):
        endpoint = path if path == "/mcp" or path in endpoints else "其他入口"
        reason = "凭证不匹配" if supplied else "无凭证"
        traces.event(trace_for(trace_id), "auth", "denied", summary=f"{endpoint} {reason}")

    app = mcp_app(server, on_start=directory.start, qa_server=qa_server,
                  routes=[Route(path, admin_http, methods=[method]) for path, method in endpoints.items()])
    return ServiceAuth(app, key, audit_denial, on_qa_denied=audit.auth_denied)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="启动统一 MCP Gateway")
    parser.add_argument("--config", default="config/gateway.yaml")
    parser.add_argument("--port", type=int, default=8770)
    args = parser.parse_args()
    uvicorn.run(build_gateway(args.config, os.environ.get("GATEWAY_API_KEY"), TraceStore(),
                              os.environ.get("RISK_SERVICE_KEY")),
                host="127.0.0.1", port=args.port, access_log=False)
