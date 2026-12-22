"""问答 MCP 契约与独立审计。只在 Case 和 Risk 的处理线程中读取归档、加载计算模块。"""
import asyncio
import json
import os
import re
import sqlite3
import time
from contextlib import closing
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from typing import Literal

from mcp import types
from pydantic import BaseModel, ConfigDict, Field, JsonValue, ValidationError

from riskapp.integrations.mcp.types import GatewayError

HISTORY = "case__history_stats"
SCENARIO = "risk__scenario_compare"
QA_TOOL_DETAILS = {HISTORY: "报告问答 · 历史统计", SCENARIO: "报告问答 · 情景试算"}
_IDENTIFIER = r"[A-Za-z0-9_.:-]{1,128}"
_REQUEST_ID = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
_NOTES = {
    "denied": "问答工具未授权，请在 MCP 网关中检查该工具的权限。",
    "unavailable": "问答工具暂不可用，请检查对应服务的连接和工具发现状态。",
    "auth": "问答工具认证未通过，请检查本机网关及服务凭据。",
    "timeout": "问答工具调用超时，本次未取得计算结果。",
    "invalid": "问答工具参数无效或与原报告不匹配。",
    "busy": "该问答工具正在计算，请稍后重试。",
    "failed": "问答工具计算失败，本次未取得可核验的结果。",
    "audit": "问答工具记录暂时无法保存。",
}


class QARequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)
    tool: Literal["case__history_stats", "risk__scenario_compare"]
    trace_id: str = Field(pattern="^" + _IDENTIFIER + "$")
    request_id: str = Field(pattern="^" + _REQUEST_ID + "$")
    data_id: str = Field(pattern="^" + _IDENTIFIER + "$")
    params: dict[str, JsonValue] = Field(max_length=8)


class QAArguments(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)
    qa: QARequest


class QAError(GatewayError):
    """仅在接收到内置工具明确返回的业务限制时使用其脱敏说明。"""

    def __init__(self, status, detail=None):
        self.status = status if isinstance(status, str) and status in _NOTES else "failed"
        super().__init__(detail if self.status == "invalid" and isinstance(detail, str) and 0 < len(detail) <= 300
                         else _NOTES[self.status])

    def response(self):
        return types.CallToolResult(
            isError=True, content=[types.TextContent(type="text", text=str(self))],
            structuredContent={"status": self.status, "detail": str(self)},
        )


def check_request(alias, arguments):
    try:
        request = QAArguments.model_validate(arguments).qa
        if request.tool != alias or len(json.dumps(request.params, allow_nan=False)) > 4096:
            raise ValueError
    except (ValueError, TypeError, RecursionError):
        raise QAError("invalid") from None
    # 只按白名单选择校验函数。网关和子服务分别执行，算法故障不影响网关启动。
    if alias == HISTORY:
        from riskapp.qa.calculations.history import validate_history_params as validate
    else:
        from riskapp.qa.calculations.scenario import validate_scenario_params as validate
    try:
        request.params = validate(request.params)
        return request
    except ValueError:
        raise QAError("invalid") from None


def _context(request):
    return {k: request[k] for k in ("trace_id", "request_id", "tool", "data_id")}


def qa_success(request, payload):
    # 大表仅随结构化响应传送一次，避免 SDK 再生成一份完整的缩进文本。
    if not isinstance(payload, dict) or not payload or len(json.dumps(
            payload, allow_nan=False, ensure_ascii=False).encode("utf8")) > 2_000_000:
        raise QAError("failed")
    return types.CallToolResult(
        content=[types.TextContent(type="text", text="问答计算完成")],
        structuredContent={**_context(request), "payload": payload},
    )


async def invoke_qa(url, name, request, *, headers, timeout, ticket=None):
    from riskapp.integrations.mcp.client import session, transport_error

    try:
        async with session(url, headers=headers, timeout=timeout) as client:
            meta = {"qa_ticket": ticket} if ticket else None
            reply = await client.call_tool(name, {"qa": request}, meta=meta)
    except Exception as exc:  # noqa: BLE001 只返回分类后的本地提示，避免透出传输明文
        reason = transport_error(exc)
        if reason in {"HTTP 401", "HTTP 403"}:
            raise QAError("auth") from None
        if reason == "连接超时":
            raise QAError("timeout") from None
        raise QAError("unavailable") from None
    data = reply.structuredContent or {}
    if reply.isError:
        raise QAError(data.get("status"), data.get("detail"))
    if (not isinstance(data.get("payload"), dict) or not data["payload"]
            or any(data.get(k) != value for k, value in _context(request).items())):
        raise QAError("failed")
    return data["payload"]


