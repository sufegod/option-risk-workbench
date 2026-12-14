"""在独立端口和数据库上验收真实 MCP 发现、路由、鉴权和追踪。"""
import asyncio
import json
import re
import secrets
import socket
import sys
import time
import uuid
from contextlib import ExitStack
from importlib.metadata import version
from pathlib import Path

import httpx
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from riskapp.contracts import ToolRequest
from riskapp.gateway_client import GatewayClient, invoke
from riskapp.gateway_types import GatewayError
from riskapp.tracing import TraceStore
from run_stack import LocalStack


def free_ports(count):
    with ExitStack() as sockets:
        held = [sockets.enter_context(socket.socket()) for _ in range(count)]
        for sock in held:
            sock.bind(("127.0.0.1", 0))
        return [sock.getsockname()[1] for sock in held]


async def check():
    started = time.monotonic()
    trace_id = "t03-" + uuid.uuid4().hex
    dest = ROOT / "var" / "checks" / trace_id
    dest.mkdir(parents=True)
    config = yaml.safe_load((ROOT / "config/gateway.yaml").read_text(encoding="utf-8"))
    names = ["market", "risk", "case", "report"]
    ports = free_ports(5)
    gateway_port = ports[-1]
    for name, port in zip(names, ports):
        config["services"][name]["url"] = f"http://127.0.0.1:{port}/mcp"
    config["allowlist"] = ["market__inspect_service", "risk__inspect_service"]
    config_path = dest / "gateway.yaml"
    def save():
        config_path.write_text(yaml.safe_dump(config), encoding="utf-8")
    save()
    key = secrets.token_urlsafe(32)
    evidence = {"trace_id": trace_id, "sdk": version("mcp"), "source": "simulated",
                "config": config, "commands": ["uv run --frozen python tools/check_t03.py"]}
    store = TraceStore(dest / "tasks.sqlite3")
    store.start_task(trace_id, {"test": "T03", "source": "simulated"})
    with (dest / "stack.log").open("w", encoding="utf-8") as log, LocalStack(
        config_path, gateway_port, None, key=key, db_path=store.path, log=log
    ) as stack:
        ds = {name: process.pid for name, process in stack.children.items()}
        assert set(ds) == set(names) | {"gateway"} and len(set(ds.values())) == 5
        evidence["processes"] = ds
        url = f"http://127.0.0.1:{gateway_port}/mcp"
        client = GatewayClient(url=url, key=key)
        before = sorted(tool["name"] for tool in await client.list_tools())
        assert before == sorted(config["allowlist"])
        evidence["startup_directory"] = before
        status = await client.refresh()
        assert all(item["status"] == "online" for item in status["services"].values())
        evidence["discovery"] = status
        outcomes, direct_results = [], []
        backend_headers = {"Authorization": "Bearer " + stack.env["RISK_SERVICE_KEY"]}
        for service in ("market", "risk"):
            req = ToolRequest(trace_id=trace_id, tool=service+"__inspect_service", as_of="2026-11-13",
                              source="simulated")
            result = await client.call(req)
            direct = await invoke(config["services"][service]["url"], "inspect_service", req,
                                  headers=backend_headers)
            assert result == direct and result.payload["service"] == service
            assert result.payload["local_tool"] == "inspect_service" and result.payload["pid"] > 0
            outcomes.append(result.model_dump(mode="json"))
            direct_results.append(direct.model_dump(mode="json"))
        assert outcomes[0]["payload"]["pid"] != outcomes[1]["payload"]["pid"]
        evidence["allowed_calls"] = outcomes
        evidence["direct_comparison"] = direct_results
        try:
            await client.call(req.model_copy(update={"tool": "case__inspect_service"}))
        except GatewayError as exc:
            assert "白名单" in str(exc)
            evidence["denied_tool"] = str(exc)
        else:
            raise AssertionError("白名单外工具未被拒绝")
        config["services"]["risk"]["enabled"] = False
        save()
        admin_url = f"http://127.0.0.1:{gateway_port}/admin/refresh"
        evidence["auth_checks"] = []
        async with httpx.AsyncClient(trust_env=False) as http:
            for endpoint, target in [("gateway", url), ("admin", admin_url),
                                     *((n, config["services"][n]["url"]) for n in names)]:
                for label, token in (("missing", None), ("wrong", "t03-invalid")):
                    headers = {"X-Trace-ID": trace_id}
                    if token is not None:
                        headers["Authorization"] = "Bearer " + token
                    response = await http.post(target, json={"jsonrpc":"2.0", "id":1, "method":"tools/list"},
                                               headers=headers)
                    assert response.status_code == 401 and response.json() == {"error": "invalid_service_key"}
                    evidence["auth_checks"].append({"endpoint": endpoint, "mode": label,
                                                    "status": response.status_code, "body": response.json()})
            # 已将新 YAML 写盘，未授权刷新后内存目录仍应含 risk。
            assert sorted(tool["name"] for tool in await client.list_tools()) == before
            evidence["directory_after_unauthorized_refresh"] = before
            accepted = await http.post(admin_url, headers=client.headers())
            assert accepted.status_code == 200
            evidence["authorized_refresh_http"] = accepted.status_code
            removed = accepted.json()
        assert removed["services"]["risk"]["status"] == "disabled" and removed["tools"] == [before[0]]
        assert sorted(tool["name"] for tool in await client.list_tools()) == [before[0]]
        try:
            await client.call(req)
        except GatewayError as exc:
            assert "没有可用" in str(exc)
            evidence["disabled_call"] = str(exc)
        else:
            raise AssertionError("已禁用的路由仍被转发")
        config["services"]["risk"]["enabled"] = True
        save()
        restored = await client.refresh()
        assert restored["tools"] == before
        evidence["disabled_then_restored"] = [removed, restored]
        store.finish_task(trace_id, "completed", elapsed_ms=round(1000 * (time.monotonic() - started)))
        events = store.events(trace_id)
        assert [(e["event_type"], e["status"]) for e in events] == [
            ("tool","ok"), ("tool","ok"), ("tool","denied"), *([("auth","denied")] * 4), ("tool","failed")]
        evidence["tasks"] = store.get_task(trace_id)
        evidence["trace_events"] = events
    startup_log = (dest / "stack.log").read_text(encoding="utf-8")
    evidence["local_bindings"] = re.findall(r"Uvicorn running on (http://127\.0\.0\.1:\d+)", startup_log)
    assert len(set(evidence["local_bindings"])) == 5
    uvicorn_pids = re.findall(r"Started server process \[(\d+)\]", startup_log)
    assert len(set(uvicorn_pids)) == 5
    assert all(str(item["payload"]["pid"]) in uvicorn_pids for item in outcomes)
    evidence["uvicorn_pids"] = uvicorn_pids
    out = dest / "result.json"
    out.write_text(json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"通过：真实进程 5，目录与刷新、两次跨服务转发、两类鉴权拒绝、SQLite 两表追踪。\n{out}")


if __name__ == "__main__":
    asyncio.run(check())
