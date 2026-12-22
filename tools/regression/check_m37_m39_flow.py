"""显式选择 --live 时，在临时任务库复演原模型、隔离网关和任务索引的完整问答过程。"""
import argparse
import asyncio
import json
import os
import secrets
from contextlib import AsyncExitStack
from itertools import count
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

import httpx
import yaml
from fastapi import FastAPI

from riskapp.qa import api as qa_api
from riskapp.runtime.records import search as task_records
from riskapp.qa import orchestrator as report_qa
from riskapp.integrations.models import storage as model_store
from riskapp.integrations.models import client as models
from riskapp.integrations.mcp.gateway import build_gateway
from riskapp.integrations.mcp.qa_tools import QA_TOOL_DETAILS, HISTORY
from riskapp.integrations.mcp.services import build_service
from riskapp.agent.skill_loader import TOOL_DETAILS
from riskapp.runtime.records.tracing import TraceStore, encode
from tools.support.mcp_server import serve
from tools.regression.check_m37_gateway import prepare, snapshot, VAR, QUESTION
from tools.support.qa_samples import archived


async def request(root, stack, task, inner):
    store = TraceStore(root / "tasks.sqlite3")
    report = prepare(root, store)
    trace = report["trace_id"]
    assert report == task["result"]["report"]
    with store.connect() as db:
        db.execute("UPDATE tasks SET inputs=?, model=?, result=? WHERE trace_id=?",
                   (encode(task["inputs"]), task["model"], encode(task["result"]), trace))
    report_qa.validate_task(store.get_task(trace))
    before = snapshot(store)
    urls = {n: await stack.enter_async_context(serve(build_service(n))) for n in ("market","risk","case","report")}
    config = root / "gateway.yaml"
    config.write_text(yaml.safe_dump({"services": {n: {"url": u, "timeout": 60} for n,u in urls.items()},
                                       "allowlist": [*TOOL_DETAILS, *QA_TOOL_DETAILS]}), encoding="utf8")
    key = secrets.token_hex(24)
    address = await stack.enter_async_context(serve(build_gateway(config, key, store, inner)))
    os.environ.update(GATEWAY_URL=address, GATEWAY_API_KEY=key)
    app = FastAPI()
    app.include_router(qa_api.router)
    app.include_router(task_records.router)
    state = app.state
    state.traces, state.workers, state.configuration_lock = store, set(), asyncio.Lock()
    qa = state.report_qa = qa_api.QARuntime(root / "report_qa.sqlite3")
    url = "/api/report-qa/" + trace
    headers = {"X-Report-QA":"local", "X-QA-Session":qa.open(trace)}
    req = str(uuid4())
    body = dict(request_id=req, question=QUESTION)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1",
                                 headers=headers) as http:
        worker = asyncio.create_task(http.post(url + "/ask", json=body))
        live, pending = [], False
        while not worker.done():
            await asyncio.wait([worker], timeout=.5)
            if worker.done():
                break
            data = (await http.get(url + "/progress", params={"request_id": req})).raise_for_status().json()
            if len(data.get("timeline", [])) > len(live):
                live = data["timeline"]
            if not pending:
                rows = (await http.post("/api/records/search",json={"status":"running","kind":"qa"})).json()
                pending = rows["total"] == 1 and rows["rows"][0]["request_id"] == req
        response = (await worker).raise_for_status().json()["rows"][0]
        info, path = response["execution"], response["timeline"]
        combined = (await http.post("/api/records/search",json={})).raise_for_status().json()
        filtered = (await http.post("/api/records/search",json={"kind":"qa","day":report["as_of"],"q":"RR25"})).json()
        replay = (await http.post(url + "/ask", json=body)).raise_for_status().json()["rows"]
        assert replay == [response] and before == snapshot(store)
        assert combined["counts"] == {"all":2,"analysis":1,"qa":1} and filtered["total"] == 1
        assert filtered["rows"][0]["request_id"] == req and qa.active(trace, httpx.Request("GET","http://127.0.0.1",headers=headers))
        assert pending and live and path[:len(live)] == live
        assert not any(k in json.dumps(path, ensure_ascii=False) for k in (key,inner,headers["X-QA-Session"]))
        check = {"复演范围":"ASGI 问答、进度、任务列表接口 / 真实原模型 / 临时 HTTP MCP 网关与业务服务 / 原报告只读副本",
                 "进行中可检索":pending,"实时事件为最终记录前缀":len(live),"完成后查询计数":combined["counts"],
                 "按日期和问题找到原轮次":True,"重复提交读取同一结果":True,"正式分析及事件未改写":True,
                 "status":response["status"],"answer":response["answer"],"execution":info,"timeline":path}
        for version in count(1):
            dest = VAR / "checks" / f"M37_M39_链路_v{version}.json"
            if not dest.exists():
                with dest.open("x",encoding="utf8") as out:
                    json.dump(check, out, ensure_ascii=False, indent=2)
                break
        print(dest.name, info["outcome"], len(info["calls"]), len(info["events"]), len(path), len(live))
        assert info["outcome"] == "answered" and len(info["calls"]) == 2
        assert [e["operation"] for e in info["events"]] == [HISTORY]
        assert all(s in response["answer"] for s in ("0.366","0.477","4 天有值","2 天缺失"))


async def main():
    task = archived()
    inner = secrets.token_hex(24)
    with TemporaryDirectory() as folder, patch.dict(os.environ, RISKAPP_DATA_DIR=folder,
            RISK_DB_PATH=str(Path(folder)/"tasks.sqlite3"), RISK_SERVICE_KEY=inner), \
            patch.object(model_store, "reject_key"), patch.object(models, "_invalidate_model"):
        async with AsyncExitStack() as stack:
            await request(Path(folder), stack, task, inner)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", required=True, action="store_true")
    parser.parse_args()
    if not __debug__:
        raise RuntimeError("本项核查须开启断言。")
    asyncio.run(main())
