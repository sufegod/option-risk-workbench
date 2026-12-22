"""M01、M03、M05 真实 HTTP 边界检查。独立六进程复用只读行情，禁止启动模型任务。"""
import argparse
import hashlib
import inspect
import json
import os
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch

import httpx
import yaml
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from riskapp import app
from riskapp.market import coverage
from riskapp.runtime.workbench import tasks as web_tasks
from riskapp.integrations.mcp.client import GatewayClient
from riskapp.agent.skill_loader import TOOL_DETAILS, tool_directory
from run_stack import LocalStack
from tools.regression.check_t03 import free_ports


def dumps(data):
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))


def sentinel_test(work):
    """补充受控探针。注入原始目录私有键及未授权工具并确认均不会到达前端。"""
    sentinel = "m03-private-marker"
    tool = next(iter(TOOL_DETAILS))
    injected = [{"name": tool, "description": sentinel, "inputSchema": {"custom": sentinel}},
                {"name": sentinel, "secret": sentinel}]
    raw = {"tools": [tool, sentinel], "secret": sentinel, "services": {
        "market": {"status": "online", "error": sentinel}, "risk": {"status": sentinel},
        sentinel: {"status": "online"}}}
    with patch.dict(os.environ, RISK_DB_PATH=str(work / "probe.sqlite3")), \
            patch.object(GatewayClient, "list_tools", return_value=injected), \
            patch.object(GatewayClient, "refresh", return_value=raw), TestClient(app.app) as client:
        public = client.get("/api/gateway/tools").raise_for_status().json()
        refresh = client.post("/api/gateway/refresh").raise_for_status().json()
        assert sentinel not in dumps([public, refresh])
        assert [r["name"] for r in public] == refresh["tools"] == [tool]
        assert refresh["services"]["risk"]["status"] == "unavailable"
        with patch.object(GatewayClient, "refresh", side_effect=httpx.ConnectError(sentinel)):
            bad = client.post("/api/gateway/refresh")
            assert bad.status_code == 503 and sentinel not in bad.text
    # 明确将预热日模拟记录置入 manifest，核实候选列表同样过滤。
    (work / "scenarios_v4.json").write_text('{"normal":"fixture"}', encoding="utf-8")
    with patch.object(web_tasks, "data_root", return_value=work), \
            patch.object(web_tasks, "load_snapshot", return_value={"as_of":"2021-12-31"}), \
            patch.object(web_tasks, "list_snapshots", return_value=[]):
        assert web_tasks.samples() == []


