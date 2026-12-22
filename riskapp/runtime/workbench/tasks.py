"""网页任务接口。SQLite 保存任务与事件，报告和输入按已有本地引用读取。"""
import asyncio
import hashlib
import json
import re
from contextlib import asynccontextmanager
from typing import Annotated, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from riskapp.integrations.models import client as models
from riskapp.market.coverage import FIRST, LAST
from riskapp.runtime.workbench.inputs import Selection, freeze
from riskapp.simulation.workspace import VERSION as SIM_VERSION
from riskapp.simulation.workspace import freeze_simulation
from riskapp.agent.executor import ExecutionError, check_analysis_tools, execute_task
from riskapp.market.live_data import is_public_day, live_refs
from riskapp.market.snapshots import list_snapshots, load_snapshot
from riskapp.market.synchronization import MarketSync, sync_enabled
from riskapp.integrations.models.client import ModelAccessError, provider_status, resolve_selection
from riskapp.qa.api import QARuntime, require_local_qa
from riskapp.reports.archive import data_root, report_directory
from riskapp.simulation.scenarios import SCENARIOS
from riskapp.runtime.records.tracing import TraceStore

router = APIRouter(prefix="/api")
TERMINAL = {"completed", "partial", "failed"}
MAX_EVENT_ID = 2**63 - 1


class TaskInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    data_id: str | None = Field(default=None, min_length=1, max_length=200)
    provider: str = Field(pattern=r"^(deepseek|kimi|gpt|gemini|local_[a-f0-9]{16})$")
    # 兼容原综合分析请求，网页任务始终保留全部指标。
    mode: Literal["comprehensive"] = "comprehensive"
    model: str | None = Field(default=None, min_length=1, max_length=200)
    reasoning_effort: str | None = Field(default=None, min_length=1, max_length=24)
    goal: str = Field(default="", max_length=2000)
    workbench: Selection | None = None


def require_local_action(request: Request):
    origin = request.headers.get("origin")
    if origin is not None and origin != str(request.base_url).rstrip("/"):
        raise HTTPException(403, "请从当前本地页面发起操作")


@asynccontextmanager
async def lifespan(app):
    app.state.traces = TraceStore()
    app.state.instance_id = uuid4().hex
    await asyncio.to_thread(app.state.traces.close_interrupted)
    app.state.report_qa = QARuntime(app.state.traces.path.with_name("report_qa.sqlite3"))
    app.state.workers = set()
    app.state.configuration_lock = asyncio.Lock()
    app.state.market_sync = MarketSync()
    try:
        yield
    finally:
        await app.state.market_sync.stop()
        workers = list(app.state.workers)
        for worker in workers:
            worker.cancel()
        await asyncio.gather(*workers, return_exceptions=True)


@asynccontextmanager
async def configuration_change(request: Request):
    """提交到加入 workers 之间，避免网关目录或模型配置同时变更。"""
    async with request.app.state.configuration_lock:
        if any(not worker.done() for worker in request.app.state.workers):
            raise HTTPException(409, "正在运行分析，请在任务结束后重试。")
        yield


async def reserve_submission(request: Request):
    async with request.app.state.configuration_lock:
        yield


def read_task(store, trace_id):
    row = store.get_task(trace_id)
    if row is None:
        raise HTTPException(404, "未找到此任务")
    return row


@router.get("/market-sync")
async def sync_status(request: Request, response: Response):
    response.headers["Cache-Control"] = "no-store"
    return request.app.state.market_sync.status()


@router.post("/market-sync")
async def sync_market(request: Request, response: Response):
    require_local_action(request)
    if (request.headers.get("x-workbench-action") != "sync" or not re.fullmatch(
            r"(?:127\.0\.0\.1|localhost|\[::1\])(?::\d{1,5})?", request.headers.get("host", "").lower())):
        raise HTTPException(403, "请在本机工作台同步行情。")
    if request.query_params or (await request.body()).strip() not in (b"", b"{}"):
        raise HTTPException(422, "自动同步不接受自定义请求参数。")
    response.headers["Cache-Control"] = "no-store"
    return request.app.state.market_sync.start(request.app, request.headers.get("x-sync-trigger", "open"))


@router.get("/samples")
def samples(response: Response):
    response.headers["Cache-Control"] = "no-store"
    if sync_enabled():
        response.headers["X-Market-Sync"] = "1"
    selected = []
    manifest = data_root() / "scenarios_v4.json"
    if not manifest.is_file():
        manifest = data_root() / "scenarios.json"
    if manifest.is_file():
        refs = json.loads(manifest.read_bytes())
        for scenario, label in SCENARIOS.items():
            if scenario in refs:
                doc = load_snapshot(refs[scenario])
                if not FIRST <= doc["as_of"] <= LAST:
                    continue
                selected.append({"data_id": doc["data_id"], "as_of": doc["as_of"], "source": doc["source"],
                                 "label": label, "scenario": scenario})
    # 索引已按日期和保存时间升序排列。同日选最新版本，界面按日期倒序展示。
    by_date = {row["as_of"]: row["data_id"] for row in list_snapshots(source="real")
               if FIRST <= row["as_of"] <= LAST}
    by_date.update(live_refs())
    for day, info in reversed(by_date.items()):
        selected.append({"data_id": info, "as_of": day, "source": "real", "label": f"{day} 真实市场"})
    return selected


