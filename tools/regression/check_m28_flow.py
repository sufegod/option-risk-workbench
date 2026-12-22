"""M28 业务链路隔离复演。模型响应受控，真实本机网关、四项服务、行情副本及临时任务库。"""

import asyncio
import json
import os
import secrets
import shutil
import subprocess
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

import uvicorn
import yaml
from fastapi.testclient import TestClient
from mcp import types
from mcp.server import Server

from riskapp.agent import executor
from riskapp.integrations.models import storage as model_store
from riskapp.integrations.models import client as models
from riskapp.runtime.workbench import tasks as web_tasks
from riskapp.app import app
from riskapp.analysis.cases.index import real_refs
from riskapp.agent.executor import MARKET, RISK, CASE, REPORT
from riskapp.integrations.mcp.client import GatewayClient
from riskapp.integrations.mcp.transport import mcp_app
from riskapp.reports.archive import CASE_NAMES, as_markdown
from run_stack import LocalStack
from tools.regression.check_m15_reports import offline_plan
from tools.regression.check_t03 import free_ports

ROOT = Path(__file__).resolve().parents[2]
TOOLS = [MARKET, RISK, CASE, REPORT]
EXTERNAL = "ext_sample__search_cases"
DESCRIPTION = "外部检索示例，仅用于核验授权后的目录隔离"


