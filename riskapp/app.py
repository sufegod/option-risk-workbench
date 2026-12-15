"""本地 Web 应用入口与各模块共用的接口样例。"""
import json
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from riskapp.contracts import ToolRequest, ToolResult
from riskapp.market import list_snapshots, load_snapshot
from riskapp.skill_catalog import load_catalog, tool_directory
from riskapp.gateway_client import GatewayClient
from riskapp.gateway_types import GatewayError
from riskapp.web_tasks import lifespan, require_local_action, router
from riskapp.simulation import router as simulation_router
from riskapp.desk_api import router as desk_router
from pydantic import BaseModel


class ContractExample(BaseModel):
    request: ToolRequest
    result: ToolResult


app = FastAPI(title="50ETF 期权风险分析", version="0.5.0", lifespan=lifespan)
EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "contract.json"
STATIC = Path(__file__).resolve().with_name("static")
app.include_router(router)
app.include_router(simulation_router)
app.include_router(desk_router)
app.mount("/static", StaticFiles(directory=STATIC, check_dir=False), name="static")


@app.get("/", include_in_schema=False)
def index():
    return FileResponse(STATIC / "index.html", media_type="text/html", headers={"Cache-Control": "no-cache"})


@app.get("/api/health")
def health() -> dict[str, str]:
    return {"status": "ok", "service": "option-risk-web"}


@app.get("/api/contract-example", response_model=ContractExample)
def contract_example() -> ContractExample:
    """返回经共享类型校验的模拟消息，供三个模块进行本地联调。"""
    return ContractExample.model_validate(json.loads(EXAMPLE.read_text(encoding="utf-8")))


@app.get("/api/models")
def models():
    from riskapp.models import provider_catalog
    return provider_catalog()


@app.get("/api/skills")
def skill_list():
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
async def gateway_tools():
    try:
        return tool_directory(await GatewayClient().list_tools())
    except (GatewayError, ValueError, KeyError, TypeError, AttributeError):
        raise HTTPException(503, "网关目录暂时不可用，请检查网关或目录配置。") from None


@app.post("/api/gateway/refresh")
async def refresh_gateway(request: Request):
    import httpx
    from riskapp.skill_catalog import TOOL_DETAILS

    require_local_action(request)
    try:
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
