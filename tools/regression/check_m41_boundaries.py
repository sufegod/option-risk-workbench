"""M40/M41 仅本地试算、问答取证与工具权限复核。运行 python -B -m tools.regression.check_m41_boundaries。"""
import asyncio
import hashlib
import json
import os
import secrets
import shutil
import sqlite3
from contextlib import AsyncExitStack, ExitStack, closing
from datetime import datetime
from itertools import count
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlsplit
from uuid import uuid4

import httpx

from riskapp.agent import planning as analysis_loop
from riskapp.agent import executor
from riskapp.integrations.models import client as models
from riskapp.qa import api as qa_api
from riskapp.qa import orchestrator as report_qa
from riskapp.agent import skill_loader as skill_catalog
from riskapp.app import app
from riskapp.integrations.mcp.client import GatewayClient, discover
from riskapp.integrations.mcp.qa_tools import HISTORY, QA_TOOL_DETAILS, QAError
from riskapp.agent.catalog import public_skills
from tools.regression.check_m37_gateway import VAR, prepare, snapshot
from tools.regression.check_m40_flow import (CASES, TraceStore, archived, controlled_pick, controlled_plan,
                                  controlled_read, start)

HIST = "过去60个交易日局部曲率和截面集中度同时预警有几天？"
DIRECT = "局部曲率和截面集中度是什么意思？"


def inventory():
    directory = public_skills()
    assert not directory["warnings"]
    entries = []
    for row in directory["items"]:
        from riskapp.agent.skill_loader import skill_path
        path = skill_path(row["id"])
        info = {k: row[k] for k in ("id", "name", "version", "scope", "tools")}
        if row["scope"] == "qa":
            assert set(row["tools"]) <= set(QA_TOOL_DETAILS)
        entries.append(info | {"路径": path.as_posix(), "摘要": hashlib.sha256(path.read_bytes()).hexdigest()})
    assert len(entries) == len({r["id"] for r in entries}) == 9
    assert sum(row["scope"] == "qa" for row in entries) == 3
    return entries


def audit(directory):
    path = directory / "qa_audit.sqlite3"
    if not path.exists():
        return []
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        rows = db.execute("SELECT tool,status,elapsed_ms,ticket_digest IS NULL "
                          "FROM qa_tool_events ORDER BY event_id").fetchall()
    assert all(r[3] for r in rows)
    return [dict(工具名=r[0], 状态=r[1], 毫秒=r[2]) for r in rows]