@contextmanager
def external_service(port):
    """免认证本机服务，故意与内置 Case 使用相同的工具原名。"""
    service = Server("external-sample")
    seen = {"工具发现次数": 0, "业务调用次数": 0}

    @service.list_tools()
    async def list_tools():
        seen["工具发现次数"] += 1
        return [types.Tool(name="search_cases", description=DESCRIPTION, inputSchema={"type": "object"})]

    @service.call_tool()
    async def call(name, arguments):
        seen["业务调用次数"] += 1
        raise AssertionError("外部工具不应进入金融业务任务")

    server = uvicorn.Server(uvicorn.Config(mcp_app(service), host="127.0.0.1", port=port, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        for _ in range(100):
            if server.started:
                break
            time.sleep(0.1)
        assert server.started
        yield seen
        assert thread.is_alive() and seen["工具发现次数"] > 0 and seen["业务调用次数"] == 0
    finally:
        server.should_exit = True
        thread.join(timeout=10)


def replay(client, stack, ports, plans, entered, release, evidence):
    remove = None

    def status():
        response = client.get("/api/gateway/status")
        assert response.status_code == 200, response.text[:200]
        return response.json()

    def proposal():
        snap = status()
        rows = {s["name"]: {"enabled": s["enabled"], "timeout": s["timeout"],
                            "allowed": [t["name"] for t in s["tools"] if t["allowed"]]}
                for s in snap["services"]}
        for row in snap["services"]:
            if row["external"]:
                rows[row["name"]].update(url=row["url"], label=row["label"], auth=row["auth"])
        return {"revision": snap["revision"], "services": rows}

    def config(name, **settings):
        body = proposal()
        body["services"][name].update(settings)
        result = client.put("/api/gateway/config", json=body)
        assert result.status_code == 200, result.text[:200]

    def check_case():
        check = client.post("/api/gateway/check", json={"name": "case"})
        assert check.status_code == 200, check.text[:200]
        return next(row for row in check.json()["services"] if row["name"] == "case")

    def busy():
        nonlocal remove
        try:
            assert entered.wait(15), "受控规划阶段未到达"
            original, remove, revoke = proposal(), proposal(), proposal()
            del remove["services"]["ext_sample"]
            revoke["services"]["case"]["allowed"] = []
            results = {k: client.request(verb, "/api/gateway/" + path, json=body).status_code
                       for k, verb, path, body in (
                           ("删除已登记外部服务", "PUT", "config", remove), ("撤权", "PUT", "config", revoke),
                           ("发现", "POST", "probe", {}), ("检查", "POST", "check", {"name": "case"}),
                           ("刷新", "POST", "refresh", {}))}
            assert set(results.values()) == {409}, results
            assert proposal() == original
            evidence["任务期间配置保护"] = results
        finally:
            release.set()

    refs = real_refs()

    def inputs(date):
        if date is None:
            return {"provider": "kimi", "workbench": {"market": "simulated", "scenario": "S02",
                                                      "strength": "strong", "portfolio": "P02"}}
        return {"provider": "kimi", "data_id": refs[date], "workbench": {"market": "real", "portfolio": "P02"}}

    def run(name, case, date="2024-08-06", *, busy_check=False, late=False):
        print(name, flush=True)
        post = client.post("/api/tasks", json=inputs(date))
        assert post.status_code == 202, post.text[:200]
        url = "/api/tasks/" + post.json()["trace_id"]
        if busy_check:
            busy()
        assert "event: done" in client.get(url + "/events").text
        task = client.get(url).json()
        timeline = client.get(url + "/timeline").json()
        partial = case in {"disabled", "unauthorized", "unavailable"}
        assert task["status"] == ("partial" if partial else "completed"), (task["status"], timeline[-2:])
        doc = client.get(url + "/report.json").json()
        md = client.get(url + "/report.md").content.decode().replace("\r\n", "\n")
        assert doc == task["result"]["report"] and md == as_markdown(doc)
        assert doc["case"]["status"] == case, doc["case"]
        excerpt = {"matched": "| 事件区间 | 代表日 | 预警指标 |", "not_requested": "模拟市场不检索真实历史案例。"}.get(
            case, CASE_NAMES[case])
        assert excerpt in md, excerpt
        grade = doc["alert_level"]
        assert grade == task["result"]["risk"]["alert_level"]
        if date:
            assert grade == (3 if date == "2024-08-06" else 0)
        plan = [item["tool"] for item in task["plan"]]
        assert plan == plans[-1] == (TOOLS if case == "matched" or late else [MARKET, RISK, REPORT]), plan
        actual = [e["tool"] for e in timeline if e["event_type"] == "step" and e["status"] == "ok"]
        assert actual == (TOOLS if case == "matched" else [MARKET, RISK, REPORT]), actual
        evidence["任务"][name] = dict(来源=date or "模拟市场S02", 任务=task["status"], 分级=grade,
                                    目录及规划=plan, 成功调用=actual, 案例=case, 报告摘录=excerpt,
                                    双格式与任务一致=True, 快照=doc["data_id"])
        return url, doc

    def browse_cases(state):
        browse = client.get("/api/desk/cases?start=2024-08-06&end=2024-08-06")
        assert browse.status_code == 200 and browse.json()["total"] == 1, browse.text[:150]
        evidence[state + "时本地手动案例数"] = browse.json()["total"]

    external = next(s for s in status()["services"] if s["name"] == "ext_sample")
    assert external["status"] == "online" and external["auth"] == "none"
    tool = next(t for t in external["tools"] if t["name"] == EXTERNAL)
    assert tool["allowed"] and tool["available"] and not tool["integrated"]
    aliases = sorted(t["name"] for t in asyncio.run(GatewayClient().list_tools()))
    assert aliases == sorted([*TOOLS, EXTERNAL]), aliases
    ref_url, ref_doc = run("正常", "matched", busy_check=True)
    evidence["已授权外部工具隔离"] = dict(认证=external["auth"], 连接=external["status"],
                                        网关工具=aliases, 模型可见目录及规划=plans[0], 已接入分析=tool["integrated"])
    # 复用完全相同的合法删除请求，确认锁只在任务执行期间生效。
    assert remove is not None
    removed = client.put("/api/gateway/config", json=remove)
    assert removed.status_code == 200 and "ext_sample" not in proposal()["services"]
    evidence["任务结束后相同删除请求"] = removed.status_code
    config("case", enabled=False)
    assert proposal()["services"]["case"]["allowed"] == [CASE]
    run("主动停用", "disabled")
    run("停用但无预警", "no_alert", "2025-11-28")
    run("停用且模拟市场", "not_requested", None)
    browse_cases("停用")
    config("case", enabled=True)
    run("恢复服务", "matched")
    config("case", allowed=[])
    run("撤销授权", "unauthorized")
    browse_cases("撤权")
    config("case", allowed=[CASE])
    run("恢复授权", "matched")

    # 仅结束本次临时栈创建的 Case 子进程，复演发现成功后、实际调用前服务离线。
    stack.children["case"].terminate()
    stack.children["case"].wait(10)
    run("目录可用后实际掉线", "unavailable", late=True)
    check_case()
    run("已检查离线", "unavailable")
    browse_cases("离线")
    stack.launch("case", "-m", "riskapp.integrations.mcp.services", "case", "--port", str(ports[2]))
    stack.ready("case", ports[2])
    check_case()
    run("重连", "matched")

    for name, tool in (("market", MARKET), ("risk", RISK), ("report", REPORT)):
        config(name, **({"enabled": False} if name == "risk" else {"allowed": []}))
        before = client.get("/api/tasks").json(), len(plans)
        blocked = client.post("/api/tasks", json=inputs("2024-08-06"))
        assert blocked.status_code == 503 and tool in blocked.text, blocked.text[:250]
        assert before == (client.get("/api/tasks").json(), len(plans))
        evidence["任务前拦截"][name] = dict(状态码=blocked.status_code, 详情=blocked.json()["detail"], 新增任务及规划=0)
        config(name, enabled=True, allowed=[tool])
    assert client.get(ref_url + "/report.json").json() == ref_doc
    evidence["原报告未变"] = True


def main():
    out = next(p for n in range(1, 10000) if not (p := ROOT / f"var/checks/m28-flow-v{n}").exists())
    out.mkdir(parents=True)
    print(out, flush=True)
    env = {k: v for k, v in os.environ.items() if not k.endswith(("_KEY", "_TOKEN", "_PROXY"))
           and not k.startswith(("RISK", "OPENAI_", "GATEWAY_"))}
    ports = free_ports(6)
    assert not set(ports).intersection({8765, 8770, 8771, 8772, 8773, 8774})
    entered, release = threading.Event(), threading.Event()
    plans = []
    evidence = {"条件": "隔离本地网关、四项业务服务，快照副本，规划和解读为受控离线响应", "任务": {}, "任务前拦截": {}}

    async def planned(provider, *, model, reasoning_effort, **kw):
        assert EXTERNAL not in str(kw) and DESCRIPTION not in str(kw)
        plans.append(list(kw["required_tools"]))
        assert plans[-1] == [t["name"] for t in kw["catalog"]]
        if len(plans) == 1:
            entered.set()
            assert await asyncio.to_thread(release.wait, 20)
        return await offline_plan(provider, **kw)

    async def narrate(*args, **kwargs):
        return SimpleNamespace(text="{}", total_tokens=0, latency_ms=0, model="离线受控输出")

    choice = {"model": "fixture", "reasoning_effort": "default"}
    names = {"provider_name": "离线", "model_name": "受控"}
    with TemporaryDirectory() as tmp:
        work = Path(tmp)
        cfg = {"services": {t.split("__")[0]: {"url": f"http://127.0.0.1:{port}/mcp", "timeout": 30}
                            for t, port in zip(TOOLS, ports)}, "allowlist": TOOLS}
        path = work / "gateway.yaml"
        path.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf8")
        (work / "local").mkdir()
        external = {"ext_sample": {"label": "隔离测试服务", "url": f"http://127.0.0.1:{ports[5]}/mcp",
                                  "timeout": 5.0, "enabled": True, "auth": "none", "allowed": [EXTERNAL]}}
        (work / "local/gateway.yaml.external.json").write_text(json.dumps(external), encoding="utf8")
        (work / "market/index").mkdir(parents=True)
        for index in (ROOT / "var/market/index").glob("mkt-real-*.json"):
            shutil.copyfile(index, work / "market/index" / index.name)
            shutil.copyfile(index.parent.parent / index.name, work / "market" / index.name)
        shutil.copytree(ROOT / "var/study_v5", work / "study_v5")
        env.update(RISKAPP_DATA_DIR=tmp, RISK_DB_PATH=str(work / "tasks.sqlite3"), PYTHONDONTWRITEBYTECODE="1",
                   OPENAI_AGENTS_DISABLE_TRACING="1", GATEWAY_API_KEY=secrets.token_urlsafe(32),
                   RISK_SERVICE_KEY=secrets.token_urlsafe(32), GATEWAY_URL=f"http://127.0.0.1:{ports[4]}/mcp")
        with (patch.dict(os.environ, env, clear=True),
              patch.object(web_tasks, "provider_status", return_value={"configured": True}),
              patch.object(web_tasks, "resolve_selection", return_value=choice),
              patch.object(models, "resolve_selection", return_value=choice),
              patch.object(models, "selection_names", return_value=names),
              patch.object(model_store, "remember"),
              patch.object(executor, "generate_plan", planned),
              patch.object(executor, "generate_report_text", narrate),
              external_service(ports[5]) as seen,
              LocalStack(path, ports[4], None, log=subprocess.DEVNULL) as stack,
              TestClient(app, base_url="http://127.0.0.1", headers={"X-Workbench-Action": "manage"}) as client):
            replay(client, stack, ports, plans, entered, release, evidence)
        evidence["已授权外部工具隔离"].update(seen)
    (out / "实测.json").write_text(json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf8")
    print("M28 业务链路复演通过", out, flush=True)


if __name__ == "__main__":
    main()