async def run_submitted(store, trace_id, inputs, provider, capture_rules=None):
    try:
        hooks = {"capture_rules": capture_rules} if capture_rules else {}
        await execute_task(store=store, trace_id=trace_id, provider=provider, **inputs, **hooks)
    except (Exception, asyncio.CancelledError) as exc:
        # execute_task 会保存工具和模型错误；也要处理启动前异常、服务正常关闭造成的取消。
        if store.status(trace_id) not in TERMINAL:
            reason = "网页服务已关闭，任务中断。" if isinstance(exc, asyncio.CancelledError) else "任务执行器启动失败。"
            store.event(trace_id, "task", "failed", data_id=inputs["data_id"], summary=reason)
            store.finish_task(trace_id, "failed", result={"error": reason, "data_id": inputs["data_id"]})
        if isinstance(exc, asyncio.CancelledError):
            raise


@router.get("/submissions/{request_id}", dependencies=[Depends(reserve_submission)])
def lookup_submission(request_id: UUID, request: Request, response: Response):
    require_local_action(request)
    response.headers["Cache-Control"] = "no-store"
    row = request.app.state.traces.submission(request_id.hex)
    return {"trace_id": row["trace_id"] if row else None}


def _received(previous, fingerprint):
    if previous["fingerprint"] != fingerprint:
        raise HTTPException(409, "此次提交编号已关联另一组分析条件。")
    return {"trace_id": previous["trace_id"], "reused": True}


@router.post("/tasks", status_code=202, dependencies=[Depends(reserve_submission)])
async def create_task(body: TaskInput, request: Request,
                      x_submission_id: Annotated[UUID | None, Header()] = None):
    require_local_action(request)
    with_qa = request.headers.get("x-report-qa") == "start"
    if with_qa:
        require_local_qa(request)
    store = request.app.state.traces
    key = (x_submission_id or uuid4()).hex
    fingerprint = hashlib.sha256(body.model_dump_json().encode()).hexdigest()
    if x_submission_id and (previous := store.submission(key)):
        return _received(previous, fingerprint)
    simulated = body.workbench is not None and body.workbench.market == "simulated"
    if simulated == (body.data_id is not None):
        raise HTTPException(422, "请在交易日和独立模拟场景中选择一种行情来源。")
    try:
        if not provider_status(body.provider)["configured"]:
            raise HTTPException(503, "尚未配置 API Key，请选择已配置的模型。")
        choice = resolve_selection(body.provider, body.model, body.reasoning_effort)
        names = models.selection_names(body.provider, choice["model"])
    except ModelAccessError as exc:
        raise HTTPException(422, str(exc)) from None
    if not simulated:
        ref = body.data_id
        try:
            snap = await asyncio.to_thread(load_snapshot, ref)
        except (FileNotFoundError, ValueError):
            raise HTTPException(404, "找不到对应的数据快照") from None
        if not is_public_day(snap["as_of"], ref):
            raise HTTPException(422, "预热数据不能用作网页研究日期")
        if "workbench" in snap or snap.get("simulation", {}).get("version") == SIM_VERSION:
            raise HTTPException(422, "已冻结的分析输入仅供回放，请重新选择市场。")
    # reserve_submission 锁内检查。工具缺失时不创建冻结快照、任务或模型请求。
    try:
        await check_analysis_tools()
    except ExecutionError as exc:
        raise HTTPException(503, str(exc)) from None
    if simulated:
        try:
            ref, snap = await asyncio.to_thread(freeze_simulation, body.workbench)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        except (OSError, KeyError):
            raise HTTPException(503, "无法生成独立模拟场景，请检查本机模拟样本。") from None
    trace_id = "web-" + uuid4().hex
    inputs = {"as_of": snap["as_of"], "source": snap["source"], "data_id": ref,
              "mode": body.mode, "goal": body.goal, "model": choice["model"],
              "reasoning_effort": choice["reasoning_effort"], **names}
    if body.workbench is not None and not simulated:
        try:
            inputs["data_id"], inputs["workbench"] = await asyncio.to_thread(freeze, snap, body.workbench)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        except (OSError, KeyError):
            raise HTTPException(503, "锁定交易日与模拟输入失败，请核对本地行情。") from None
    # 仅从已校验的不可变快照识别模拟测试，浏览器不提供分级、预算或计算结果。
    if snap.get("simulation") and snap["source"] == "simulated":
        inputs["simulation"] = snap["simulation"]
    previous = store.queue_task(trace_id, dict(inputs, provider=body.provider), body.provider,
                                submission=(key, fingerprint))
    if previous:
        return _received(previous, fingerprint)
    capture = request.app.state.report_qa.capture_rules if with_qa else None
    worker = asyncio.create_task(run_submitted(store, trace_id, inputs, body.provider, capture))
    workers = request.app.state.workers
    workers.add(worker)
    worker.add_done_callback(workers.discard)
    # 已接纳的任务不因偏好保存失败而中断，避免用户重复提交同一分析。
    from riskapp.integrations.models import storage as model_store
    try:
        model_store.remember(choice)
    except (ModelAccessError, OSError):
        store.event(trace_id, "preference", "warning", summary="本次选用的模型未能保存为上次偏好。")
    if with_qa:
        # 临时凭据仅交给提交这次正式任务的页面，不写入任务、事件或报告。
        return {"trace_id": trace_id, "qa_session": request.app.state.report_qa.open(trace_id)}
    return {"trace_id": trace_id}


