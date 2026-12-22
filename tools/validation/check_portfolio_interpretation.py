"""M42 用临时数据目录及独立 MCP 网关复演历史样本。指定 --live 才会调用归档原模型。"""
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
from unittest.mock import patch
from uuid import uuid4

import httpx
from fastapi import FastAPI

from riskapp.agent import executor
from riskapp.integrations.models import client as models
from riskapp.integrations.models import storage as model_store
from riskapp.qa import orchestrator as report_qa
from riskapp.agent import skill_loader as skill_catalog
from riskapp.runtime.workbench.inputs import Selection
from riskapp.simulation.workspace import freeze_simulation
from riskapp.qa.api import QARuntime
from riskapp.runtime.records.tracing import TraceStore
from riskapp.runtime.workbench.tasks import router
from tools.regression.check_m37_gateway import VAR, prepare
from tools.support.qa_samples import archived
from tools.regression.check_m40_flow import CASES, controlled_plan, controlled_pick, controlled_read, start

_BAD = "关联持仓净 Vega 与全仓同向。此句是受控错误草稿。"
_GOOD = "近端和远端波动率若反向变化，合计净额会掩盖各期限的风险。"


def save(label, obj):
    if stamp := os.environ.get("M4243_SNAPSHOT"):
        obj["版本摘要"] = stamp
    path = next(p for v in range(1, 1000) if not (p := VAR/f"checks/{label}_v{v}.json").exists())
    with path.open("x", encoding="utf8") as out:
        json.dump(obj, out, ensure_ascii=False, indent=2)
    print(path.name, flush=True)


def digest(paths):
    return {p: hashlib.sha256(Path(p).read_bytes()).hexdigest() for p in paths}


async def mixed_read(provider, **kw):
    """保持结构和引用有效。仅把关联持仓与全仓的净 Vega 方向关系故意写反。"""
    specs = kw["evidence"]["持仓解读依据"]
    assert "关联持仓净 Vega 为负，全仓净 Vega 为正。" in specs["impact"]["依据"]
    reply = await controlled_read(provider, **kw)
    reply.text = json.dumps({
        "summary": "预警反映的是相对历史基线的偏离。",
        "market": "单日变动与历史偏离对应的比较区间不同。",
        "portfolio": {"impact": {"ref": specs["impact"]["ref"], "text": _BAD},
                      "term": {"ref": specs["term"]["ref"], "text": _GOOD}},
    }, ensure_ascii=False)
    return reply


async def verify_mixed(root, trace, path, report):
    """重新连接临时库。使用网页实际路由读取任务、时间线和两个下载文件。"""
    app = FastAPI()
    app.include_router(router)
    app.state.traces = TraceStore(root / "tasks.sqlite3")
    url = "/api/tasks/" + trace
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
        responses = [(await client.get(url + part)).raise_for_status()
                     for part in ("", "/timeline", "/report.json", "/report.md")]
    task, events = (r.json() for r in responses[:2])
    archived, markdown = (r.content for r in responses[2:])
    assert archived == path.read_bytes() and markdown == path.with_suffix(".md").read_bytes()
    assert json.loads(archived) == report == task["result"]["report"]
    reading = task["result"]["report"]["reading"]
    checks = {row["id"]: row for row in reading["portfolio_checks"]}
    assert reading["generation"] == "mixed" and "portfolio" in reading["model_sections"]
    assert not reading["fallback_sections"] and set(checks) == {"impact", "term"}
    assert checks["impact"]["status"] == "local" and checks["impact"]["reason"] == "敏感度方向比较不符"
    assert checks["term"]["status"] == "model"
    texts = {"任务": json.dumps(task, ensure_ascii=False), "时间线": json.dumps(events, ensure_ascii=False),
             "JSON": archived.decode("utf8"), "Markdown": markdown.decode("utf8")}
    assert not any(s in text for s in _BAD.split("。") if s for text in texts.values())
    assert all(_GOOD in texts[k] for k in ("任务", "JSON", "Markdown"))
    # 仅留公开的隔离任务与模拟持仓，防止环境路径或临时鉴权信息写入验收记录。
    assert not any(secret and secret in text for secret in (os.environ["RISK_SERVICE_KEY"],
                   os.environ["GATEWAY_API_KEY"], root.name, Path.home().name) for text in texts.values())
    return dict(task=task, timeline=events, reading=reading, 模型类型="受控替身，仅异常关联子段方向错误",
                混合回退核验=dict(网页接口状态=[r.status_code for r in responses],
                             数据库重读与JSON一致=True, 下载与归档字节一致=True,
                             已核对无被拒草稿=list(texts), 合格子段在任务和双格式留存=True,
                             归档SHA256={k: hashlib.sha256(v).hexdigest()
                                         for k, v in (("JSON", archived), ("Markdown", markdown))}))


