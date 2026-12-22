"""M40/M41 隔离复演。默认使用规划替身，--live 才使用归档绑定的模型。"""
import argparse
import asyncio
import hashlib
import json
import os
import secrets
import shutil
from contextlib import AsyncExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import yaml

from riskapp.agent import executor
from riskapp.integrations.models import storage as model_store
from riskapp.integrations.models import client as models
from riskapp.qa import orchestrator as report_qa
from riskapp.agent import skill_loader as skill_catalog
from riskapp.agent.planning import CURVE, GAMMA
from riskapp.integrations.mcp.gateway import build_gateway
from riskapp.integrations.mcp.qa_tools import QA_TOOL_DETAILS
from riskapp.qa.api import QARuntime
from riskapp.integrations.mcp.services import build_service
from riskapp.agent.skill_loader import TOOL_DETAILS
from riskapp.runtime.records.tracing import TraceStore
from tools.support.mcp_server import serve
from tools.regression.check_m37_gateway import VAR, prepare
from tools.support.qa_samples import archived
from tools.support.agent_fakes import fixed_planner

CASES = {
    "both": "这处下凹主要是谁变了？落在预警区域的持仓，主要集中在哪两笔？",
    "priority": "今天应该优先核查什么？",
    "grade": "只要告诉我综合预警几级。",
    "curve": "这处下凹主要是谁变了？",
    "gamma": "落在预警区域的持仓，主要集中在哪两笔？",
    "empty": "",
    "off": "落在预警区域的持仓，主要集中在哪两笔？",
}
F = {p.as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
     for p in sorted(Path("riskapp").rglob("*.py"))}
if not F:
    raise RuntimeError("请从项目根目录运行本脚本")


async def start(root, stack, inner, store):
    urls = {n:await stack.enter_async_context(serve(build_service(n))) for n in ("market","risk","case","report")}
    cfg = root / "gateway.yaml"
    cfg.write_text(yaml.safe_dump({"services":{n:{"url":u,"timeout":90} for n,u in urls.items()},
                                      "allowlist":[*TOOL_DETAILS,*QA_TOOL_DETAILS]}), encoding="utf8")
    key = secrets.token_hex(24)
    address = await stack.enter_async_context(serve(build_gateway(cfg, key, store, inner)))
    os.environ.update(GATEWAY_URL=address, GATEWAY_API_KEY=key)


async def controlled_plan(provider, model, reasoning_effort, **kwargs):
    reply = await fixed_planner()(provider, **kwargs)
    selected = [] if kwargs["goal"] == CASES["priority"] else [GAMMA,CURVE,GAMMA]
    reply.text = json.dumps(dict(json.loads(reply.text),skills=["comprehensive"],analyses=selected))
    reply.model = reply.actual_model = model
    return reply


async def controlled_pick(provider, **kw):
    return SimpleNamespace(model=kw["model"], actual_model=kw["model"], total_tokens=7,
                           text=json.dumps(dict(id=GAMMA,basis="position_overlap")))


async def controlled_read(provider, **kw):
    return SimpleNamespace(model=kw["model"], actual_model=kw["model"], total_tokens=11, text="{}")


