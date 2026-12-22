"""任务记录只读索引。两库按发起时间合并摘要，翻页不复制问答或重新建立会话。"""
import asyncio
import json
import sqlite3
from collections import Counter
from contextlib import closing
from datetime import date
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator

from riskapp.qa.api import local_page
from riskapp.qa.records.execution import _model, execution
from riskapp.qa.records.storage import StoreError

router = APIRouter(prefix="/api/records", dependencies=[Depends(local_page)])
PAGE_SIZE = 20


class Search(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    kind: Literal["all", "analysis", "qa"] = "all"
    q: str = Field(default="", max_length=2000)
    day: str = Field(default="", pattern=r"^(?:\d{4}-\d\d-\d\d)?$")
    source: Literal["all", "real", "simulated"] = "all"
    status: Literal["all", "running", "completed", "partial", "failed", "fallback",
                    "clarification", "rule"] = "all"
    trace_id: str = Field(default="", max_length=200)
    page: int = Field(default=1, ge=1)
    anchor: str = Field(default="", pattern=r"^(?:[0-9]{1,19}:[0-9]{1,19})?$")

    @field_validator("day")
    @classmethod
    def check_day(cls, day):
        return date.fromisoformat(day).isoformat() if day else ""

    @field_validator("anchor")
    @classmethod
    def check_anchor(cls, value):
        if value and max(map(int, value.split(":"))) > 2**63 - 1:
            raise ValueError("翻页范围无效。")
        return value


def _scope(db, search, anchor):
    # 先确定符合行情条件的父任务。不能先截断最近 N 次分析再找问答。
    return db.execute("""
        SELECT trace_id, status, created_at, elapsed_ms,
               (status IN ('completed','partial') AND coalesce(report_path,'')!=''
                AND json_valid(result) AND result NOT IN ('null', '{}')) AS has_report,
               CASE WHEN json_valid(result)
                    THEN json_extract(result, '$.report.reading.generation') END AS generation,
               (instr(lower(trace_id), lower(:q)) OR
                instr(lower(json_extract(inputs,'$.goal')), lower(:q))) AS matches
          FROM tasks
         WHERE inputs!='{}' AND json_valid(inputs) AND json_type(inputs)='object' AND rowid<=:anchor
           AND (:trace_id='' OR trace_id=:trace_id)
           AND (:source='all' OR json_extract(inputs,'$.source')=:source)
           AND (:day='' OR (json_extract(inputs,'$.source')='real' AND json_extract(inputs,'$.as_of')=:day))
        """, search.model_dump() | {"anchor": anchor}).fetchall()


def _item_state(item):
    if item["status"] in ("pending", "running", "queued"):
        return "running"
    if item["kind"] == "analysis":
        return item["status"]
    value = item["outcome"]
    if value in ("clarification", "rule", "fallback", "mixed", "partial"):
        return value
    if item["status"] == "unsaved":
        return "partial"
    return "failed" if item["status"] == "failed" or value in ("failed", "interrupted") else "completed"


def _matches_status(item, status):
    actual = _item_state(item)
    if status in ("partial", "fallback"):
        # 正式分析完成与采用本地解读可以同时成立。数据缺项不等同于降级。
        if actual in ("fallback", "mixed") or item.get("generation") in ("local", "mixed"):
            return True
    return status in ("all", actual)


def _turn(raw, running, unsaved):
    """与 QARuntime.view 一致。未落盘的回复只向发起页提供状态，正文仍由问答接口管理。"""
    trace, key = raw["trace_id"], raw["request_id"]
    status, elapsed = raw["status"], raw["elapsed_ms"]
    if status == "pending":
        if (trace, key) in unsaved:
            status = "unsaved"
            usage, elapsed = unsaved[trace, key]
        elif running.get(trace) == key:
            usage = {}
        else:
            status, usage = "failed", {"outcome": "interrupted"}
    else:
        usage = dict(zip(("kind", "outcome", "events", "qa"), json.loads(raw["facts"]))) if raw["facts"] else {}
    info = execution({"status": status, "answer": raw["has_answer"], "elapsed_ms": elapsed,
                      "created_at": raw["created_at"]}, usage)
    events = info["events"] or []
    return {"kind": "qa", "trace_id": trace, "request_id": key, "round": raw["ordinal"],
            "created_at": raw["created_at"], "elapsed_ms": info["elapsed_ms"], "status": status,
            "qa_kind": info["kind"], "outcome": info["outcome"],
            "operation": events[0]["operation"] if len(events) == 1 else None}


def _rounds(db, reports, search, anchor, running, unsaved):
    # 轮次与关联计数按报告内原有顺序计算，筛选问题后也不重新编号。
    counts, rows = Counter(), []
    if db is None or not reports:
        return counts, rows
    for raw in db.execute("""
        SELECT trace_id, request_id, created_at, status, elapsed_ms,
               row_number() OVER (PARTITION BY trace_id ORDER BY sequence) AS ordinal,
               (instr(lower(question), lower(:q)) OR instr(lower(trace_id), lower(:q))
                OR instr(lower(request_id), lower(:q))) AS matches,
               length(answer)>0 AS has_answer,
               CASE WHEN json_valid(usage)
                    THEN json_extract(usage, '$.kind', '$.outcome', '$.events', '$.qa') END AS facts
          FROM qa_messages WHERE trace_id IN (SELECT value FROM json_each(:reports))
           AND sequence<=:anchor
        """, {"reports": json.dumps(reports), "q": search.q, "anchor": anchor}):
        counts[raw["trace_id"]] += 1
        if raw["matches"]:
            turn = _turn(raw, running, unsaved)
            if _matches_status(turn, search.status):
                rows.append(turn)
    return counts, rows


def _inputs(raw):
    # 只投影记录标题所需的公开字段，略去原快照引用、逐笔张数等明细。
    obj = json.loads(raw)
    out = {k: obj[k] for k in ("source", "as_of", "mode", "goal", "provider", "provider_name",
                               "model", "model_name", "reasoning_effort") if isinstance(obj.get(k), str)}
    if "model" in out:
        out["model"] = _model(out["model"])
    for key in ("workbench", "simulation"):
        book = obj.get(key)
        if not isinstance(book, dict):
            continue
        selected = {k: book[k] for k in ("version", "scenario", "scenario_name", "strength",
                                         "portfolio", "portfolio_name") if isinstance(book.get(k), str)}
        selected["custom" if key == "simulation" else "quantities"] = bool(book.get("custom") or book.get("quantities"))
        out[key] = selected
    return out


def _summaries(db, rows):
    ids = {r["trace_id"] for r in rows}
    if not ids:
        return {}
    # 只有入页的分析需要解析分级数据。即使一份报告命中多轮也只读一次。
    tasks = {}
    for raw in db.execute("""
        SELECT trace_id, status, created_at, elapsed_ms, model, inputs, report_path,
               CASE WHEN json_valid(result) THEN json_extract(result, '$.model',
                    '$.risk.alert_level', '$.report.alert_level',
                    '$.risk.valid_indicator_count', '$.report.valid_indicator_count',
                    '$.risk.portfolio.degraded', '$.risk.simulation.degraded',
                    '$.risk.scenario.degraded', '$.risk.quality_flags') END AS brief
          FROM tasks WHERE trace_id IN (SELECT value FROM json_each(?))
        """, (json.dumps(list(ids)),)):
        model, risk, report, valid, covered, *limitations = json.loads(raw["brief"]) if raw["brief"] else [None] * 5
        task = {k: raw[k] for k in ("trace_id", "status", "created_at", "elapsed_ms")}
        task.update(inputs=_inputs(raw["inputs"]), report_path=bool(raw["report_path"] and raw["brief"]),
                    model=_model(raw["model"]), result_model=_model(model), degraded=any(limitations))
        level = risk if risk is not None else report
        count = valid if valid is not None else covered
        tasks[raw["trace_id"]] = {
            "task": task, "alert_level": level if type(level) is int and 0 <= level <= 3 else None,
            "valid_indicator_count": count if type(count) is int and 0 <= count <= 5 else None,
        }
    return tasks


def _page(analyses, turns, counts, search, anchor, qa_db=None):
    combined = analyses + turns
    sizes = {"all": len(combined) if counts is not None else None, "analysis": len(analyses),
             "qa": len(turns) if counts is not None else None}
    selected = {"all": combined, "qa": turns, "analysis": analyses}[search.kind]
    selected.sort(key=lambda r: (r["created_at"], r["kind"], r["trace_id"], r.get("round", 0)), reverse=True)
    pages = max(1, (len(selected) + PAGE_SIZE - 1) // PAGE_SIZE)
    page = min(search.page, pages)
    rows = selected[(page - 1) * PAGE_SIZE:page * PAGE_SIZE]
    # 同一请求 ID 可能被不同报告使用，取预览也按复合键对应。
    ids = [(r["trace_id"], r["request_id"]) for r in rows if r["kind"] == "qa"]
    if ids:
        questions = {(trace, key): question for trace, key, question in qa_db.execute("""
            SELECT trace_id, request_id, substr(question, 1, 200) FROM qa_messages
             WHERE (trace_id, request_id) IN
                   (SELECT json_extract(value, '$[0]'), json_extract(value, '$[1]') FROM json_each(?))
        """, (json.dumps(ids),))}
    for row in rows:
        trace = row["trace_id"]
        row["qa_count"] = counts[trace] if counts is not None else None
        if row["kind"] == "qa":
            row["question"] = questions[trace, row["request_id"]]
    return {"anchor": anchor, "counts": sizes, "page": page, "pages": pages, "page_size": PAGE_SIZE,
            "total": len(selected), "rows": rows, "notice": "" if counts is not None else "问答记录暂时无法读取。"}


def _search(path, store, search, running, unsaved):
    # 首次打开时分别冻结两库的插入上界。同毫秒提交、补录旧日期都不会挤占下一页。
    # 该锚点只限新插入，清理问答与运行状态变化仍以每次查询时的实际记录为准。
    task_end, qa_end = map(int, search.anchor.split(":")) if search.anchor else (None, None)
    with closing(sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True, timeout=0.5)) as tasks:
        tasks.row_factory = sqlite3.Row
        tasks.execute("BEGIN")
        if task_end is None:
            task_end = tasks.execute("SELECT coalesce(max(rowid), 0) FROM tasks").fetchone()[0]
        scope = _scope(tasks, search, task_end)
        reports = [r["trace_id"] for r in scope if r["has_report"]]
        analyses = []
        for raw in scope:
            if raw["matches"]:
                row = {k: raw[k] for k in ("trace_id", "status", "created_at", "elapsed_ms")}
                row["kind"] = "analysis"
                row["generation"] = raw["generation"] if raw["generation"] in ("local", "model", "mixed") else None
                if _matches_status(row, search.status):
                    analyses.append(row)
        try:
            with store._connect("ro") as qa_db:
                if qa_db is not None:
                    qa_db.execute("BEGIN")
                    if qa_end is None:
                        qa_end = qa_db.execute("SELECT coalesce(max(sequence), 0) FROM qa_messages").fetchone()[0]
                counts, turns = _rounds(qa_db, reports, search, qa_end, running, unsaved)
                page = _page(analyses, turns, counts, search, f"{task_end}:{qa_end or 0}", qa_db)
        except StoreError:
            page = _page(analyses, [], None, search, f"{task_end}:{qa_end or 0}")
        summaries = _summaries(tasks, page["rows"])
        for row in page["rows"]:
            row.update(summaries[row["trace_id"]])
        return page


@router.post("/search")
async def records(body: Search, request: Request):
    # 关键词仅走请求体，不在浏览器历史或访问日志的 URL 中记录提问。
    state = request.app.state
    qa = state.report_qa
    async with qa.lock:
        unsaved = {(trace, key): (reply.get("usage") or {}, reply.get("elapsed_ms"))
                   for trace, (key, reply, _) in qa.unsaved.items() if qa.active(trace, request)}
        try:
            return await asyncio.to_thread(_search, state.traces.path, qa.store, body, qa.running.copy(), unsaved)
        except (sqlite3.Error, OSError, ValueError, TypeError):
            raise HTTPException(503, "任务记录暂时无法读取，请稍后重试。") from None
