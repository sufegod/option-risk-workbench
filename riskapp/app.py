"""本地 Web 应用入口与各模块共用的接口样例。"""
from riskapp import paths
import asyncio
import json
import re
from pathlib import Path
from typing import Literal

import httpx
from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from riskapp.integrations.mcp.contracts import ToolRequest, ToolResult
from riskapp.runtime.workbench.api import router as desk_router
from riskapp.integrations.mcp.management import Directory
from riskapp.integrations.mcp.management import router as gateway_admin
from riskapp.integrations.mcp.client import GatewayClient
from riskapp.integrations.mcp.types import GatewayError
from riskapp.market.snapshots import list_snapshots, load_snapshot
from riskapp.integrations.models.management import router as model_admin
from riskapp.integrations.models.client import ModelAccessError
from riskapp.qa.api import router as qa_router
from riskapp.simulation.api import router as simulation_router
from riskapp.agent.skill_loader import load_catalog, tool_directory
from riskapp.runtime.records.search import router as records_router
from riskapp.runtime.workbench.tasks import (
    configuration_change,
    lifespan,
    require_local_action,
    router,
)
from riskapp.agent.catalog import public_skills, public_tools


class ContractExample(BaseModel):
    request: ToolRequest
    result: ToolResult


app = FastAPI(title="50ETF 期权风险分析", version="0.23.0", lifespan=lifespan)
EXAMPLE = paths.EXAMPLES / "contract.json"
STATIC = paths.STATIC
app.include_router(router)
app.include_router(qa_router)
app.include_router(records_router)
app.include_router(simulation_router)
app.include_router(desk_router)
app.mount("/static", StaticFiles(directory=STATIC, check_dir=False), name="static")


async def local_management(request: Request, response: Response):
    require_local_action(request)
    host = request.headers.get("host", "").lower()
    if not re.fullmatch(r"(?:127\.0\.0\.1|localhost|\[::1\])(?::\d{1,5})?", host):
        raise HTTPException(403, "请从本机工作台访问管理功能。")
    if request.method != "GET" and request.headers.get("x-workbench-action") != "manage":
        raise HTTPException(403, "请从工作台管理窗口发起操作。")
    response.headers["Cache-Control"] = "no-store"
    if request.url.path in {"/api/model-admin/sync", "/api/model-admin/manage", "/api/model-admin/import",
                            "/api/gateway/config", "/api/gateway/check", "/api/gateway/probe"}:
        async with configuration_change(request):
            yield
    else:
        yield


app.include_router(model_admin, dependencies=[Depends(local_management)])
app.include_router(gateway_admin, dependencies=[Depends(local_management)])


@app.exception_handler(ModelAccessError)
async def model_error(request: Request, exc: ModelAccessError):
    return JSONResponse({"detail": str(exc)}, status_code=503, headers={"Cache-Control": "no-store"})


@app.exception_handler(RequestValidationError)
async def validation_error(request: Request, exc: RequestValidationError):
    # 默认的字段校验错误会回显输入，包括未通过校验的凭据。
    if request.url.path.startswith("/api/records/"):
        return JSONResponse({"detail": "请核对任务记录筛选条件。"},
                            status_code=422, headers={"Cache-Control": "no-store"})
    if request.url.path.startswith("/api/report-qa/"):
        return JSONResponse({"detail": "请核对提问编号，问题与引用各限 2000 字。"},
                            status_code=422, headers={"Cache-Control": "no-store"})
    if request.url.path.startswith("/api/model-admin/"):
        return JSONResponse({"detail": "接入参数无效，请检查厂商、服务地址和输入内容。"},
                            status_code=422, headers={"Cache-Control": "no-store"})
    return await request_validation_exception_handler(request, exc)


@app.get("/", include_in_schema=False)
def index():
    return FileResponse(STATIC / "index.html", media_type="text/html", headers={"Cache-Control": "no-cache"})


@app.get("/api/health")
async def health(request: Request, response: Response = None) -> dict[str, str | bool]:
    busy = request.app.state.configuration_lock.locked() or any(
        not worker.done() for worker in request.app.state.workers
    )
    if response is not None:
        response.headers["Cache-Control"] = "no-store"
    result = {"status": "ok", "service": "option-risk-web", "busy": busy}
    if instance := getattr(request.app.state, "instance_id", None):
        result["instance_id"] = instance
    return result


@app.get("/api/contract-example", response_model=ContractExample)
def contract_example() -> ContractExample:
    """返回经共享类型校验的模拟消息，供三个模块进行本地联调。"""
    return ContractExample.model_validate(json.loads(EXAMPLE.read_text(encoding="utf-8")))


@app.get("/api/models")
def models(response: Response):
    from riskapp.integrations.models.client import ModelAccessError, provider_catalog
    response.headers["Cache-Control"] = "no-store"
    try:
        return provider_catalog()
    except ModelAccessError as exc:
        raise HTTPException(503, str(exc)) from None


@app.get("/api/skills")
def skill_list(response: Response, scope: Literal["analysis", "all"] = "analysis"):
    response.headers["Cache-Control"] = "no-store"
    if scope == "all":
        return public_skills()
    try:
        return [item.public() for item in load_catalog().values()]
    except ValueError as exc:
        raise HTTPException(503, str(exc)) from None


@app.get("/api/snapshots")
def snapshots():
    return list_snapshots()


@app.get("/api/snapshots/{data_id}")
def snapshot(data_id: str):
    try:
        return load_snapshot(data_id)
    except (ValueError, FileNotFoundError):
        raise HTTPException(404, "找不到对应的数据快照") from None


@app.get("/api/gateway/tools")
async def gateway_tools(response: Response, scope: Literal["analysis", "all"] = "analysis"):
    response.headers["Cache-Control"] = "no-store"
    try:
        if scope == "all":
            # 使用与网关管理相同的可用性判据。问答工具不经过主分析的 MCP 列表。
            client = GatewayClient()
            status = Directory.model_validate(await client.status(builtin=True)).public(client.url)
            available = {t["name"] for s in status["services"] if not s["external"]
                         for t in s["tools"] if t["available"]}
            return await asyncio.to_thread(public_tools, available)
        return tool_directory(await GatewayClient().list_tools())
    except (GatewayError, httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError):
        raise HTTPException(503, "网关目录暂时不可用，请检查网关或目录配置。") from None


@app.post("/api/gateway/refresh")
async def refresh_gateway(request: Request):
    from riskapp.agent.skill_loader import TOOL_DETAILS

    require_local_action(request)
    try:
        async with configuration_change(request):
            result = await GatewayClient().refresh()
        names = sorted(set(result["tools"]) & TOOL_DETAILS.keys())
        services = {}
        for service in sorted({name.split("__")[0] for name in TOOL_DETAILS}):
            status = result["services"].get(service, {}).get("status")
            if status not in ("online", "disabled", "unavailable"):
                status = "unavailable"
            services[service] = {"status": status,
                                 "tool_count": sum(n.startswith(service + "__") for n in names)}
        return {"services": services, "tools": names}
    except (GatewayError, httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError):
        raise HTTPException(503, "网关目录刷新失败，请检查服务状态及配置。") from None
