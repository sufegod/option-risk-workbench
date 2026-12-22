"""在独立端口和数据库上验收真实 MCP 发现、路由、鉴权和追踪。"""
import asyncio
import json
from datetime import date
from hashlib import sha256
from unittest.mock import patch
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

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from riskapp.integrations.mcp.contracts import ToolRequest
from riskapp.integrations.mcp.client import GatewayClient, discover, invoke
from riskapp.integrations.mcp.qa_tools import QA_TOOL_DETAILS
from riskapp.market.snapshots import save_snapshot
from riskapp.simulation.scenarios import simulated_day
from riskapp.integrations.mcp.types import GatewayError
from riskapp.runtime.records.tracing import TraceStore
from run_stack import LocalStack


def free_ports(count):
    with ExitStack() as sockets:
        held = [sockets.enter_context(socket.socket()) for _ in range(count)]
        for sock in held:
            sock.bind(("127.0.0.1", 0))
        return [sock.getsockname()[1] for sock in held]


def sample(dest):
    """仅在本轮证据目录创建模拟数据，避免改动原数据库和历史快照。"""
    import os
    with patch.dict(os.environ, RISKAPP_DATA_DIR=str(dest)):
        return save_snapshot(simulated_day(date(2026, 11, 13), .61, "left", history_ids=[]))


async def verified_call(client, url, headers, req):
    result = await client.call(req)
    direct = await invoke(url, req.tool.split("__")[1], req, headers=headers)
    assert direct == result and result.data_id == req.data_id
    def digest(response):
        payload = json.dumps(response.model_dump(mode="json"), sort_keys=True).encode()
        return sha256(payload).hexdigest()
    fields = {key: value == getattr(direct,key) for key, value in result}
    assert all(fields.values())
    return {"tool": req.tool, "summary": result.summary, "gateway_sha256": digest(result),
            "direct_sha256": digest(direct), "fields_equal": fields,
            "same_request": req.model_dump(mode="json")}


async def rejected(awaitable, reason):
    try:
        await awaitable
    except GatewayError as exc:
        assert reason in str(exc), str(exc)
        return str(exc)
    raise AssertionError("应被拒绝的工具调用成功")


class ObservedStack(LocalStack):
    """在同一个解释器启动入口前只记录环境项是否存在以及角色与 PID，不记录值。"""
    def launch(self, name, *args):
        code = (
            "import os,sys,runpy,json,pathlib; "
            "meta={'pid':os.getpid(),'has_service_key':'RISK_SERVICE_KEY' in os.environ,"
            "'has_gateway_key':'GATEWAY_API_KEY' in os.environ}; "
            f"pathlib.Path(os.environ['RISKAPP_DATA_DIR'], 'env-{name}.json').write_text(json.dumps(meta)); "
            "sys.argv=sys.argv[1:]; "
            "runpy.run_module(sys.argv.pop(1),run_name='__main__',alter_sys=True) "
            "if sys.argv[0]=='-m' else runpy.run_path(sys.argv[0],run_name='__main__')"
        )
        super().launch(name, "-c", code, *args)


class AliasFixture(LocalStack):
    """仅子测试进程将两种业务处理函数重命名为同一局部名，复用正式网关。"""
    def launch(self, name, *args):
        if name in ("market", "risk"):
            return super().launch(name, "tools/regression/check_t03.py", "--fixture", name, args[-1])
        super().launch(name, *args)


def fixture_main(name, port):
    import uvicorn
    from riskapp.integrations.mcp.services import build_service
    from riskapp.integrations.mcp.plugins import BUSINESS_TOOLS
    original = next(iter(BUSINESS_TOOLS[name].values()))
    BUSINESS_TOOLS[name] = {"sample": original}
    uvicorn.run(build_service(name), host="127.0.0.1", port=int(port), access_log=False)


async def alias_check(dest, template, data_id):
    """在独立目录、端口和独立进程验证 market__sample / risk__sample 的命名空间。"""
    config = {"services": {}, "allowlist": ["market__sample", "risk__sample"]}
    ports = free_ports(3)
    for name, port in zip(("market", "risk"), ports):
        config["services"][name] = {"url":f"http://127.0.0.1:{port}/mcp"}
    cfg = dest / "fixture.yaml"
    cfg.write_text(yaml.safe_dump(config), encoding="utf8")
    with (dest / "fixture.log").open("w", encoding="utf8") as log:
        stack = AliasFixture(cfg, ports[-1], None, db_path=dest / "fixture.sqlite3", log=log)
        stack.env["RISKAPP_DATA_DIR"] = str(dest)
        with stack:
            client = GatewayClient(url=stack.env["GATEWAY_URL"], key=stack.env["GATEWAY_API_KEY"])
            auth = {"Authorization": "Bearer " + stack.env["RISK_SERVICE_KEY"]}
            assert sorted(t["name"] for t in await client.list_tools()) == config["allowlist"]
            replies, pids = [], {}
            for name in config["allowlist"]:
                service = name.split("__")[0]
                url = config["services"][service]["url"]
                async with httpx.AsyncClient(trust_env=False) as http:
                    identity = (await http.get(url.replace("/mcp", "/internal/health"), headers=auth)).json()
                    assert identity["service"] == service
                    pids[service] = identity["pid"]
                req = template.model_copy(update={"trace_id":"fixture-"+uuid.uuid4().hex,
                                                   "tool":name,"data_id":data_id})
                replies.append(await verified_call(client, url, auth, req))
            assert len(set(pids.values())) == 2 and replies[0]["summary"] != replies[1]["summary"]
            return {"pids":pids, "calls":replies}


