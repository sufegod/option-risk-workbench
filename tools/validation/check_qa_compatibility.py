"""Q14 兼容性复演。只启动临时环回 MCP，网页接口走进程内 ASGI，所有模型均为离线替身。"""

import asyncio
import json
import os
import platform
import secrets
import shutil
import sqlite3
import threading
from contextlib import (
    AsyncExitStack,
    ExitStack,
    asynccontextmanager,
    closing,
    contextmanager,
)
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
import yaml

from riskapp.agent import executor
from riskapp.integrations.models import storage as model_store
from riskapp.integrations.models import client as models
from riskapp.qa import analysis as qa_analysis
from riskapp.qa.evidence.rules import _skill
from riskapp.qa.records.execution import new_usage
from riskapp.integrations.mcp import services
from riskapp.agent import skill_loader as skill_catalog
from riskapp.runtime.workbench import tasks as web_tasks
from riskapp.app import app
from riskapp.integrations.mcp.gateway import build_gateway
from riskapp.integrations.mcp.client import GatewayClient, discover
from riskapp.integrations.mcp.qa_tools import HISTORY, SCENARIO
from riskapp.runtime.launcher.stack import BUSINESS, DesktopStack
from riskapp.reports.archive import (
    V1_TITLES,
    archive_report,
    as_markdown,
    canonical,
    report_directory,
)
from riskapp.agent.skill_loader import CASE, MARKET, REPORT, RISK
from riskapp.runtime.records.tracing import TraceStore
from tools.support.mcp_server import serve
from tools.support.agent_fakes import fixed_planner

ROOT = Path(__file__).resolve().parents[2]
FORMAL = {MARKET, RISK, CASE, REPORT}
ORIGINAL = {"comprehensive", "surface", "greeks", "portfolio", "case_review", "report"}
QA = {"report_qa": [], "historical_statistics": [HISTORY], "scenario_analysis": [SCENARIO]}
CHOICE = {"provider": "local_abcdef0123456789", "model": "fixture", "reasoning_effort": "high"}
BOOK = {"market": "simulated", "scenario": "S02", "strength": "strong", "portfolio": "P02"}
LOCAL = {"X-Report-QA": "local"}
QUESTION = "Q14隔离核对：本次综合风险由什么触发？"
TRIAL = "如果全部持仓减半呢？"


async def plan(provider, *, model, reasoning_effort, **kw):
    assert kw["required_tools"] == [t["name"] for t in kw["catalog"]] == [MARKET, RISK, REPORT]
    assert not any(name in kw["skills"] for name in (*QA, HISTORY, SCENARIO))
    return await fixed_planner()(provider, **kw)


async def offline(provider, instructions, payload, *, planning, **kw):
    assert {"provider": provider, **kw} == CHOICE
    # 规划只确认问题范围。解读返回空对象，触发程序按已核实证据生成文字。
    result = {}
    if planning:
        assert payload["问题"] == TRIAL
        result = {"operations": ["scenario"], "scenario": {
            "dimension": "unspecified", "requested_count": None, "explicit_levels": [],
            "explicit_scenarios": [], "portfolio_mode": "adjust"}}
    return SimpleNamespace(**CHOICE, text=json.dumps(result), actual_model=None, actual_effort=None)