async def run(root, task, store, sample, live, mixed=False):
    trace = "web-" + uuid4().hex
    qa = QARuntime(root/"report_qa.sqlite3")
    qa.open(trace)
    simulated = sample == "S06"
    params = dict(task["inputs"], goal=CASES["gamma" if simulated else sample])
    if simulated:
        ref, snap = freeze_simulation(Selection(market="simulated", scenario="S06", strength="standard", portfolio="P05"))
        params.update(source="simulated", simulation=snap["simulation"], data_id=ref, as_of=snap["as_of"])
        del params["workbench"]
    if not live:
        params.update(planner=controlled_plan, narrator=mixed_read if mixed else controlled_read,
                      supplement_selector=controlled_pick)
    stamp = digest([f.as_posix() for f in sorted(Path("riskapp").rglob("*.py"))]
                   + [f"skills/analysis/{s}/SKILL.md" for s in ("portfolio", "report")])
    row = await executor.execute_task(trace_id=trace, store=store, capture_rules=qa.capture_rules, **params)
    assert row["status"] == "completed", row["status"]
    report_qa.validate_task(row)
    result = row["result"]
    report = result["report"]
    if not simulated:
        for k in ("data_id", "as_of", "features", "triggers", "alert_level", "workbench", "portfolio", "case"):
            assert report[k] == task["result"]["report"][k], k
    assert len(report["features"]) == 5 and report["alert_level"] == (3 if simulated else 2)
    assert list(qa.rules[trace]) == result["skills"]
    path = root / row["report_path"]
    md = path.with_suffix(".md").read_text(encoding="utf8")
    assert json.loads(path.read_bytes()) == report
    tools = [e["tool"] for e in store.events(trace) if e["event_type"] == "step" and e["status"] == "ok"]
    expected = [skill_catalog.MARKET, skill_catalog.RISK, skill_catalog.REPORT]
    if not simulated:
        expected.insert(2, skill_catalog.CASE)
    assert tools == expected
    calls = result["model_calls"]
    assert len(calls) == (3 if any(c["stage"] == "补充选择" for c in calls) else 2)
    assert all(c["model"] == params["model"] for c in calls)
    reading = report["reading"]
    text = next(s["text"] for s in reading["sections"] if s["id"] == "portfolio")
    assert all(line in md for line in text.splitlines() if line)
    checks = reading.get("portfolio_checks", [])
    assert checks
    out = dict(目标=params["goal"], 日期=report["as_of"], 来源=report["source"], 快照=report["data_id"],
               模型=params["model"], 请求档位=params["reasoning_effort"], 技能=result["skill_versions"], 工具=tools,
               调用=[{k: call.get(k) for k in ("stage","actual_model","total_tokens","latency_ms")} for call in calls],
               耗时毫秒=row["elapsed_ms"], 等级=report["alert_level"], 触发项=report["triggers"],
               归档五项等一致=None if simulated else True, 同源JSON及Markdown=True, 解读=reading["generation"],
               采用段落=reading["model_sections"], 回退=reading["fallback_details"], 持仓分项=checks, 持仓正文=text, 摘要=stamp)
    print(sample, len(calls), [(x["id"], x["status"], x["reason"]) for x in checks], flush=True)
    if mixed:
        out.update(await verify_mixed(root, trace, path, report))
    save("M42_" + ("在线" if live else "受控回退" if mixed else "隔离") + sample, out)


async def main(args):
    task = archived()
    inner = secrets.token_hex(24)
    with TemporaryDirectory() as folder, patch.dict(os.environ, RISKAPP_DATA_DIR=folder,
            RISK_DB_PATH=str(Path(folder)/"tasks.sqlite3"), RISK_SERVICE_KEY=inner), \
            patch.object(model_store, "reject_key"), patch.object(models, "_invalidate_model"):
        root = Path(folder)
        store = TraceStore(root/"tasks.sqlite3")
        original = prepare(root, store)
        base = original["workbench"]["base_data_id"]
        shutil.copyfile(VAR/f"market/{base}.json", root/f"market/{base}.json")
        async with AsyncExitStack() as stack:
            await start(root, stack, inner, store)
            for sample in args.samples:
                await run(root, task, store, sample, args.live, args.mixed)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--live", action="store_true")
    mode.add_argument("--mixed", action="store_true", help="受控模型在 P05 归档中仅写错关联敏感度方向，核验局部回退")
    parser.add_argument("--samples", nargs="+", choices=[*CASES, "S06"], default=["both"])
    args = parser.parse_args()
    if args.mixed and "S06" in args.samples:
        parser.error("--mixed 仅适用于真实行情 P05 案例")
    asyncio.run(main(args))
