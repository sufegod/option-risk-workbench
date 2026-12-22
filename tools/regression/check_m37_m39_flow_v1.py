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
from riskapp.integrations.mcp.qa_tools import QA_TOOL_DETAILS
from riskapp.integrations.mcp.services import build_service
from riskapp.agent.skill_loader import TOOL_DETAILS
from riskapp.runtime.records.tracing import TraceStore, encode
from tools.support.mcp_server import serve
from tools.regression.check_m37_gateway import prepare, snapshot, VAR
from tools.support.qa_samples import archived, QUESTIONS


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
    questions = [*QUESTIONS, "最近三个交易日RR25为什么缺失？"]
    base = VAR / "checks"
    for idx in sample_ids:
        qa.store.clear(trace)
        req = str(uuid4())
        question = questions[idx-1]
        body = dict(request_id=req, question=question)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url="http://127.0.0.1",headers=headers) as http:
            data = (await http.post(url + "/ask",json=body)).raise_for_status().json()
            row = data["rows"][-1]
            assert len(data["rows"])==1 and before==snapshot(store)
            assert (await http.get(url)).json()["rows"]==[row]
            assert (await http.post("/api/records/search", json={"kind":"qa"})).json()["total"]==1
            out={k:row[k] for k in ("question","answer","execution","timeline","status","detail","display") if k in row}
            assert not any(k in json.dumps(out,ensure_ascii=False) for k in (key,inner,headers["X-QA-Session"]))
            e=out["execution"]
            out["复验"]={"分析未改写":True,"问答重读完整一致":True,"同一报告":True,"原档位":task["inputs"]["reasoning_effort"],
                         "状态":e["outcome"],"工具":[t["operation"] for t in e["events"] or []]}
            for v in count(1):
                dest=base/f"M37_闭环{idx}_v{v}.json"
                if not dest.exists():
                    with dest.open("x",encoding="utf8") as f:
                        json.dump(out, f, ensure_ascii=False,indent=2)
                    break
            print(dest.name, out["复验"], len(e["calls"] or []),out["answer"][:80],flush=True)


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
    parser.add_argument("--samples",nargs="+", type=int, choices=range(1,8),default=[2,3,4,5,6,7])
    sample_ids=parser.parse_args().samples
    if not __debug__:
        raise RuntimeError("本项核查须开启断言。")
    asyncio.run(main())