@asynccontextmanager
async def isolated(root):
    key, inner = secrets.token_hex(32), secrets.token_hex(32)
    env = {k: os.environ[k] for k in ("SYSTEMROOT", "TEMP", "TMP", "PATH") if k in os.environ}
    env.update(RISKAPP_DATA_DIR=str(root), RISK_DB_PATH=str(root / "tasks.sqlite3"),
               GATEWAY_API_KEY=key, RISK_SERVICE_KEY=inner, OPENAI_AGENTS_DISABLE_TRACING="1")
    skills = root / "skills"
    for name in ORIGINAL | QA.keys():
        target = skill_catalog.skill_path(name, skills)
        target.parent.mkdir(parents=True)
        shutil.copyfile(skill_catalog.skill_path(name), target)
    async with AsyncExitStack() as stack:
        stack.enter_context(patch.dict(os.environ, env, clear=True))
        for module, name, value in (
            (skill_catalog, "ROOT", skills), (executor, "SKILLS", skills),
            (models, "ROOT", root), (models, "ACCESS_FILE", root / "unused.json"),
            (models, "CONFIG_FILE", root / "unused.yaml"),
        ):
            stack.enter_context(patch.object(module, name, value))
        for module in (models, web_tasks):
            stack.enter_context(patch.object(module, "provider_status", return_value={"configured": True}))
            stack.enter_context(patch.object(module, "resolve_selection", return_value=CHOICE))
        stack.enter_context(patch.object(models, "_selection", return_value=(SimpleNamespace(checks={}), CHOICE)))
        stack.enter_context(patch.object(models, "selection_names",
                                         return_value={"provider_name": "离线替身", "model_name": "固定响应"}))
        stack.enter_context(patch.object(model_store, "remember"))
        stack.enter_context(patch.object(executor, "select_mode", side_effect=AssertionError("不应选择意图")))
        stack.enter_context(patch.object(executor, "generate_plan", side_effect=plan))
        stack.enter_context(patch.object(executor, "generate_report_text",
                                         return_value=SimpleNamespace(text="{}", total_tokens=None, model="fixture")))
        stack.enter_context(patch.object(models, "_complete", side_effect=offline))
        await stack.enter_async_context(web_tasks.lifespan(app))
        config = root / "gateway.yaml"
        urls = {s: await stack.enter_async_context(serve(services.build_service(s))) for s in BUSINESS}
        settings = {"services": {k: {"url": v, "timeout": 30} for k, v in urls.items()}, "allowlist": sorted(FORMAL)}
        config.write_text(yaml.safe_dump(settings), encoding="utf8")
        gateway = build_gateway(config, key, app.state.traces, inner)
        os.environ["GATEWAY_URL"] = await stack.enter_async_context(serve(gateway))
        http = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1",
                                 headers={"X-Workbench-Action": "manage"}, trust_env=False)
        yield await stack.enter_async_context(http), config


@contextmanager
def damaged(name):
    path = skill_catalog.skill_path(name)
    if path.is_relative_to(ROOT / "skills"):
        raise ValueError("仅允许损坏隔离目录中的技能副本")
    original = path.read_bytes()
    try:
        path.write_text("---\nname: [\n---\n损坏的测试文件", encoding="utf8")
        yield
    finally:
        path.write_bytes(original)


async def get(http, path, **kwargs):
    return (await http.get(path, **kwargs)).raise_for_status().json()


async def check_directory(http, config, expected):
    gateway = GatewayClient()
    port = urlsplit(gateway.url).port
    stack = DesktopStack(config, port, 1, lambda *args: None, threading.Event())
    stack._prepare()
    stack.env["GATEWAY_API_KEY"] = gateway.key
    # 临时服务由 serve 管理，没有桌面子进程句柄。就绪检查实际访问本次环回网关。
    with patch.object(stack, "_alive", return_value=True):
        assert await asyncio.to_thread(stack._probe, "gateway", port)
    assert stack.expected == FORMAL
    formal = {item["name"] for item in await get(http, "/api/gateway/tools")}
    assert formal == {item["name"] for item in await gateway.list_tools()} == FORMAL
    qa = await discover(gateway.url.removesuffix("/mcp") + "/qa/mcp", headers=gateway.headers())
    assert {item.name for item in qa} == expected
    status = await get(http, "/api/gateway/status?builtin=1")
    items = {t["name"]: t for s in status["services"] for t in s["tools"]}
    assert set(items) == FORMAL | {HISTORY, SCENARIO}
    assert {k for k, t in items.items() if t.get("scope") == "qa"} == {HISTORY, SCENARIO}
    assert {k for k, t in items.items() if t["available"]} == FORMAL | expected
    return {"启动预期": sorted(stack.expected), "正式工具": sorted(formal), "问答工具": sorted(expected),
            "未接入": {k: t["reason"] for k, t in items.items() if not t["available"]}}


