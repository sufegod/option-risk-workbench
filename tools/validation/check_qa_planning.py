"""M43 隔离网关、临时问答库和只读归档复演。--live 使用各报告绑定的原模型。"""
import argparse
import asyncio
import json
import os
import secrets
import shutil
import sqlite3
from contextlib import AsyncExitStack, closing
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from riskapp.integrations.models import storage as model_store
from riskapp.integrations.models import client as models
from riskapp.qa import api as qa_api
from riskapp.qa import orchestrator as report_qa
from riskapp.integrations.mcp.client import GatewayClient
from riskapp.integrations.mcp.qa_tools import QAError
from riskapp.qa.planning.dependencies import prioritize_scenario
from riskapp.qa.calculations.history import history_stats
from riskapp.runtime.records.tracing import TraceStore
from tools.regression.check_m37_gateway import VAR, prepare, snapshot
from tools.support.qa_samples import archived
from tools.regression.check_m40_flow import start
from tools.regression.check_m41_boundaries import audit
from tools.validation.check_portfolio_interpretation import save, digest
from tools.support.qa_plans import HIST, QUESTIONS, RANK


def second_sample():
    path = "reports/24404906429b3556a926f7ffa7487e3adb2a36891d5c5a82d85e24758a6db274/report.json"
    with closing(sqlite3.connect((VAR/"tasks.sqlite3").as_uri()+"?mode=ro",uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        row = dict(conn.execute("SELECT * FROM tasks WHERE trace_id=?",
                                (json.loads((VAR/path).read_bytes())["trace_id"],)).fetchone())
    for k in ("inputs","plan","result"):
        if row.get(k):
            row[k] = json.loads(row[k])
    report_qa.validate_task(row)
    return row


def copy_second(root, store, row):
    doc = row["result"]["report"]
    assert doc["workbench"]["portfolio"] == "P01"
    for name in (row["report_path"], f"assessments/{doc['evidence_ref']}.json", f"market/{doc['data_id']}.json",
                 f"market/{doc['workbench']['base_data_id']}.json"):
        (root/name).parent.mkdir(exist_ok=True, parents=True)
        shutil.copyfile(VAR/name, root/name)
    store.start_task(row["trace_id"], row["inputs"])
    store.finish_task(row["trace_id"], "completed", report_path=row["report_path"], result=row["result"])


async def run(root, store, task, sample, live):
    stamp = digest([f.as_posix() for f in sorted(Path("riskapp").rglob("*.py"))]
                   + ["skills/qa/report_qa/SKILL.md"])
    if sample == "partial" and live:
        raise ValueError("仅在受控模式模拟一次工具拒绝。")
    trace = task["trace_id"]
    doc = task["result"]["report"]
    qa = qa_api.QARuntime(root/"report_qa.sqlite3")
    before = snapshot(store)
    path = root/task["report_path"]
    frozen = path.read_bytes()
    calls, requests = [], []
    local = models._complete
    transport = GatewayClient.call_qa

    async def monitor(client, tool, **kwargs):
        assert kwargs["data_id"] == doc["data_id"] and kwargs["trace_id"] == trace
        requests.append(dict(工具=tool, 参数=kwargs["params"]))
        if sample == "partial":
            requests[-1]["受控失败"] = "客户端模拟拒绝，未转发"
            raise QAError("denied")
        out = await transport(client, tool, **kwargs)
        if sample in ("rank","whole"):
            # 记录工具表格中的两项原始值，独立于模型最终答案。
            table = next(t for t in out["tables"] if "持仓" in t["columns"] or "假设" in t["columns"])
            index = next(i for i,c in enumerate(table["columns"]) if c.split("（")[0] == "净 Gamma")
            values = [r[index] for r in table["rows"]]
            assert values == ([-27884000,-16523500] if sample=="rank" else [-140600,-92000])
            requests[-1]["原表全仓净Gamma"] = values
            requests[-1]["按问题展示"] = prioritize_scenario(out, "gamma")["summary"]
        requests[-1]["结论"] = out["summary"]
        return out

    async def generate(provider, instructions, payload, *, planning, model, reasoning_effort):
        calls.append(dict(规划=planning, 有关联结果="可选指标" in payload, 模型=model, 请求档位=reasoning_effort))
        if live:
            actual = await local(provider, instructions, payload, planning=planning,
                                 model=model, reasoning_effort=reasoning_effort)
            calls[-1]["实际档位回执"] = actual.actual_effort
            return actual
        if planning:
            item = ({"evidence":["positions"]} if sample in ("link","partial") and len(calls) == 1 else HIST
                    if sample in ("link","named","partial") else RANK)
        elif sample == "direct":
            item = [{"id":"Rating","t":"综合预警为 2 级。"}]
        else:
            item = [{"id":k,"t":v["values"].get("核算结论") or v["values"]["关联结论"]}
                    for k,v in payload["证据卡"].items()]
        return models.ModelReply(provider=provider, model=model, actual_model=model, reasoning_effort=reasoning_effort,
                                 latency_ms=1, input_tokens=None,output_tokens=None,total_tokens=None,
                                 text=json.dumps(item, ensure_ascii=False))

    question = QUESTIONS["link" if sample == "partial" else sample]
    body = qa_api.Question(question=question, request_id=uuid4())
    key = str(body.request_id)
    qa.store.begin(trace, key, question)
    qa.running[trace] = key
    with patch.object(GatewayClient, "call_qa", monitor), patch.object(models, "_complete", side_effect=generate):
        await qa.run(task, body, [])
    public = (await qa.view(trace, SimpleNamespace(headers={})))["rows"][-1]
    row = qa.store.rows(trace)[-1]
    usage = row["usage"]
    timeline = public["timeline"]
    assert before == snapshot(store) and frozen == path.read_bytes()
    assert len(calls) <= 3 and len(usage.get("actions", [])) <= 3
    control = None
    if sample == "link":
        control = history_stats(doc, dict(operation="alerts",period="sessions",count=20,metrics=["alert_level"]))["summary"]
    out = dict(问题=question, 归档日期=doc["as_of"], 模拟持仓=doc["workbench"]["portfolio"], 绑定模型=doc["model"],
               结果=public["status"], 答复=public["answer"], 说明=public["detail"], 模型调用=usage["calls"], 调整=usage.get("actions"),
               调整阶段=calls, MCP=requests, 耗时毫秒=row["elapsed_ms"], 停止=usage.get("stop_reason"),
               对照单独离线计算=control, 回看=timeline, 任务及报告未改=True, 审计=audit(root), 摘要=stamp)
    if not live:
        ui = {k:task.get(k) for k in ("trace_id","status","created_at","elapsed_ms","tokens","report_path")}
        ui["inputs"] = {k:task["inputs"].get(k) for k in ("provider","model","source","as_of","reasoning_effort")}
        ui["result"] = {"risk":{"workbench":{"portfolio":doc["workbench"]["portfolio"]},
                                **{k:doc.get(k) for k in ("alert_level","valid_indicator_count")}}}
        out.update(ui_task=ui, ui_row=public)
    print(sample, public["status"], usage.get("actions"), str(public["answer"])[:210], public["detail"], flush=True)
    save("M43_" + ("在线" if live else "隔离") + sample, out)
    if sample == "partial":
        assert public["status"] == "answered" and public["execution"]["outcome"] == "partial"
        assert "重合" in public["answer"] and "7 天" not in public["answer"]
        assert "未授权" in json.dumps(public, ensure_ascii=False)
        assert len(requests)==1 and len(calls)==2 and usage["stop_reason"]=="partial"
        return
    assert public["status"] == "answered"
    assert len(calls) == {"link":3, "direct":1, "empty":1}.get(sample, 2)
    assert len(requests) == (0 if sample in ("empty","direct") else 1)
    if sample in ("link","named"):
        params = requests[0]["参数"]
        assert params["metrics"] == ["concentration"] and params["count"] == 20
        assert "7" in requests[0]["结论"] and "7" in public["answer"]
    elif sample in ("rank","whole"):
        assert ("16,523,500" if sample == "rank" else "92,000").replace(",","") in public["answer"].replace(",","")
    elif sample == "empty":
        assert "没有" in public["answer"]


async def main(args):
    first, second = archived(), second_sample()
    inner = secrets.token_hex(24)
    with TemporaryDirectory() as folder, patch.dict(os.environ, RISKAPP_DATA_DIR=folder,
            RISK_DB_PATH=str(Path(folder)/"tasks.sqlite3"), RISK_SERVICE_KEY=inner), \
            patch.object(model_store, "reject_key"), patch.object(models, "_invalidate_model"):
        root = Path(folder)
        store = TraceStore(root/"tasks.sqlite3")
        original = prepare(root, store)
        base = original["workbench"]["base_data_id"]
        shutil.copyfile(VAR/f"market/{base}.json", root/f"market/{base}.json")
        copy_second(root, store, second)
        async with AsyncExitStack() as stack:
            await start(root, stack, inner, store)
            for sample in args.samples:
                await run(root, store, second if sample in ("empty","whole") else first, sample, args.live)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--samples", nargs="+", choices=[*QUESTIONS, "partial"], default=list(QUESTIONS))
    asyncio.run(main(parser.parse_args()))