async def check():
    started = time.monotonic()
    trace_id = "t03-" + uuid.uuid4().hex
    dest = ROOT / "var" / "checks" / trace_id
    dest.mkdir(parents=True)
    config = yaml.safe_load((ROOT / "config/gateway.yaml").read_text(encoding="utf-8"))
    names = ["market", "risk", "case", "report"]
    ports = free_ports(6)
    gateway_port, web_port = ports[-2:]
    for name, port in zip(names, ports):
        config["services"][name]["url"] = f"http://127.0.0.1:{port}/mcp"
    formal = set(config["allowlist"]).difference(QA_TOOL_DETAILS)
    assert formal == {
        "market__get_iv_surface", "risk__assess_market", "case__search_cases", "report__save_report"}
    data_id = sample(dest)
    config_path = dest / "gateway.yaml"
    def save():
        config_path.write_text(yaml.safe_dump(config), encoding="utf-8")
    save()
    key = secrets.token_urlsafe(32)
    evidence = {"trace_id": trace_id, "sdk": version("mcp"), "source": "simulated",
                "config": config, "data_dir": dest.relative_to(ROOT).as_posix(),
                "commands": [".venv/Scripts/python.exe -X utf8 tools/regression/check_t03.py"]}
    store = TraceStore(dest / "tasks.sqlite3")
    store.start_task(trace_id, {"test": "T03", "source": "simulated"})
    with (dest / "stack.log").open("w", encoding="utf-8") as log, ExitStack() as scope:
        stack = ObservedStack(config_path, gateway_port, web_port, key=key, db_path=store.path, log=log)
        stack.env["RISKAPP_DATA_DIR"] = str(dest)
        stack.env["RISK_SERVICE_KEY"] = secrets.token_urlsafe(32)
        assert stack.env["RISK_SERVICE_KEY"] != key
        scope.enter_context(stack)
        ds = {name: process.pid for name, process in stack.children.items()}
        assert set(ds) == set(names) | {"gateway","web"} and len(set(ds.values())) == 6
        evidence["launcher_pids"] = ds
        env = {name:json.loads((dest/f"env-{name}.json").read_bytes()) for name in ds}
        assert all(item["has_service_key"] == (name != "web") and
                   item["has_gateway_key"] == (name in {"gateway","web"}) for name,item in env.items())
        evidence["processes"] = env
        url = f"http://127.0.0.1:{gateway_port}/mcp"
        client = GatewayClient(url=url, key=key)
        before = sorted(tool["name"] for tool in await client.list_tools())
        assert before == sorted(formal)
        evidence["startup_directory"] = before
        status = await client.refresh()
        assert all(item["status"] == "online" for item in status["services"].values())
        evidence["discovery"] = status
        backend_headers = {"Authorization": "Bearer " + stack.env["RISK_SERVICE_KEY"]}
        evidence["health"], evidence["removed"], evidence["allowed_calls"] = {}, {}, []
        req = ToolRequest(trace_id=trace_id, tool="market__get_iv_surface", as_of="2026-11-13",
                          source="simulated", data_id=data_id)
        async with httpx.AsyncClient(trust_env=False) as http:
            gw = url.removesuffix("/mcp")
            site = f"http://127.0.0.1:{web_port}"
            checks = {"web":(site,{}),"web_outer":(site,client.headers()),
                      "gateway":(gw,{}),"gateway_outer":(gw,client.headers()),
                      "gateway_inner":(gw,backend_headers)}
            codes = {name:(await http.get(base+"/internal/health",headers=h)).status_code
                     for name,(base,h) in checks.items()}
            assert codes == {"web":404,"web_outer":404,"gateway":401,"gateway_outer":404,"gateway_inner":401}
            evidence["no_forward"] = codes
            assert (await http.get(site+"/api/health")).status_code == 200
            for path in ("/api/gateway/tools", "/api/gateway/refresh"):
                reply = await (http.get(site+path) if path.endswith("tools") else http.post(site+path))
                content = reply.json()
                assert reply.status_code == 200
                listing = sorted(t["name"] for t in content) if isinstance(content,list) else content["tools"]
                assert listing == before
                evidence[path] = listing
            previous = config["services"]["market"]["url"]
            config["services"]["market"]["url"] = previous.replace("/mcp", "/internal/health")
            save()
            invalid = await http.post(gw+"/admin/refresh", headers=client.headers())
            assert invalid.status_code == 400
            assert sorted(t["name"] for t in await client.list_tools()) == before
            evidence["invalid_route"] = {"target":config["services"]["market"]["url"],"status":400,
                                         "detail":invalid.json(),"directory":before}
            config["services"]["market"]["url"] = previous
            save()
            for service in names:
                url = config["services"][service]["url"]
                path = url.replace("/mcp","/internal/health")
                auth = {"missing":{}, "wrong":{"Authorization":"Bearer invalid"},
                        "gateway_and_admin":client.headers()}
                codes = {name:(await http.get(path, headers=h)).status_code for name,h in auth.items()}
                assert set(codes.values()) == {401}
                reply = await http.get(path, headers=backend_headers)
                identity = reply.json()
                assert reply.status_code == 200 and identity["pid"] == env[service]["pid"]
                assert identity == {"status":"ok", "service":service, "pid":identity["pid"]}
                assert identity["pid"] > 0
                directory = [t.name for t in await discover(url, headers=backend_headers)]
                aliases = {service+"__"+n for n in directory}
                assert aliases.difference(QA_TOOL_DETAILS) == {n for n in before if n.startswith(service+"__")}
                evidence["health"][service] = {**identity, "rejected":codes,"tools":directory,
                                               "authorized":reply.status_code}
                old = req.model_copy(update={"tool":service+"__inspect_service", "data_id":None})
                evidence["removed"][service] = {
                    "gateway":await rejected(client.call(old), "白名单"),
                    "direct":await rejected(invoke(url, "inspect_service", old, headers=backend_headers), "未注册")}
        assert len({item["pid"] for item in evidence["health"].values()}) == 4
        for service in ("market", "risk"):
            name = next(n for n in before if n.startswith(service+"__"))
            req = req.model_copy(update={"tool":name})
            evidence["allowed_calls"].append(await verified_call(
                client, config["services"][service]["url"], backend_headers, req))
        url = client.url
        config["services"]["risk"]["enabled"] = False
        save()
        evidence["risk_disabled_before_checks"] = yaml.safe_load(config_path.read_bytes())["services"]["risk"]
        admin_url = f"http://127.0.0.1:{gateway_port}/admin/refresh"
        evidence["auth_checks"] = []
        async with httpx.AsyncClient(trust_env=False) as http:
            for endpoint, target in [("gateway", url), ("admin", admin_url),
                                     *((n, config["services"][n]["url"]) for n in names)]:
                other_credential = ("gateway_and_admin",key) if endpoint in names else (
                    "internal",stack.env["RISK_SERVICE_KEY"])
                for label, token in (("missing", None), ("wrong", "t03-invalid"), other_credential):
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
        other = [name for name in before if name != "risk__assess_market"]
        assert removed["services"]["risk"]["status"] == "disabled"
        assert sorted(set(removed["tools"]).difference(QA_TOOL_DETAILS)) == other
        assert sorted(tool["name"] for tool in await client.list_tools()) == other
        try:
            await client.call(req)
        except GatewayError as exc:
            assert "没有可用" in str(exc)
            evidence["disabled_call"] = str(exc)
        else:
            raise AssertionError("已禁用的路由仍被转发")
        config["services"]["risk"]["enabled"] = True
        save()
        async with httpx.AsyncClient(trust_env=False) as http:
            response = await http.post(admin_url, headers=client.headers())
            assert response.status_code == 200
            evidence["restore_http"] = response.status_code
            restored = response.json()
        assert sorted(set(restored["tools"]).difference(QA_TOOL_DETAILS)) == before
        assert sorted(tool["name"] for tool in await client.list_tools()) == before
        evidence["restored_call"] = await verified_call(
            client,config["services"]["risk"]["url"],backend_headers,req)
        evidence["disabled_then_restored"] = [removed, restored]
        store.finish_task(trace_id, "completed", elapsed_ms=round(1000 * (time.monotonic() - started)))
        events = store.events(trace_id)
        assert [(e["event_type"], e["status"]) for e in events] == [
            *([("tool","denied")] * 4), ("tool","ok"), ("tool","ok"), *([("auth","denied")] * 6),
            ("tool","failed"),("tool","ok")]
        evidence["tasks"] = store.get_task(trace_id)
        evidence["trace_events"] = events
    startup_log = (dest / "stack.log").read_text(encoding="utf-8")
    evidence["local_bindings"] = re.findall(r"Uvicorn running on (http://127\.0\.0\.1:\d+)", startup_log)
    assert set(evidence["local_bindings"]) == {f"http://127.0.0.1:{port}" for port in ports}
    uvicorn_pids = re.findall(r"Started server process \[(\d+)\]", startup_log)
    assert set(uvicorn_pids) == {str(item["pid"]) for item in env.values()}
    evidence["isolated_aliases"] = await alias_check(dest, req, data_id)
    evidence["uvicorn_pids"] = uvicorn_pids
    out = dest / "result.json"
    out.write_text(json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"通过：网关、四项服务及 Web；目录与刷新、独立诊断、同名隔离、实际转发、鉴权与双表追踪。\n{out}")


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "--fixture":
        fixture_main(*sys.argv[2:])
    else:
        asyncio.run(check())