async def authorize(http, allowed, disabled=None):
    status = await get(http, "/api/gateway/status")
    change = {"revision": status["revision"], "services": {
        s["name"]: {"enabled": s["name"] != disabled, "timeout": s["timeout"],
                    "allowed": [t["name"] for t in s["tools"] if t["name"] in allowed]}
        for s in status["services"]}}
    updated = (await http.put("/api/gateway/config", json=change)).raise_for_status().json()
    assert {t["name"] for s in updated["services"] for t in s["tools"] if t["allowed"]} == allowed
    assert all(s["enabled"] == (s["name"] != disabled) for s in updated["services"])


async def preview(http):
    before = await get(http, "/api/tasks")
    with (patch.object(GatewayClient, "call") as normal, patch.object(GatewayClient, "call_qa") as qa,
          patch.object(web_tasks, "freeze_simulation") as freeze):
        calls = executor.generate_plan.call_count, executor.generate_report_text.call_count, models._complete.call_count
        risk = (await http.post("/api/desk/preview", json=BOOK)).raise_for_status().json()["risk"]
        assert risk["alert_level"] == 3 and round(risk["portfolio"]["scenario_pnl"], 2) == -285583.5
        assert before == await get(http, "/api/tasks")
        assert not (normal.called or qa.called or freeze.called)
        assert calls == (executor.generate_plan.call_count, executor.generate_report_text.call_count,
                         models._complete.call_count)
    return {"综合等级": risk["alert_level"], "模拟损益": round(risk["portfolio"]["scenario_pnl"], 2),
            "新增任务、冻结、模型和网关调用": 0}


async def submit(http, evidence, label, active=False):
    skills = await get(http, "/api/skills")
    assert {s["id"] for s in skills} == ORIGINAL and len(skills) == 6
    assert all(set(s["tools"]) <= FORMAL for s in skills)
    res = await http.post("/api/tasks", json=CHOICE | {"workbench": BOOK},
                          headers={"X-Report-QA": "start"} if active else {})
    assert res.status_code == 202, res.status_code
    response = res.json()
    assert set(response) == ({"trace_id", "qa_session"} if active else {"trace_id"})
    trace = response["trace_id"]
    url = "/api/tasks/" + trace
    async with asyncio.timeout(90):
        assert "event: done" in (await http.get(url + "/events")).text
    task = await get(http, url)
    timeline = await get(http, url + "/timeline")
    assert task["status"] == "completed", (task["status"], timeline[-1]["summary"])
    steps = [e["tool"] for e in timeline if e["event_type"] == "step" and e["status"] == "ok"]
    assert [step["tool"] for step in task["plan"]] == steps == [MARKET, RISK, REPORT]
    doc = task["result"]["report"]
    assert doc["alert_level"] == 3 and round(doc["portfolio"]["scenario_pnl"], 2) == -285583.5
    assert set(doc["analysis"]["skill_versions"]) == set(doc["analysis"]["skills"]) <= ORIGINAL
    evidence[label] = {"任务": trace, "快照": doc["data_id"], "规则": doc["rule_version"],
                       "状态": task["status"], "综合等级": doc["alert_level"], "成功调用": steps,
                       "技能": doc["analysis"]["skill_versions"], "下载": await downloads(http, trace)}
    return trace, response.get("qa_session")