def check(work):
    config = yaml.safe_load((ROOT / "config/gateway.yaml").read_bytes())
    ports = free_ports(6)
    for row, port in zip(config["services"].values(), ports):
        row["url"] = f"http://127.0.0.1:{port}/mcp"
    cfg = work / "gateway.yaml"
    cfg.write_text(yaml.safe_dump(config),encoding="utf-8")
    stack = LocalStack(cfg, ports[-2], ports[-1], db_path=work / "empty.sqlite3")
    stack.env["RISKAPP_DATA_DIR"] = str(ROOT / "var")
    base_url = f"http://127.0.0.1:{ports[-1]}"
    evidence = {}
    with (work / "stack.log").open("w",encoding="utf-8") as log, httpx.Client(
            base_url=base_url, timeout=45, trust_env=False) as http:
        stack.log = log
        with stack:
            pids = {role:p.pid for role,p in stack.children.items()}
            assert len(set(pids.values())) == 6
            evidence["processes"] = pids
            tools = http.get("/api/gateway/tools").raise_for_status()
            refresh = http.post("/api/gateway/refresh").raise_for_status()
            assert sorted(item["name"] for item in tools.json()) == refresh.json()["tools"] == sorted(TOOL_DETAILS)
            assert all(set(row) == {"name","title","service","description","inputs","outputs","features","skills"}
                       for row in tools.json())
            assert all(set(row) == {"status","tool_count"} and row["status"]=="online" and row["tool_count"] == 1
                       for row in refresh.json()["services"].values())
            for response in [tools, refresh]:
                key = f"{response.request.method} {response.url.path} {response.status_code}"
                evidence[key] = response.json()
            index = http.get("/api/snapshots").raise_for_status().json()
            warm = {r["data_id"] for r in index if r["source"] == "real" and r["as_of"] < coverage.FIRST}
            assert warm
            old_id = max(warm)
            old = http.get("/api/snapshots/"+old_id).raise_for_status().json()
            assert old["source"] == "real" and old["as_of"] < coverage.FIRST and old["data_id"] == old_id
            candidates = http.get("/api/samples").raise_for_status().json()
            dates = sorted({r["as_of"] for r in candidates})
            assert coverage.FIRST <= dates[0] and dates[-1] <= coverage.LAST
            overlap = warm.intersection(row["data_id"] for row in candidates)
            assert not overlap
            evidence["GET /api/samples 200"] = {
                "候选":len(candidates), "日期":[len(dates), dates[0], dates[-1]],
                "真实预热ID数":len(warm), "预热与候选交集":len(overlap),
                "回读原预热快照":[old["source"], old["as_of"], len(old["rows"]), old_id]}
            configured = {provider["provider"] for provider in http.get("/api/models").raise_for_status().json()}
            assert "deepseek" in configured and "gpt" not in configured
            visible = next(r["data_id"] for r in candidates if r["source"] == "real")
            requests = [
                ({"provider":"deepseek","data_id":old_id},422),
                ({"provider":"deepseek","data_id":visible,"reasoning_effort":"xhigh"},422),
                ({"provider":"gpt","data_id":visible},503)]
            evidence["POST /api/tasks"] = []
            for body, expected in requests:
                response = http.post("/api/tasks",json=body)
                assert response.status_code == expected
                evidence["POST /api/tasks"].append([body, response.status_code, response.json()])
            assert http.get("/api/tasks").raise_for_status().json() == []
            evidence["GET /api/tasks"] = []
    sentinel_test(work)
    return evidence


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    if args.output.exists():
        raise FileExistsError("补证文本已存在，请更换版本")
    files = [ROOT / "riskapp" / n for n in
             ("market/coverage.py","integrations/mcp/client.py","agent/skill_loader.py","app.py","runtime/workbench/tasks.py")] + [Path(__file__)]
    sha = {p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in files}
    with tempfile.TemporaryDirectory() as directory:
        result = check(Path(directory))
    assert all(hashlib.sha256(p.read_bytes()).hexdigest() == sha[p.name] for p in files)
    coverage_source = inspect.getsource(coverage)
    body = ("""M01/M03/M05 真实 HTTP 补证。项目根 .venv/Scripts/python.exe -X utf8 tools/regression/check_m_public.py var/checks/M01_M03_接口_v1.txt，复跑请用新版本名。独立随机端口的 LocalStack 六进程、临时空 SQLite，沿用真实行情。网关和 Web 走真实 HTTP；以下两条网关响应为完整正文；日期用 GET /api/snapshots 中 source=real 且 as_of<FIRST 的全部 ID 与 /api/samples 取交集，另按 ID 读取最晚一条预热快照，直传任务入口。三个负向请求均未创建任务。只读厂商配置状态，未请求云模型。
独立受控附测通过：向 GatewayClient 返回值注入未授权名称、说明、schema、error、额外服务，Web 两接口均不含哨兵字符串；模拟刷新失败 503 不泄露异常；在模拟清单注入 2021-12-31 记录也被过滤。
SHA256 """ + dumps(sha) + "\n" + "\n".join(k+" "+dumps(v) for k,v in result.items()) +
            "\ncoverage.py 边界\n" + coverage_source[coverage_source.index("FIRST, LAST"):coverage_source.index("FIELDS =")] +
            coverage_source[coverage_source.index("def study_days"):coverage_source.index("    saved =")] +
            "\n关键源码原文\n" + "\n".join(inspect.getsource(x) for x in (
                web_tasks.samples,web_tasks.create_task,GatewayClient.list_tools,GatewayClient.refresh,
                tool_directory,app.gateway_tools,app.refresh_gateway)))
    with args.output.open("x",encoding="utf8") as out:
        out.write(body)
    print("全部断言通过，补证字节数", args.output.stat().st_size)