async def run(root, task, store, sample, live):
    tid = "web-" + uuid4().hex
    qa = QARuntime(root/"report_qa.sqlite3")
    qa.open(tid)
    params = dict(task["inputs"],goal=CASES[sample])
    if not live:
        params.update(planner=controlled_plan,narrator=controlled_read,supplement_selector=controlled_pick)
    skill_root = skill_catalog.ROOT
    if sample == "off":
        skill_root = root / "skills"
        shutil.copytree(skill_catalog.ROOT, skill_root)
        path = skill_root/"analysis"/"portfolio"/"SKILL.md"
        head, content = path.read_text(encoding="utf8").split("\n---\n",1)
        meta = yaml.safe_load(head[4:])
        assert [a["id"] for a in meta.pop("analyses")] == [GAMMA]
        path.write_text("---\n"+yaml.safe_dump(meta,allow_unicode=True,sort_keys=False)+"---\n"+content,encoding="utf8")
    with patch.object(executor,"SKILLS",skill_root):
        row = await executor.execute_task(trace_id=tid, store=store, capture_rules=qa.capture_rules, **params)
    assert row["status"] == "completed"
    report_qa.validate_task(row)
    r = row["result"]
    doc = r["report"]
    ref = task["result"]["report"]
    for key in ("data_id","as_of","features","triggers","alert_level","workbench","portfolio","case"):
        assert doc[key]==ref[key],key
    assert len(doc["features"])==5 and doc["alert_level"]==2
    assert list(qa.rules[tid])==r["skills"]
    assert all("### 05 " in x["text"] and "### 07 " in x["text"] and "### 08 " not in x["text"] for x in qa.rules[tid].values())
    path = root / row["report_path"]
    md = path.with_suffix(".md").read_text(encoding="utf8")
    assert json.loads(path.read_bytes())==doc
    events = store.events(tid)
    tools = [e["tool"] for e in events if e["event_type"]=="step" and e["status"]=="ok"]
    assert tools == [skill_catalog.MARKET, skill_catalog.RISK, skill_catalog.CASE, skill_catalog.REPORT]
    items=doc.get("supplemental",{}).get("items",[])
    assert all(x["summary"] in md and x["status"]=="ok" for x in items)
    expected = {"both":[CURVE,GAMMA],"curve":[CURVE],"gamma":[GAMMA],"off":[], "grade":[]}
    ids = [x["id"] for x in items]
    if sample in expected:
        assert ids==expected[sample],(sample,ids)
    if sample=="priority" and not live:
        assert ids==[GAMMA] and items[0]["source"]=="model"
    calls = r["model_calls"]
    assert len(calls)==(3 if any(c["stage"]=="补充选择" for c in calls) else 2)
    assert all(c["model"]==params["model"] for c in calls)
    assert all("### 05 " not in str(row[k]) for k in ["result","inputs"])
    result = dict(目标=CASES[sample],实测="归档原模型" if live else "受控模型",日期=doc["as_of"],
                  快照=doc["data_id"],模型=params["model"],请求档位=params["reasoning_effort"],
                  调用=[{k:call.get(k) for k in ("stage","actual_model","total_tokens","latency_ms")} for call in calls],
                  耗时毫秒=row["elapsed_ms"],技能=r["skill_versions"],工具=tools,与原归档五项指标组合及案例相同=True,
                  等级=doc["alert_level"],触发项=doc["triggers"],会话规则与实载一致=True,
                  同源报告重读及Markdown核对=True,解读=doc["reading"]["generation"],
                  分段校验=doc["reading"]["fallback_details"],采用模型段落=doc["reading"]["model_sections"],
                  补充分析=[{k:x[k] for k in ("id","owner","source","status","summary")} for x in items],
                  选择记录=[e["summary"] for e in events if e["event_type"]=="selection"],摘要=F)
    label = ("在线" if live else "隔离")+sample
    file = next(p for v in range(1,1000) if not (p:=VAR/f"checks/M40_{label}_v{v}.json").exists())
    with file.open("x",encoding="utf8") as out:
        json.dump(result,out,ensure_ascii=False,indent=2)
    print(file.name, len(calls), ids, row["elapsed_ms"],flush=True)


async def main(options):
    task = archived()
    inner = secrets.token_hex(24)
    with TemporaryDirectory() as folder, patch.dict(os.environ, RISKAPP_DATA_DIR=folder,
            RISK_DB_PATH=str(Path(folder)/"tasks.sqlite3"),RISK_SERVICE_KEY=inner), \
            patch.object(model_store,"reject_key"), patch.object(models,"_invalidate_model"):
        root = Path(folder)
        store = TraceStore(root/"tasks.sqlite3")
        original = prepare(root,store)
        base = original["workbench"]["base_data_id"]
        shutil.copyfile(VAR/f"market/{base}.json",root/f"market/{base}.json")
        async with AsyncExitStack() as stack:
            await start(root,stack,inner,store)
            for sample in options.samples:
                await run(root,task,store,sample,options.live)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live",action="store_true")
    parser.add_argument("--samples",nargs="+",choices=CASES,default=["both"])
    if not __debug__:
        raise RuntimeError("请启用测试断言。")
    asyncio.run(main(parser.parse_args()))