async def downloads(http, trace):
    url = "/api/tasks/" + trace
    doc = (await get(http, url))["result"]["report"]
    files = {}
    for ext, mime in (("json", "application/json"), ("md", "text/markdown")):
        name = "report." + ext
        result = (await http.get(url + "/" + name)).raise_for_status()
        assert result.headers["content-type"].startswith(mime)
        assert result.content == (report_directory(trace) / name).read_bytes()
        assert QUESTION not in result.text and TRIAL not in result.text
        if ext == "json":
            assert result.content == canonical(doc)
        else:
            assert result.text.replace("\r\n", "\n") == as_markdown(doc)
        files[name] = sha256(result.content).hexdigest()
    return files


def seed_legacy(store, trace):
    """从临时模拟任务构造 reading-v1 兼容样本，不读取用户任何历史文件。"""
    old = "web-" + uuid4().hex
    task = store.get_task(trace)
    doc = task["result"]["report"]
    doc["trace_id"] = task["result"]["risk"]["trace_id"] = old
    doc["reading"] = {"version": "reading-v1", "generation": "local", "summary": "旧版模拟摘要",
                      "sections": [{"id": k, "title": v, "text": "旧版文字 " + k} for k, v in V1_TITLES.items()],
                      "fallback_reason": "旧版回落原因", "fallback_sections": ["cases"]}
    path = archive_report(doc)
    store.start_task(old, task["inputs"], task["model"])
    store.finish_task(old, "completed", report_path=path, result=task["result"])
    return old


def formal_state():
    """纳入空白任务、全部事件和正式文件。内容相同时仍核对最后修改时间。"""
    state = {}
    with app.state.traces.connect() as db:
        for table in ("tasks", "trace_events"):
            rows = [tuple(row) for row in db.execute(f"SELECT * FROM {table} ORDER BY 1")]
            state[table] = [len(rows), sha256(canonical(rows)).hexdigest()]
    root = app.state.traces.path.parent
    for name in ("market", "assessments", "reports"):
        files = {p.relative_to(root).as_posix(): [p.stat().st_mtime_ns, sha256(p.read_bytes()).hexdigest()]
                 for p in (root / name).rglob("*") if p.is_file()}
        state[name] = [len(files), sha256(canonical(files)).hexdigest()]
    return state


async def ask(http, trace, session, question, error=""):
    before = formal_state()
    with ExitStack() as stack:
        writers = [stack.enter_context(patch.object(TraceStore, method, side_effect=AssertionError(method)))
                   for method in ("start_task", "queue_task", "save_plan", "event", "finish_task")]
        writers.append(stack.enter_context(patch("riskapp.integrations.mcp.gateway.invoke", side_effect=AssertionError("正式工具"))))
        result = await http.post(f"/api/report-qa/{trace}/ask", headers=LOCAL | {"X-QA-Session": session},
                                 json={"request_id": str(uuid4()), "question": question})
        for writer in writers:
            writer.assert_not_called()
    assert before == formal_state()
    row = result.raise_for_status().json()["rows"][-1]
    assert row["question"] == question
    if error:
        assert row["status"] == "failed" and error in row["detail"] and not row["answer"], row
    else:
        assert row["status"] == "answered" and row["answer"], row
    return row | {"正式工具与任务写入次数": 0, "前后相同的数量及SHA256": before}


