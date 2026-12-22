"""M37 实际 MCP 诊断复演。只读指定归档，其余文件、服务、密钥和数据库均在本次测试内隔离。"""
import asyncio
import json
import os
import re
import secrets
import shutil
import sqlite3
import tomllib
from contextlib import AsyncExitStack, closing
from datetime import datetime
from itertools import count
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import urlsplit
from uuid import uuid4

import yaml

from riskapp.integrations.mcp.gateway import build_gateway
from riskapp.integrations.mcp.client import DirectoryUpdate, GatewayClient, discover
from riskapp.integrations.mcp.qa_tools import HISTORY, QA_TOOL_DETAILS, QAError
from riskapp.market.snapshots import REF
from riskapp.qa.calculations.history import history_plan, validate_history_result
from riskapp.qa.records.storage import QAStore
from riskapp.integrations.mcp.services import build_service
from riskapp.agent.skill_loader import TOOL_DETAILS
from riskapp.runtime.records.tracing import TraceStore
from tools.support.mcp_server import serve

VAR = Path(__file__).resolve().parents[2] / "var"
ARCHIVE = "05042739b87d2e992ece73d8b3dc2551b6e09203931196b0ddc8af3d3307fd51"
QUESTION = "我发现12月18日前后几天都没能计算出RR25 偏斜变化这个指标，这是为什么"


def prepare(root, store):
    def copy(name):
        destination = root / name
        destination.parent.mkdir(exist_ok=True, parents=True)
        shutil.copyfile(VAR / name, destination)
        return destination

    path = f"reports/{ARCHIVE}/report.json"
    report = json.loads(copy(path).read_bytes())
    assert report["as_of"] == "2026-12-18" and re.fullmatch("[a-f0-9]{64}", report["evidence_ref"])
    record = json.loads(copy("assessments/" + report["evidence_ref"] + ".json").read_bytes())
    risk = {k: v for k, v in record.items() if k not in {"history_days", "history_events", "history_ids"}}
    risk["evidence_ref"] = report["evidence_ref"]
    copy("study_v5/calendar.json")
    copy("study_v5/history_calendar.json")
    live = json.loads(copy("market/live_dates.json").read_bytes())
    refs = {report["data_id"], *record["history_ids"], *(item["data_id"] for item in live["items"])}
    for ref in refs - {None}:
        if not REF.fullmatch(ref):
            raise ValueError("归档中的快照引用无效。")
        copy(f"market/{ref}.json")
    inputs = {k: report[k] for k in ("data_id", "as_of", "source", "workbench")}
    result = dict(report=report, risk=risk, data_id=report["data_id"], case=report["case"])
    store.start_task(report["trace_id"], inputs)
    store.finish_task(report["trace_id"], "completed", report_path=path, result=result)
    return report


def snapshot(store):
    with store.connect() as db:
        return [list(map(tuple, db.execute(f"SELECT * FROM {name}"))) for name in ("tasks", "trace_events")]