def _digest(ticket, request):
    return sha256(json.dumps([ticket, request], sort_keys=True, allow_nan=False).encode()).digest()


def _verify_ticket(ticket, request):
    """内层服务凭据本身不授予问答权限。仅受理网关当前转发的这一组参数。"""
    if not isinstance(ticket, str) or not re.fullmatch(r"[0-9a-f]{64}", ticket):
        raise QAError("denied")
    path = Path(os.getenv("RISK_DB_PATH", "var/tasks.sqlite3")).resolve().with_name("qa_audit.sqlite3")
    try:
        cutoff = (datetime.now(UTC) - timedelta(seconds=125)).isoformat(timespec="milliseconds")
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=.5)) as db:
            if not db.execute("""SELECT 1 FROM qa_tool_events WHERE status='running'
                                AND ticket_digest=? AND created_at>=?""", (_digest(ticket, request), cutoff)).fetchone():
                raise QAError("denied")
    except (OSError, sqlite3.Error):
        raise QAError("audit") from None


def run_qa_service(alias, arguments, ticket):
    """无调用者传入的报告、路径或可执行内容。先核对当前轮次，再按固定工具入口计算。"""
    from riskapp.qa.evidence.cards import load_qa_report

    request = check_request(alias, arguments)
    _verify_ticket(ticket, request.model_dump())
    if alias == HISTORY:
        from riskapp.qa.calculations.history import history_stats as calculate
    else:
        from riskapp.qa.calculations.scenario import scenario_compare as calculate
    try:
        report = load_qa_report(request.trace_id, request.request_id, request.data_id)
        payload = calculate(report, request.params)
    except ValidationError:
        raise QAError("invalid") from None
    except ValueError as exc:
        raise QAError("invalid", str(exc)) from None
    return qa_success(request.model_dump(), payload)


class QAAudit:
    """单独存放最少的标识和状态。写入前不建立数据库，不调用正式任务的任何写接口。"""

    def __init__(self, task_path):
        self.task_path = Path(task_path).resolve()
        self.path = self.task_path.with_name("qa_audit.sqlite3")

    def _write(self, status, tool, raw, event_id, elapsed_ms, ticket):
        try:
            if self.path.exists() and self.path.samefile(self.task_path):
                raise OSError
            with closing(sqlite3.connect(self.path, timeout=.5)) as db, db:
                if event_id is not None:
                    row = db.execute("""UPDATE qa_tool_events SET status=?, elapsed_ms=?, ticket_digest=NULL
                                        WHERE event_id=? AND status='running'""", (status, elapsed_ms, event_id))
                    if not row.rowcount:
                        raise sqlite3.Error
                    return event_id
                db.execute("""CREATE TABLE IF NOT EXISTS qa_tool_events(
                    event_id INTEGER PRIMARY KEY, created_at TEXT NOT NULL, trace_id TEXT,
                    request_id TEXT, data_id TEXT, tool TEXT, status TEXT NOT NULL, elapsed_ms INTEGER,
                    ticket_digest BLOB)""")

                def identifier(key, pattern=_IDENTIFIER):
                    value = raw.get(key) if isinstance(raw, dict) else None
                    return value if isinstance(value, str) and re.fullmatch(pattern, value) else None

                row = db.execute("INSERT INTO qa_tool_events VALUES(NULL,?,?,?,?,?,?,?,?)", (
                    datetime.now(UTC).isoformat(timespec="milliseconds"), identifier("trace_id"),
                    identifier("request_id", _REQUEST_ID), identifier("data_id"),
                    tool if tool in QA_TOOL_DETAILS else None, status, elapsed_ms,
                    _digest(ticket, raw) if ticket else None,
                ))
                return row.lastrowid
        except (OSError, sqlite3.Error):
            raise QAError("audit") from None

    async def event(self, status, tool=None, raw=None, *, event_id=None, started=None, ticket=None):
        elapsed = round(1000 * (time.monotonic() - started)) if started is not None else 0
        return await asyncio.to_thread(self._write, status, tool, raw, event_id, elapsed, ticket)

    async def auth_denied(self, headers):
        # 认证前不相信原任务编号。只关联标准轮次 UUID 和已知工具名。
        try:
            await self.event("auth", headers.get("X-QA-Tool"), {"request_id": headers.get("X-QA-Request-ID")})
        except QAError:
            # 审计盘故障不能导致恢复调用或退回正式审计。仍然返回 401。
            pass