async def exercise(http, config, output):
    original = config.read_bytes()
    output["正式技能"] = {s["id"]: s["version"] for s in await get(http, "/api/skills")}
    output["问答技能"] = {}
    for name, tools in QA.items():
        spec = _skill(name)
        assert spec.tools == tools
        output["问答技能"][name] = {"版本": spec.version, "工具": spec.tools}
    output["旧配置"] = await check_directory(http, config, set())
    output["本地试算"] = await preview(http)
    tasks = output["正式任务"] = {}
    first, _ = await submit(http, tasks, "旧调用无问答头")
    store = app.state.traces
    legacy = seed_legacy(store, first)
    old = await downloads(http, legacy)
    assert not app.state.report_qa.store.path.exists()
    trace, session = await submit(http, tasks, "旧权限新会话", True)
    before = store.get_task(trace), store.events(trace)
    output["旧权限报告解释"] = await ask(http, trace, session, QUESTION)
    output["旧权限试算拒绝"] = await ask(http, trace, session, TRIAL, "未授权")
    assert config.read_bytes() == original
    output["旧配置"]["启动及问答未改写配置"] = True

    output["逐项授权"] = {}
    for enabled in ({HISTORY, SCENARIO}, {HISTORY}, {SCENARIO}):
        await authorize(http, FORMAL | enabled)
        label = "、".join(sorted(enabled))
        output["逐项授权"][label] = await check_directory(http, config, enabled)
        if len(enabled) == 1:
            await submit(http, tasks, "仅授权问答工具 " + label)
    output["已授权试算"] = await ask(http, trace, session, TRIAL)
    assert "-142,791.75" in output["已授权试算"]["answer"]
    await authorize(http, FORMAL | {HISTORY, SCENARIO})

    failures = output["单项技能损坏"] = {}
    for name in QA:
        with damaged(name):
            await submit(http, tasks, "损坏 " + name)
            calls = models._complete.call_count
            if name == "historical_statistics":
                # 独立模拟市场不允许历史统计。用最小真实日字段单独验证历史技能加载失败的处理分支。
                question = "过去一年 RR25 预警有几天？"
                stub = {"source": "real", "as_of": "2026-11-30"}
                demands = {}
                plans = qa_analysis.candidates(question, "", [], stub, demands=demands)
                reply = await qa_analysis.analyze({}, stub, CHOICE, None, question, "", [], plans, demands, new_usage())
                assert "历史统计规则暂不可用" in reply["detail"] and not reply["usage"]["events"]
                failures[name] = {"范围": "历史统计加载分支，最小字段样本", "问题": question, "提示": reply["detail"]}
            elif name == "scenario_analysis":
                failures[name] = await ask(http, trace, session, TRIAL, "情景试算规则暂不可用")
            else:
                failures[name] = await ask(http, trace, session, QUESTION, "暂时无法读取")
            assert models._complete.call_count == calls

    # 旧服务目录只公布原四工具。保持六项授权不变，另验正式评估未发现时的拦截。
    async def missing(*args, **kwargs):
        return [tool for tool in await discover(*args, **kwargs) if tool.name not in unavailable]

    async def blocked(reason):
        snapshot = await get(http, "/api/tasks"), executor.generate_plan.call_count
        with patch.object(web_tasks, "freeze_simulation") as freeze:
            result = await http.post("/api/tasks", json=CHOICE | {"workbench": BOOK})
            assert result.status_code == 503 and RISK in result.text and reason in result.text
            freeze.assert_not_called()
        assert snapshot == (await get(http, "/api/tasks"), executor.generate_plan.call_count)
        return {"HTTP": result.status_code, "提示": result.json()["detail"], "新增任务、冻结、规划": 0}

    with patch("riskapp.integrations.mcp.gateway.discover", side_effect=missing):
        unavailable = {"history_stats", "scenario_compare"}
        await GatewayClient().check()
        output["旧服务发现模拟"] = await check_directory(http, config, set())
        await submit(http, tasks, "已授权但旧服务不发布问答工具")
        unavailable = {"assess_market"}
        await GatewayClient().check()
        output["正式评估未发现"] = await blocked("不可用")
    await GatewayClient().check()
    await authorize(http, (FORMAL - {RISK}) | {SCENARIO})
    output["正式评估撤权但试算仍获授权"] = await blocked("未授权")
    output["正式评估撤权后本地试算"] = await preview(http)
    await authorize(http, FORMAL | {SCENARIO}, disabled="risk")
    output["停用整个Risk服务"] = await blocked("已停用")
    await authorize(http, FORMAL)
    output["恢复原权限"] = await check_directory(http, config, set())
    await submit(http, tasks, "恢复原权限")

    with closing(sqlite3.connect((config.parent / "qa_audit.sqlite3").as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        events = db.execute("SELECT request_id, trace_id, tool, status FROM qa_tool_events ORDER BY event_id")
        output["独立问答网关审计"] = [dict(e) for e in events]
    assert [(e["trace_id"], e["tool"], e["status"]) for e in output["独立问答网关审计"]] == [
        (trace, SCENARIO, "denied"), (trace, SCENARIO, "ok")]
    history = await get(http, f"/api/report-qa/{trace}", headers=LOCAL)
    assert len(history["rows"]) == 5 and not history["active"]
    # 重建网页生命周期，不保留任何页内凭据。读取旧问答也不应再检查模型或工具。
    async with web_tasks.lifespan(app):
        with (patch.object(models, "_selection", side_effect=AssertionError("回放不查账户")),
              patch.object(GatewayClient, "call_qa") as qa, patch.object(GatewayClient, "call") as normal):
            assert before == (app.state.traces.get_task(trace), app.state.traces.events(trace))
            assert await get(http, f"/api/report-qa/{trace}", headers=LOCAL) == history
            assert not (await get(http, f"/api/report-qa/{legacy}", headers=LOCAL))["rows"]
            assert old == await downloads(http, legacy)
            for task in tasks.values():
                assert task["下载"] == await downloads(http, task["任务"])
            assert not qa.called and not normal.called
    output["重开后回放"] = {"旧格式构造样本": legacy, "reading-v1下载": old, "已存问答条数": len(history["rows"]),
                         "问答任务及其全部正式事件相同": True, "双格式逐字节相同的报告数": len(tasks) + 1}


async def main():
    if not __debug__:
        raise RuntimeError("请不要使用 -O 关闭核对断言")
    out = next(p for i in range(1, 10000) if not (p := ROOT / f"var/checks/qa_compatibility_v{i}").exists())
    out.mkdir(parents=True)
    print(out, flush=True)
    sources = [*(ROOT / "riskapp").rglob("*.py"), *(ROOT / "skills").glob("*/*/SKILL.md"),
               ROOT / "run_stack.py", ROOT / "tools/support/mcp_server.py", ROOT / "tools/support/agent_fakes.py"]
    digests = {p.relative_to(ROOT).as_posix(): sha256(p.read_bytes()).hexdigest() for p in sorted(sources)}
    evidence = {"用例": "Q14", "软件版本": app.version, "Python": platform.python_version(),
                "系统": platform.system(), "开始": datetime.now().astimezone().isoformat(),
                "命令": r".venv\Scripts\python.exe -B -m tools.validation.check_qa_compatibility",
                "输入": BOOK, "模型替身": CHOICE, "脚本SHA256": sha256(Path(__file__).read_bytes()).hexdigest(),
                "代码和技能清单SHA256": sha256(canonical(digests)).hexdigest(), "文件SHA256": digests,
                "原预期": "六项正式技能与三项问答技能分开。旧权限不扩张，问答缺项不阻塞正式分析，"
                         "正式评估缺失在冻结前拦截。预设 S02 重度 P02 为 3 级，模拟损益 -285583.50 元。",
                "范围": "临时数据和配置、真实环回 MCP、进程内 ASGI、固定离线模型。未启动桌面或浏览器。"}
    try:
        with TemporaryDirectory() as tmp:
            async with isolated(Path(tmp)) as (http, config):
                await exercise(http, config, evidence)
        evidence["结果"] = "隔离自测通过"
    except Exception as exc:
        evidence["结果"] = "未完成：" + type(exc).__name__
        raise
    finally:
        evidence["结束"] = datetime.now().astimezone().isoformat()
        (out / "实测.json").write_text(json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf8")
    print("Q14 隔离兼容性自测通过", flush=True)


if __name__ == "__main__":
    asyncio.run(main())