async def exercise(root, store, inner, initial, stack):
    baseline = prepare(root, store)
    base = baseline["workbench"]["base_data_id"]
    shutil.copyfile(VAR/f"market/{base}.json", root/f"market/{base}.json")
    (root/"market/index").mkdir(exist_ok=True)
    for file in (root/"market").glob("mkt-real-*.json"):
        index = VAR/"market/index"/file.name
        if index.is_file():
            shutil.copyfile(index, root/"market/index"/file.name)
    await start(root, stack, inner, store)
    client = GatewayClient()
    assert urlsplit(client.url).port not in range(8765, 8776)
    qa_url = client.url.removesuffix("/mcp") + "/qa/mcp"
    formal = sorted(t.name for t in await discover(client.url, headers=client.headers()))
    allowed = sorted(t.name for t in await discover(qa_url, headers=client.headers()))
    assert formal == sorted(skill_catalog.TOOL_DETAILS) and allowed == sorted(QA_TOOL_DETAILS)
    assert not set(formal).intersection(allowed)
    print("临时网关已核对", formal, allowed, flush=True)
    runtime = qa_api.QARuntime(root/"report_qa.sqlite3")
    trace = "web-" + uuid4().hex
    session = runtime.open(trace)
    options = dict(initial["inputs"], goal=CASES["both"])
    with patch.object(models, "_complete", side_effect=AssertionError("正式任务须用离线模型替身")) as forbidden:
        row = await executor.execute_task(trace_id=trace, store=store, capture_rules=runtime.capture_rules,
                                          planner=controlled_plan, narrator=controlled_read,
                                          supplement_selector=controlled_pick, **options)
        forbidden.assert_not_called()
    assert row["status"] == "completed"
    report_qa.validate_task(row)
    report = row["result"]["report"]
    assert len(report["supplemental"]["items"]) == 2 and len(report["analysis"]["model_calls"]) == 2
    saved = snapshot(store)
    path = root/row["report_path"]
    before = path.read_bytes()
    assert trace in runtime.rules
    names = set(runtime.rules[trace])
    assert names == set(report["analysis"]["skills"])
    assert all(report["analysis"]["skill_versions"][k] == v["version"]
               for k, v in runtime.rules[trace].items())
    print("临时正式报告已归档，会话实载", sorted(names), flush=True)
    info = dict(范围="2026-12-18 真实市场 P05 模拟持仓，临时工作台新建报告。受控离线模型，"
                     "本地试算用实际 ASGI 接口，问答用 QARuntime，MCP 为真实本机 HTTP 传输。未调用在线模型。",
                日期=report["as_of"], 正式目录=formal, 问答目录=allowed, 问答会话实载=sorted(names))
    requests, received = [], []
    transport = GatewayClient.call_qa

    async def observe(connection, tool, **options):
        payload = await transport(connection, tool, **options)
        received.append({"工具": tool, "参数": options["params"], "统计": payload["summary"]})
        return payload

    async def offline(provider, instructions, payload, *, planning, model, reasoning_effort):
        rules = payload.get("同版专业规则", {})
        for text in rules.values():
            assert all(text.count("### " + k) == 1 for k in ("05", "06", "07"))
            assert all(k not in text for k in ("### 01", "### 04", "### 08", "参考附录", *formal))
        requests.append(dict(阶段="规划" if planning else "解读", 规则=list(rules)))
        if planning:
            obj = {"operations": ["history"], "history": {"relation": "joint", "outputs": ["count"]}}
        elif payload["问题"] == HIST:
            obj = [{"id": "history", "t": received[-1]["统计"]}]
        else:
            obj = [{"id": "Curve", "t": "曲率反映相邻报价的平滑程度。"},
                   {"id": "Conc", "t": "截面集中度反映敏感度的区域分布。"}]
        return models.ModelReply(provider=provider, model=model, actual_model=model,
                                 reasoning_effort=reasoning_effort, latency_ms=1,
                                 input_tokens=None, output_tokens=None, total_tokens=None,
                                 text=json.dumps(obj, ensure_ascii=False))

    with ExitStack() as blocked:
        guard = {key: blocked.enter_context(patch.object(analysis_loop, key, side_effect=AssertionError(key)))
                 for key in ("planning_index", "unpack", "supplement")}
        guard["execute_task"] = blocked.enter_context(patch.object(executor, "execute_task",
                                                                  side_effect=AssertionError("误入正式任务")))
        blocked.enter_context(patch.object(models, "_complete", side_effect=offline))
        blocked.enter_context(patch.object(GatewayClient, "call_qa", observe))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1") as web:
            response = await web.post("/api/desk/preview", json=dict(market="real", portfolio="P05", data_id=base))
        assert response.status_code == 200, response.status_code
        risk = response.json()["risk"]
        assert len(risk["features"]) == 5 and risk["alert_level"] == report["alert_level"] == 2
        assert not requests and not audit(root) and "supplemental" not in risk and snapshot(store) == saved
        info["仅本地试算"] = dict(路径="/api/desk/preview", HTTP=response.status_code, 指标数=5, 等级=2,
                                 模型调用=len(requests), 问答MCP=0, 未新建正式任务=True)
        print("仅本地试算通过", flush=True)
        for question, expected in ((DIRECT, 1), (HIST, 2)):
            requests.clear()
            body = qa_api.Question(question=question, request_id=uuid4())
            rid = str(body.request_id)
            runtime.store.begin(trace, rid, question)
            runtime.running[trace] = rid
            await runtime.run(row, body, [])
            current = runtime.store.rows(trace)[-1]
            assert current["status"] == "answered", (current["status"], current.get("detail"), requests)
            assert len(requests) == len(current["usage"]["calls"]) == expected, requests
            assert requests[-1]["规则"] == ["波动率曲面分析 v1.1.0", "Greeks 截面集中度分析 v1.0.1"], requests
            if question == HIST:
                assert len(received) == 1 and len(audit(root)) == 1
                assert "7 天" in received[0]["统计"] and received[0]["工具"] == HISTORY, received
                info["MCP实收"] = received[0]
            else:
                assert not audit(root)
            info[question] = dict(状态=current["status"], 模型调用=list(requests), 问答MCP=len(audit(root)),
                                  专业规则仅含05至07节=True, 答复摘录=current["answer"][:135])
            print(question, info[question], flush=True)
        info["正式分析函数调用计数"] = {k: v.call_count for k, v in guard.items()}
        assert not any(info["正式分析函数调用计数"].values())
    denied = {}
    for tool in formal:
        request = str(uuid4())
        runtime.store.begin(trace, request, "隔离权限检查")
        try:
            await client.call_qa(tool, trace_id=trace, request_id=request, data_id=report["data_id"], params={})
        except QAError as exc:
            assert exc.status == "denied", exc.status
            denied[tool] = exc.status
            runtime.store.finish(trace, request, detail=str(exc))
        else:
            raise AssertionError(tool)
    rows = audit(root)
    assert rows[0]["工具名"] == HISTORY and [r["状态"] for r in rows] == ["ok"] + ["denied"] * 4
    assert len(denied) == 4 and all(r["工具名"] is None for r in rows[1:])
    info.update(问答入口调用正式工具=denied, 网关问答审计=rows, 审计说明="拒绝目录外工具时审计不保留其名称。")
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(report_qa=runtime)),
                              headers={"x-qa-session": session})
    assert runtime.active(trace, request)
    await qa_api.end(trace, request)
    assert not runtime.active(trace, request) and trace not in runtime.rules
    assert snapshot(store) == saved and path.read_bytes() == before
    info.update(会话结束已释放=True, 正式任务及事件未改写=True, 报告字节不变=True)
    return info


async def main():
    initial = archived()
    inner = secrets.token_hex(24)
    with TemporaryDirectory(prefix="m41-qa-") as tmp, patch.dict(
            os.environ, RISKAPP_DATA_DIR=tmp, RISK_DB_PATH=str(Path(tmp)/"tasks.sqlite3"),
            RISK_SERVICE_KEY=inner):
        root = Path(tmp)
        async with AsyncExitStack() as stack:
            info = await exercise(root, TraceStore(root/"tasks.sqlite3"), inner, initial, stack)
    assert not root.exists()
    info.update(临时目录已清理=True, 核验时间=datetime.now().astimezone().isoformat(timespec="seconds"),
                版本=app.version, 技能清单=inventory())
    for v in count(1):
        path = VAR/f"checks/M41_边界复核_v{v}.json"
        try:
            with path.open("x", encoding="utf8") as out:
                json.dump(info, out, ensure_ascii=False, indent=2)
        except FileExistsError:
            continue
        print(path.name, flush=True)
        break


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("请开启测试断言。")
    asyncio.run(main())
