"""M30 以临时配置和真实环回 MCP 验证目录、权限和执行通道互不混用。"""
import asyncio
import json
import os
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import httpx
import yaml

from riskapp.integrations.mcp.client import BUILTIN_TITLES, SERVICE_NAMES, discover
from riskapp.integrations.mcp.qa_tools import HISTORY, QA_TOOL_DETAILS
from riskapp.agent.skill_loader import NAMES, TOOL_DETAILS
from run_stack import LocalStack
from tools.regression.check_m28_flow import EXTERNAL, external_service
from tools.regression.check_m28_stack import _request
from tools.regression.check_t03 import free_ports

ROOT = Path(__file__).resolve().parents[2]


def replay(http, stack, seen):
    def get(url):
        return http.get(url).raise_for_status().json()

    log = []
    assert get("/openapi.json")["info"]["version"] == "0.19.0"
    assert get("/api/tasks") == []
    assert [r["id"] for r in get("/api/skills")] == list(NAMES)
    change = "/api/gateway/config"
    admin = "/api/gateway/status"
    update = _request(get(admin))
    update["services"]["ext_sample"] = {
        "enabled": True, "timeout": 10, "allowed": [EXTERNAL], "auth": "none",
        "url": seen["url"], "label": "隔离服务",
    }
    http.put(change, json=update).raise_for_status()

    def check(label, missing):
        allowed = set(BUILTIN_TITLES) - missing
        before = seen["工具发现次数"]
        skills = get("/api/skills?scope=all")
        tools = get("/api/gateway/tools?scope=all")
        assert not skills["warnings"] and not tools["warnings"]
        assert seen["工具发现次数"] == before
        assert len(skills["items"]) == 9
        assert {r["name"] for r in tools["items"]} == allowed
        assert {r["name"] for r in get("/api/gateway/tools")} == set(TOOL_DETAILS) - missing
        for t in tools["items"]:
            linked = [s for s in skills["items"] if t["name"] in s["tools"]]
            assert t["skills"] == [s["id"] for s in linked] and linked
            assert all(s["scope"] == t["scope"] for s in linked)
        assert "ext_sample" not in json.dumps(tools)
        assert {t["name"] for s in get(admin)["services"] for t in s["tools"] if t["available"]} == allowed | {EXTERNAL}

        def names(path):
            base = stack.env["GATEWAY_URL"].removesuffix("/mcp")
            headers = {"Authorization": "Bearer " + stack.env["GATEWAY_API_KEY"]}
            return {t.name for t in asyncio.run(discover(base + path, headers=headers))}

        regular, qa = names("/mcp"), names("/qa/mcp")
        assert regular == (set(TOOL_DETAILS) - missing) | {EXTERNAL}
        assert qa == set(QA_TOOL_DETAILS) - missing and regular.isdisjoint(qa)
        log.append({"阶段": label, "技能数": len(skills["items"]), "工具数": len(allowed),
                    "风险分析通道内置": sorted(regular - {EXTERNAL}), "问答通道": sorted(qa),
                    "外部工具已授权但未展示": True, "只读加载未重做发现": True})

    check("初始", set())
    altered = _request(get(admin))
    altered["services"]["case"]["allowed"].remove(HISTORY)
    http.put(change, json=altered).raise_for_status()
    check("撤销历史统计授权", {HISTORY})
    altered = _request(get(admin))
    altered["services"]["case"]["allowed"].append(HISTORY)
    altered["services"]["risk"]["enabled"] = False
    http.put(change, json=altered).raise_for_status()
    check("停用风险服务", {name for name in BUILTIN_TITLES if name.startswith("risk__")})
    altered = _request(get(admin))
    altered["services"]["risk"]["enabled"] = True
    http.put(change, json=altered).raise_for_status()
    assert set(http.post("/api/gateway/refresh").raise_for_status().json()["tools"]) == set(TOOL_DETAILS)
    check("恢复并刷新", set())
    assert get("/api/tasks") == [] and not seen["业务调用次数"]
    return {"核验": log, "新增分析任务": 0, "外部业务调用": seen["业务调用次数"]}


def main():
    ports = free_ports(7)
    assert not set(ports).intersection({8765, 8770, 8771, 8772, 8773, 8774})
    env = {k: v for k, v in os.environ.items() if not k.endswith(("_KEY", "_TOKEN", "_PROXY"))
           and not k.startswith(("RISK", "OPENAI_", "GATEWAY_"))}
    with TemporaryDirectory() as tmp:
        cfg = Path(tmp) / "gateway.yaml"
        services = {s: {"url": f"http://127.0.0.1:{p}/mcp", "timeout": 20} for s, p in zip(SERVICE_NAMES, ports)}
        cfg.write_text(yaml.safe_dump({"services": services, "allowlist": list(BUILTIN_TITLES)}), encoding="utf8")
        env.update(RISKAPP_DATA_DIR=tmp, RISKAPP_MARKET_SYNC="0", OPENAI_AGENTS_DISABLE_TRACING="1",
                   PYTHONDONTWRITEBYTECODE="1", RISK_DB_PATH=str(Path(tmp) / "tasks.sqlite3"))
        with (patch.dict(os.environ, env, clear=True), external_service(ports[6]) as seen,
              LocalStack(cfg, ports[4], ports[5], log=subprocess.DEVNULL) as stack,
              httpx.Client(base_url=f"http://127.0.0.1:{ports[5]}", trust_env=False, timeout=40,
                           headers={"X-Workbench-Action": "manage"}) as http):
            seen["url"] = f"http://127.0.0.1:{ports[6]}/mcp"
            result = replay(http, stack, seen)
    directory = ROOT / "var/checks"
    directory.mkdir(parents=True, exist_ok=True)
    out = next(p for n in range(1, 1000) if not (p := directory / f"M30_网关复演_v{n}.json").exists())
    with out.open("x", encoding="utf8") as stream:
        json.dump(result, stream, ensure_ascii=False, indent=2)
    print("M30 网关复演通过", out.name)


if __name__ == "__main__":
    main()