@router.get("/tasks")
def recent_tasks(request: Request, limit: Annotated[int, Query(ge=1, le=500)] = 50):
    return request.app.state.traces.recent(limit)


@router.get("/tasks/{trace_id}")
def task(trace_id: str, request: Request):
    return read_task(request.app.state.traces, trace_id)


@router.get("/tasks/{trace_id}/timeline")
def timeline(trace_id: str, request: Request):
    store = request.app.state.traces
    if store.status(trace_id) is None:
        raise HTTPException(404, "未找到此任务")
    return store.events(trace_id)


@router.get("/tasks/{trace_id}/events")
async def events(trace_id: str, request: Request, after: Annotated[int, Query(ge=0, le=MAX_EVENT_ID)] = 0,
                 last_event_id: Annotated[int | None, Header(ge=0, le=MAX_EVENT_ID, alias="Last-Event-ID")] = None):
    store = request.app.state.traces
    if store.status(trace_id) is None:
        raise HTTPException(404, "未找到此任务")

    async def stream():
        cursor = max(after, last_event_id or 0)
        yield ": connected\n\n"
        while True:
            # 先读状态，再读事件，避免在末条事件提交后、读取终态前出现漏帧。
            status = store.status(trace_id)
            rows = store.events(trace_id, cursor)
            for row in rows:
                cursor = row["event_id"]
                yield f"id: {cursor}\nevent: trace\ndata: {json.dumps(row, ensure_ascii=False)}\n\n"
            if status in TERMINAL:
                yield f"event: done\ndata: {json.dumps({'status': status})}\n\n"
                return
            await asyncio.sleep(0.25)

    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@router.get("/tasks/{trace_id}/report.{fmt}")
def report(trace_id: str, fmt: Literal["json", "md"], request: Request):
    row = read_task(request.app.state.traces, trace_id)
    directory = report_directory(trace_id)
    stored = (directory / "report.json").relative_to(data_root()).as_posix()
    path = directory / f"report.{fmt}"
    if row["report_path"] != stored or not path.is_file():
        raise HTTPException(404, "此任务尚无可读取的归档报告")
    filename = None
    current = ((row["result"].get("report") or {}).get("reading") or {}).get("version") == "reading-v2"
    if current:
        from riskapp.reports.interpretation import quality_tags
        tags = "".join(quality_tags(row["result"]["risk"])).replace("/", "／")
    if desk := row["inputs"].get("workbench"):
        from riskapp.reports.archive import desk_label
        if current:
            book = "【模拟持仓】" + desk["portfolio"] if desk.get("portfolio") else ""
            label = "【真实市场】" + book + tags
        else:
            label = desk_label(row["result"]["risk"])
        filename = f'{label}50ETF风险报告_{row["inputs"]["as_of"]}_{trace_id[-10:]}.{fmt}'
    if sim := row["inputs"].get("simulation"):
        degraded = "【降级数据】" if row["result"]["risk"]["simulation"]["degraded"] else ""
        if current:
            degraded = tags
        if sim.get("version") == SIM_VERSION:
            book = "【模拟持仓】" + sim["portfolio"] if sim.get("portfolio") else ""
            filename = f'【模拟市场】{book}{degraded}{sim["scenario"]}_{sim["strength"]}_50ETF期权风险报告_{trace_id[-10:]}.{fmt}'
        else:
            filename = (f'【模拟测试】{degraded}{sim["scenario"]}_{sim["portfolio"]}'
                        f'_50ETF期权风险报告_{trace_id[-10:]}.{fmt}')
    return FileResponse(path, media_type="application/json" if fmt == "json" else "text/markdown",
                        filename=filename)
