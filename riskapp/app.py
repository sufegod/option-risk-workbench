"""本地 Web 应用入口与各模块共用的接口样例。"""
import json
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from riskapp.contracts import ToolRequest, ToolResult
from riskapp.market import list_snapshots, load_snapshot
from riskapp.gateway_client import GatewayClient
from riskapp.gateway_types import GatewayError
from riskapp.web_tasks import lifespan, require_local_action, router
from pydantic import BaseModel


class ContractExample(BaseModel):
    request: ToolRequest
    result: ToolResult


app = FastAPI(title="50ETF 期权风险分析", version="0.1.0", lifespan=lifespan)
EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "contract.json"
STATIC = Path(__file__).resolve().with_name("static")
app.include_router(router)
app.mount("/static", StaticFiles(directory=STATIC, check_dir=False), name="static")


@app.get("/", include_in_schema=False)
def index():
    return FileResponse(STATIC / "index.html", media_type="text/html")


@app.get("/api/health")
def health() -> dict[str, str]:
    return {"status": "ok", "service": "option-risk-web"}


@app.get("/api/contract-example", response_model=ContractExample)
def contract_example() -> ContractExample:
    """返回经共享类型校验的模拟消息，供三个模块进行本地联调。"""
    return ContractExample.model_validate(json.loads(EXAMPLE.read_text(encoding="utf-8")))


@app.get("/api/models")
def models():
    from riskapp.models import PROVIDERS, provider_status

    return [{k: v for k, v in provider_status(name).items() if k in {"provider", "model", "configured"}}
            for name in PROVIDERS]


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
        return await GatewayClient().list_tools()
    except GatewayError as exc:
        raise HTTPException(503, str(exc)) from None


@app.post("/api/gateway/refresh")
async def refresh_gateway(request: Request):
    require_local_action(request)
    try:
        return await GatewayClient().refresh()
    except GatewayError as exc:
        raise HTTPException(503, str(exc)) from None