async def exercise(root, stack, store, inner):
    report = prepare(root, store)
    before = snapshot(store)
    qa = QAStore(root / "report_qa.sqlite3")
    params = history_plan(QUESTION, "", [], report)
    assert params == dict(period="sessions", count=5, anchor=report["as_of"], window="around",
                          operation="diagnose", metrics=["rr25_change"])
    urls = {n: await stack.enter_async_context(serve(build_service(n))) for n in ("market", "risk", "case", "report")}
    key = secrets.token_hex(24)
    tools = [*TOOL_DETAILS, *QA_TOOL_DETAILS]
    config = root / "gateway.yaml"
    config.write_text(yaml.safe_dump({"services": {n: {"url": url, "timeout": 20} for n, url in urls.items()},
                                       "allowlist": tools}), encoding="utf8")
    url = await stack.enter_async_context(serve(build_gateway(config, key, store, inner)))
    ports = {n: urlsplit(u).port for n, u in {**urls, "gateway": url}.items()}
    assert not set(ports.values()).intersection(range(8765, 8776))
    client = GatewayClient(url, key)
    qa_url = url.removesuffix("/mcp") + "/qa/mcp"
    trace = report["trace_id"]
    calls, successes = [], []
    for stage, enabled in (("初始授权", True), ("撤权", False), ("重新授权", True)):
        if calls:
            state = await client.status()
            services = {
                n: dict(enabled=True, timeout=20, allowed=[t for t in tools if t.startswith(n + "__")
                                                          and (enabled or t != HISTORY)]) for n in urls
            }
            await client.configure(DirectoryUpdate(revision=state["revision"], services=services))
        listed = HISTORY in {t.name for t in await discover(qa_url, headers=client.headers())}
        assert listed == enabled
        request = str(uuid4())
        registered = qa.begin(trace, request, QUESTION)
        assert registered
        try:
            result = await client.call_qa(HISTORY, trace_id=trace, request_id=request,
                                          data_id=report["data_id"], params=params)
        except QAError as exc:
            assert not enabled and exc.status == "denied"
            status = exc.status
            qa.finish(trace, request, detail=str(exc))
        else:
            assert enabled and validate_history_result(report, params, result)
            assert [row[0] for row in result["daily"]] == [
                "2026-12-11", "2026-12-14", "2026-12-15", "2026-12-16", "2026-12-17", "2026-12-18"]
            assert result["facts"]["缺失日期"] == "2026-12-17、2026-12-18"
            assert all(result["summary"].count(s) == 1 for s in ("0.366", "0.477"))
            status = "ok"
            successes.append(result)
            qa.finish(trace, request, answer=result["summary"])
        calls.append(dict(操作=stage, 目录可见=listed, 请求=status))
    assert len(successes) == 2 and successes[0] == successes[1] and before == snapshot(store)
    with closing(sqlite3.connect((root / "qa_audit.sqlite3").as_uri() + "?mode=ro", uri=True)) as db:
        rows = db.execute("SELECT status,elapsed_ms,ticket_digest IS NULL FROM qa_tool_events ORDER BY event_id").fetchall()
    assert [r[0] for r in rows] == ["ok", "denied", "ok"] and all(r[2] for r in rows)
    for call, row in zip(calls, rows, strict=True):
        call.update(审计=row[0], 耗时毫秒=row[1])
    manifest = json.loads((root / "market/live_dates.json").read_bytes())
    return dict(版本=tomllib.loads((VAR.parent / "pyproject.toml").read_text(encoding="utf8"))["project"]["version"],
                核查时间=datetime.now().astimezone().isoformat(timespec="seconds"),
                范围="归档副本 → 本机临时 MCP 网关 → Case 服务 → 真实历史复算及结果校验。未经过网页和大模型。",
                本地清单末日=manifest["items"][-1]["as_of"], 返回日序列=[r[0] for r in successes[0]["daily"]],
                隔离端口=ports, 提问=QUESTION, 工具=HISTORY, 参数=params, 请求记录=calls, 授权恢复后结果一致=True,
                正式任务和事件未改写=True, **{k: successes[0][k] for k in ("facts", "summary", "limitations")})


async def main():
    if not __debug__:
        raise RuntimeError("请开启断言后再执行本检查。")
    with TemporaryDirectory(prefix="m37-") as temp:
        root = Path(temp)
        inner = secrets.token_hex(24)
        with patch.dict(os.environ, RISKAPP_DATA_DIR=temp, RISK_DB_PATH=str(root / "tasks.sqlite3"),
                        RISK_SERVICE_KEY=inner):
            async with AsyncExitStack() as stack:
                result = await exercise(root, stack, TraceStore(root / "tasks.sqlite3"), inner)
    assert not root.exists()
    result["临时目录已清理"] = True
    destination = VAR / "checks"
    destination.mkdir(exist_ok=True)
    for version in count(1):
        path = destination / f"M37_历史取证联调_v{version}.json"
        try:
            with path.open("x", encoding="utf8") as out:
                json.dump(result, out, ensure_ascii=False, indent=2)
                out.write("\n")
        except FileExistsError:
            continue
        print(path.name, result["请求记录"], result["summary"])
        return


if __name__ == "__main__":
    asyncio.run(main())
