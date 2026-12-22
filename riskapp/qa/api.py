"""当前报告的问答接口。正式任务只读，计算使用独立问答入口。"""
import asyncio
import re
import secrets
from datetime import UTC, datetime
from time import monotonic
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from riskapp.qa.records import timeline as qa_timeline
from riskapp.qa import orchestrator as report_qa
from riskapp.qa.records.execution import new_usage, public_row, public_steps
from riskapp.qa.records.storage import QAStore, StoreError


def require_local_qa(request):
    host = request.headers.get("host", "").lower()
    origin = request.headers.get("origin")
    if (not re.fullmatch(r"(?:127\.0\.0\.1|localhost|\[::1\])(?::\d{1,5})?", host)
            or origin is not None and origin != str(request.base_url).rstrip("/")):
        raise HTTPException(403, "请从当前本机工作台访问问答。")


async def local_page(request: Request, response: Response):
    require_local_qa(request)
    if request.headers.get("x-report-qa") != "local":
        raise HTTPException(403, "请从报告窗口操作。")
    response.headers["Cache-Control"] = "no-store"
    try:
        yield
    except StoreError as exc:
        raise HTTPException(503, str(exc)) from None


router = APIRouter(prefix="/api/report-qa", dependencies=[Depends(local_page)])


class Question(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    request_id: UUID
    question: str = Field(min_length=1, max_length=2000)
    quote: str = Field(default="", max_length=2000)


def contains_quote(task, quote):
    result = task["result"]
    report = result.get("report") or {}
    reading = report.get("reading") or {}
    blocks = [reading.get("summary") or report.get("narrative") or ""]
    for item in [*(reading.get("sections") or result.get("highlights") or []),
                 reading.get("limitations") or {}]:
        blocks.append((item.get("title") or "") + (item.get("text") or ""))
    # 浏览器复制列表和换行时会折叠空白。校验后仍按用户所选原文保存。
    selected = "".join(quote.split())
    return any(selected in "".join(block.split()) for block in blocks)


async def read_report(request, trace_id):
    task = await asyncio.to_thread(request.app.state.traces.get_task, trace_id)
    if task is None:
        raise HTTPException(404, "未找到此任务。")
    if task["status"] not in ("completed", "partial") or not task.get("report_path") or not task.get("result"):
        raise HTTPException(409, "请先生成正式报告。")
    return task


class QARuntime:
    """单机工作台。锁仅覆盖短时登记和存取，不覆盖模型调用。"""

    def __init__(self, path):
        self.store = QAStore(path)
        self.lock = asyncio.Lock()
        self.sessions = {}
        self.rules = {}
        self.running = {}
        self.unsaved = {}
        self.progress = {}
        self.timelines = {}

    def open(self, trace_id):
        token = secrets.token_urlsafe(32)
        self.sessions[trace_id] = token
        self.rules.pop(trace_id, None)
        return token

    def capture_rules(self, trace_id, entries):
        """按报告绑定实载规则。用户离开后才完成的任务不再保留专业正文。"""
        if trace_id in self.sessions and trace_id not in self.rules:
            self.rules[trace_id] = {name: row.copy() for name, row in entries.items()}

    def active(self, trace_id, request):
        token = self.sessions.get(trace_id)
        presented = request.headers.get("x-qa-session", "")
        return bool(token and presented.isascii() and secrets.compare_digest(token, presented))

    def require_active(self, trace_id, request):
        if not self.active(trace_id, request):
            raise HTTPException(403, "本次会话已结束，只能查看记录。")

    async def view(self, trace_id, request):
        active = self.active(trace_id, request)
        running = self.running.get(trace_id)
        pending = self.unsaved.get(trace_id) if active else None
        notice = ""
        try:
            rows = await asyncio.to_thread(self.store.rows, trace_id)
        except StoreError:
            if not pending:
                raise
            rows = pending[2]
            notice = "已有记录暂时无法读取。"
        if pending:
            notice += "本轮结果未保存，关闭页面后可能丢失。请恢复保存后再提问。"
        visible = []
        for row in rows:
            if pending and row["request_id"] == pending[0]:
                row = row | pending[1] | {"status": "unsaved"}
            elif row["status"] == "pending" and row["request_id"] != running:
                row = row | {"status": "failed", "detail": "本轮结果未保存，无法恢复。",
                             "usage": {"outcome": "interrupted"}}
            elif row["status"] == "pending":
                # 只读回看也能看到当前轮进度。调用明细等答复结束后一次公开。
                row = row | {"usage": {"steps": self.progress.get(trace_id), "timeline": self.timelines.get(trace_id)}}
            visible.append(public_row(row))
        return {"active": active, "rows": visible, "busy": bool(running), "unsaved": bool(pending), "notice": notice}

    async def run(self, task, body, history):
        trace_id, key = task["trace_id"], str(body.request_id)
        started = monotonic()
        steps = []
        usage = new_usage()

        def record(step):
            if self.running.get(trace_id) != key:
                raise asyncio.CancelledError
            steps.append(step | {"ms": round((monotonic() - started) * 1000)})
            self.progress[trace_id] = steps

        events = []
        self.timelines[trace_id] = events
        token = qa_timeline.begin(started, events)
        try:
            # 保留相邻轮次的状态，防止追问跨过失败回合接到更早的答案。
            record({"label": "核对报告与快照"})
            qa_timeline.emit("verify", "start")
            bound = task | {"_qa_request_id": key, "_qa_progress": record, "_qa_usage": usage}
            if trace_id in self.rules:
                bound["_qa_rules"] = self.rules[trace_id]
            reply = await report_qa.answer(bound, body.question, body.quote, history[-2:])
        except report_qa.QAModelError as exc:
            reply = {"detail": str(exc), "model": exc.usage["calls"][-1]["model"], "usage": exc.usage}
        except ValueError as exc:
            reply = {"detail": str(exc)}
        except (Exception, asyncio.CancelledError):  # noqa: BLE001 不将上游异常、凭据或请求正文写入记录
            usage["outcome"] = "interrupted"
            reply = {"detail": "本轮问答中断，请稍后重试。"}
        finally:
            qa_timeline.end(token)
        reply["elapsed_ms"] = round((monotonic() - started) * 1000)
        steps.append({"label": "本轮未完成" if reply.get("detail") else "答复完成", "ms": reply["elapsed_ms"]})
        recorded = reply.get("usage") or usage
        if reply.get("detail"):
            recorded.setdefault("outcome", "failed")
        events.append({"code": "finish", "state": recorded.get("outcome", "done"),
                       "ms": reply["elapsed_ms"], "at": datetime.now(UTC).isoformat(timespec="milliseconds")})
        reply["usage"] = recorded | {"steps": steps, "timeline": events}
        async with self.lock:
            # 清理可同时发生。旧请求失效后，不能影响清理后开始的新一轮。
            if self.running.get(trace_id) != key:
                return
            self.running.pop(trace_id)
            self.progress.pop(trace_id, None)
            self.timelines.pop(trace_id, None)
            try:
                await asyncio.to_thread(self.store.finish, trace_id, key, **reply)
            except StoreError:
                if trace_id in self.sessions:
                    row = {"request_id": key, "question": body.question, "quote": body.quote,
                           "answer": "", "status": "pending", "detail": ""}
                    self.unsaved[trace_id] = (key, reply, history + [row])

    async def recover(self, trace_id):
        if trace_id in self.unsaved:
            key, reply, _ = self.unsaved[trace_id]
            saved = await asyncio.to_thread(self.store.finish, trace_id, key, **reply)
            self.unsaved.pop(trace_id)
            if not saved:
                raise HTTPException(409, "原记录已不存在或已处理，无法再次保存。")


@router.get("/{trace_id}")
async def history(trace_id: str, request: Request):
    await read_report(request, trace_id)
    qa = request.app.state.report_qa
    async with qa.lock:
        return await qa.view(trace_id, request)


@router.post("/{trace_id}/ask")
async def ask(trace_id: str, body: Question, request: Request):
    state = request.app.state
    qa = state.report_qa
    qa.require_active(trace_id, request)
    task = await read_report(request, trace_id)
    if body.quote and not contains_quote(task, body.quote):
        raise HTTPException(422, "引用内容与当前报告不符，请重新选择原文。")
    async with state.configuration_lock:
        try:
            await asyncio.to_thread(report_qa.validate_task, task)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from None
        async with qa.lock:
            qa.require_active(trace_id, request)
            key = str(body.request_id)
            rows = await asyncio.to_thread(qa.store.rows, trace_id)
            if any(r["request_id"] == key for r in rows):
                return await qa.view(trace_id, request)
            if trace_id in qa.running or trace_id in qa.unsaved:
                raise HTTPException(409, "请等待本轮回答并保存后再发送。")
            try:
                accepted = await asyncio.to_thread(qa.store.begin, trace_id, key, body.question, body.quote)
            except StoreError:
                raise HTTPException(503, "问答暂时无法保存，问题尚未发送，草稿保留在本页。") from None
            if not accepted:
                raise HTTPException(409, "此问题已清理，请勿重复提交。")
            qa.running[trace_id] = key
            worker = asyncio.create_task(qa.run(task, body, rows))
            state.workers.add(worker)
            worker.add_done_callback(state.workers.discard)
    await asyncio.shield(worker)
    async with qa.lock:
        return await qa.view(trace_id, request)


@router.get("/{trace_id}/progress")
async def progress(trace_id: str, request_id: UUID, request: Request):
    qa = request.app.state.report_qa
    qa.require_active(trace_id, request)
    steps = qa.progress.get(trace_id, []) if qa.running.get(trace_id) == str(request_id) else []
    response = {"steps": public_steps(steps)}
    if steps and trace_id in qa.timelines:
        response["timeline"] = qa_timeline.public_timeline(qa.timelines[trace_id])
    return response


@router.post("/{trace_id}/recover")
async def recover(trace_id: str, request: Request):
    qa = request.app.state.report_qa
    async with qa.lock:
        qa.require_active(trace_id, request)
        await qa.recover(trace_id)
        return await qa.view(trace_id, request)


@router.post("/{trace_id}/clear")
async def clear(trace_id: str, request: Request):
    await read_report(request, trace_id)
    qa = request.app.state.report_qa
    async with qa.lock:
        await asyncio.to_thread(qa.store.clear, trace_id)
        qa.running.pop(trace_id, None)
        qa.progress.pop(trace_id, None)
        qa.timelines.pop(trace_id, None)
        qa.unsaved.pop(trace_id, None)
        return await qa.view(trace_id, request)


@router.post("/{trace_id}/end")
async def end(trace_id: str, request: Request):
    qa = request.app.state.report_qa
    async with qa.lock:
        qa.require_active(trace_id, request)
        qa.sessions.pop(trace_id)
        qa.rules.pop(trace_id, None)
        try:
            # 只尝试写回仍持有的同一份结果。之后彻底释放页面状态。
            await qa.recover(trace_id)
        except (StoreError, HTTPException):
            qa.unsaved.pop(trace_id, None)
    return {"active": False}
