"""管理弹窗回归。隔离六进程和网关配置，浏览器拦截所有模型接口。"""
import json
import os
import secrets
import subprocess
import sys
from collections import Counter
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
GATEWAY = "/api/gateway/"
ADMIN = "/api/model-admin/"
SERVICES = {"market", "risk", "case", "report"}
CONNECTION = "研究组模型"
PROVIDER = "local_123456789abcdef0"
MODEL = "research/analysis-2026"
ENDPOINT = "https://models.example.invalid/v1"
DISCOVERY_ERROR = "鉴权或模型权限校验失败（HTTP 401）。"


def write_json(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def services(payload, offline=False):
    rows = {row["name"]: row for row in payload["services"]}
    assert set(rows) == SERVICES and payload["checked_at"]
    for name, row in rows.items():
        up = not (offline and name == "case")
        assert row["enabled"] and row["status"] == ("online" if up else "unavailable")
        assert len(row["tools"]) == 1
        tool, = row["tools"]
        assert tool["allowed"] and tool["available"] is up and tool["name"].startswith(name + "__")
    return rows


def browser_test(base, out, offline):
    from playwright.sync_api import expect, sync_playwright

    calls, errors = Counter(), []
    evidence = {"说明": "Edge 无头模式。模型目录、解析、测试及同步全部为浏览器受控响应，网关走本机真实 HTTP。",
                "请求": calls, "宽度": {}, "错误": errors}
    # 只在临时浏览器生成并使用，绝不提交给服务器，也不写入回执。
    dummy = secrets.token_hex(18)
    session = secrets.token_hex(24)
    catalog = [{"provider": "deepseek", "name": "DeepSeek", "configured": True, "model": "deepseek-flash",
                "models": [{"id": "deepseek-flash", "name": "V4.1 Flash", "efforts": ["high"],
                            "default_effort": "high"}]}]
    ids = (MODEL, "research/summary", "research/fast", "research/base", "research/lite", "research/long-context")
    candidates = [{"id": mid, "name": mid, "installed": False, "thinking": "unknown", "efforts": ["default"],
                   "default_effort": "default", "json_mode": "unknown", "source": "服务未声明能力", "status": "untested",
                   "latency_ms": None, "message": "尚未实测"} for mid in ids]

    def model_api(route, path):
        request = route.request
        assert request.method == "POST" and request.headers.get("x-workbench-action") == "manage"
        body = request.post_data_json
        if path == ADMIN + "discover":
            assert body == {"provider": "custom", "api_key": dummy, "endpoint": ENDPOINT, "name": CONNECTION}
            if calls["POST " + path] == 1:
                return route.fulfill(status=502, json={"detail": DISCOVERY_ERROR})
            return route.fulfill(json={"session_id": session, "expires_in": 900, "name": CONNECTION, "models": candidates,
                                       "auth": "accepted", "latency_ms": 72})
        assert body["session_id"] == session and dummy not in request.post_data
        if path == ADMIN + "discard":
            return route.fulfill(json={"ok": True})
        if path == ADMIN + "probe":
            assert body == {"session_id": session, "model": MODEL}
            return route.fulfill(json=dict(candidates[0], status="passed", latency_ms=123, json_mode="supported",
                                           message="已通过两项测试。", effort_status="default",
                                           checks={"planning": "passed", "report": "passed", "effort": "default"}))
        assert path == ADMIN + "sync" and body == {"session_id": session, "models": [MODEL]}
        assert calls["POST " + ADMIN + "probe"] == 1
        model = {k: candidates[0][k] for k in ("id", "name", "efforts", "default_effort")}
        catalog.append({"provider": PROVIDER, "name": CONNECTION, "configured": True, "model": MODEL, "models": [model]})
        return route.fulfill(json={"provider": PROVIDER, "name": CONNECTION, "added": [MODEL], "catalog": catalog})

    def intercept(route):
        request = route.request
        if not request.url.startswith(base + "/"):
            errors.append("已阻止站外请求")
            return route.abort()
        path = request.url[len(base):].split("?")[0]
        method = request.method
        calls[method + " " + path] += 1
        if path == "/api/models" and method == "GET":
            return route.fulfill(json=catalog)
        if path == ADMIN + "overview" and method == "GET":
            return route.fulfill(json={"managed": False, "accounts": [], "revision": "",
                                       "preferences": {"mode":"fixed", "fixed":None, "last":None},
                                       "selection":None, "warning":""})
        if path == ADMIN + "providers" and method == "GET":
            return route.continue_()
        if path.startswith(ADMIN):
            return model_api(route, path)
        if method == "GET" and (path in {"/", "/favicon.ico", "/api/tasks", "/api/samples", "/api/skills",
                                         "/api/desk/catalog", "/api/desk/cases", GATEWAY + "status", GATEWAY + "tools"}
                                or path.startswith(("/static/", "/api/snapshots/"))):
            return route.continue_()
        if (method, path) in {("POST", "/api/desk/preview"), ("POST", GATEWAY + "check"),
                              ("PUT", GATEWAY + "config")}:
            return route.continue_()
        errors.append("已阻止未授权请求")
        return route.abort()

    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="msedge", headless=True)
        evidence["Edge"] = browser.version
        page = browser.new_page(viewport={"width": 1366, "height": 850}, reduced_motion="reduce",
                                service_workers="block")
        page.set_default_timeout(15000)
        page.on("pageerror", lambda err: errors.append(str(err).replace(dummy, "***")))
        page.route("**/*", intercept)
        loc = page.locator

        def capture(name, dialog):
            for width in (1366, 320):
                page.set_viewport_size({"width": width, "height": 850})
                sizes = loc(dialog).evaluate("""el => {
                    const body = el.querySelector('.management-body'), box = el.getBoundingClientRect();
                    return {page: document.documentElement.scrollWidth, left: box.left, right: box.right,
                            dialog: el.scrollWidth - el.clientWidth, body: body.scrollWidth - body.clientWidth};
                }""")
                assert sizes["page"] <= width and sizes["left"] >= 0 and sizes["right"] <= width, sizes
                assert sizes["dialog"] <= 0 and sizes["body"] <= 0, sizes
                evidence["宽度"][f"{name}-{width}"] = sizes
                page.screenshot(path=str(out / f"{name}-{width}.png"), animations="disabled")
            page.set_viewport_size({"width": 1366, "height": 850})

        def models():
            loc("#open-model-admin").click()
            expect(loc("#model-admin")).to_be_visible()
            expect(loc("#model-source")).to_be_hidden()
            expect(loc("#model-source option")).to_have_count(6)
            assert set(loc("#model-source option").evaluate_all("a => a.map(o => o.value)")) == {
                "", "gpt", "deepseek", "kimi", "custom", "gemini"}
            expect(loc("#installed-models")).to_contain_text("DeepSeek")
            loc("#model-key").fill("AIza" + dummy)
            expect(loc("#connection-hint")).to_contain_text("generativelanguage.googleapis.com")
            expect(loc("#model-source")).to_be_hidden()
            loc("#model-key").fill("sk-" + dummy)
            expect(loc("#model-source")).to_be_visible()
            expect(loc("#discover-models")).to_be_disabled()
            assert calls["POST " + ADMIN + "discover"] == 0
            loc("#model-key").fill(dummy)
            loc("#model-source").select_option("custom")
            loc("#connection-name").fill(CONNECTION)
            loc("#model-endpoint").fill(ENDPOINT)
            assert loc("#model-key").get_attribute("type") == "password"
            capture("01_模型接入", "#model-admin")
            expect(loc("#connection-hint")).to_contain_text("models.example.invalid")
            loc("#discover-models").click()
            expect(loc("#model-feedback")).to_contain_text(DISCOVERY_ERROR)
            expect(loc("#model-selection")).to_be_hidden()
            assert dummy not in loc("#model-admin").inner_text()
            evidence["受控解析失败"] = loc("#model-feedback").inner_text()
            expect(loc("#connection-hint")).to_contain_text("models.example.invalid")
            loc("#discover-models").click()
            choices = loc('#discovered-models input[type="checkbox"]')
            expect(choices).to_have_count(len(ids))
            expect(loc("#model-key")).to_have_value("")
            loc("#model-filter").fill("analysis")
            expect(loc("#discovered-models input:visible")).to_have_count(1)
            loc("#model-filter").fill("")
            loc(f'#discovered-models input[value="{MODEL}"]').check()
            expect(loc("#sync-models")).to_be_disabled()
            expect(loc("#selection-count")).to_contain_text("2 次生成请求")
            evidence["选择一款"] = loc("#selection-count").inner_text()
            choices.nth(1).check()
            expect(loc("#selection-count")).to_contain_text("4 次生成请求")
            evidence["选择两款"] = loc("#selection-count").inner_text()
            choices.nth(1).uncheck()
            evidence["测试前费用提示"] = loc("#test-cost").inner_text()
            loc("#test-models").click()
            expect(loc("#sync-models")).to_be_enabled()
            expect(loc("#discovered-models")).to_contain_text("123")
            evidence["受控模型测试"] = loc("#discovered-models").inner_text()
            capture("02_模型测试", "#model-admin")
            loc("#discovered-models summary").first.click()
            expect(loc("#discovered-models .model-spec").first).to_contain_text("推理档位")
            capture("04_模型详情", "#model-admin")
            loc("#sync-models").click()
            expect(loc("#provider")).to_have_value(PROVIDER)
            expect(loc("#model")).to_have_value(MODEL)
            expect(loc("#model option")).to_have_count(1)
            loc("#use-synced").click()
            expect(loc("#model-admin")).to_be_hidden()
            expect(loc("#model")).to_be_visible()
            expect(loc("#selected-model")).to_contain_text(CONNECTION)
            assert calls["POST " + ADMIN + "sync"] == 1 and calls["POST " + ADMIN + "probe"] == 1
            assert dummy not in page.evaluate("JSON.stringify([localStorage, sessionStorage, document.body.innerText])")
            evidence["同步后分析设置"] = loc("#selected-model").inner_text()
            loc("#open-model-admin").click()
            expect(loc("#installed-models")).to_contain_text(MODEL)
            loc("#model-admin-close").click()

        def gateway():
            loc("#open-gateway-admin").click()
            expect(loc("#gateway-config")).to_be_visible()
            market = loc('#gateway-services input[name="market"]')
            expect(loc('#gateway-services input[type="number"]')).to_have_count(4)
            assert float(market.input_value()) == (19 if offline else 17)
            with page.expect_response(base + GATEWAY + "check") as checked:
                loc("#check-gateway").click()
            assert checked.value.status == 200
            services(checked.value.json(), offline)
            expect(loc("#check-gateway")).to_be_enabled()
            expect(loc("#gateway-state")).to_contain_text("网关已连接")
            expect(loc("#gateway-totals strong")).to_have_text(["4", "3", "3", "4", "3"] if offline else ["4"] * 5)
            service_to_open = "case" if offline else "market"
            loc(f'[data-service="{service_to_open}"] .gw-expand').click()
            expect(loc('#gateway-services [data-state="unavailable"]')).to_have_count(1 if offline else 0)
            if not offline:
                for invalid in ("0", "121"):
                    market.fill(invalid)
                    expect(loc("#save-gateway")).to_be_disabled()
                    expect(loc("#gateway-feedback")).to_contain_text("120")
                market.fill("22")
                loc("#reset-gateway").click()
                assert float(market.input_value()) == 17
                market.fill("19")
                with page.expect_response(base + GATEWAY + "config") as saved:
                    loc("#save-gateway").click()
                assert saved.value.status == 200 and services(saved.value.json())["market"]["timeout"] == 19
                expect(loc("#gateway-feedback")).to_contain_text("已保存")
                expect(loc("#save-gateway")).to_be_disabled()
            expect(loc("#tools [data-scope=analysis] details")).to_have_count(3 if offline else 4)
            evidence["网关界面"] = loc("#gateway-admin").inner_text()
            capture("04_案例服务离线" if offline else "03_网关配置", "#gateway-admin")
            loc("#gateway-admin-close").click()
            expect(loc("#gateway-admin")).to_be_hidden()

        try:
            page.goto(base, wait_until="networkidle", timeout=60000)
            expect(loc("#provider")).to_have_value("deepseek")
            if not offline:
                models()
            gateway()
            assert not errors and not calls["POST /api/tasks"]
            write_json(out / ("离线界面.json" if offline else "管理界面.json"), evidence)
        except Exception:
            page.screenshot(path=str(out / "失败定位.png"), animations="disabled")
            raise
        finally:
            browser.close()


def run():
    import httpx
    import yaml

    from run_stack import LocalStack
    from tools.regression.check_t03 import free_ports

    class IsolatedStack(LocalStack):
        def spawn(self, name, args, env):
            # 测试仅访问受控模型目录，不主动迁移或读取工作台的模型账户。
            if name == "web":
                args = ("-m", "uvicorn", "riskapp.app:app", "--host", "127.0.0.1", "--port", str(self.web_port))
            return super().spawn(name, args, env)

    qa = os.environ.get("QA_PYTHON") or Path(os.environ["TEMP"]) / "option-risk-qa/Scripts/python.exe"
    out = next(p for n in range(1, 1000) if not (p := ROOT / f"var/checks/management-v{n}").exists())
    out.mkdir(parents=True)
    print(out, flush=True)
    ports = free_ports(6)
    assert not set(ports).intersection({8765, 8770, 8771, 8772, 8773, 8774, 8785})
    base = f"http://127.0.0.1:{ports[5]}"
    browser = [str(qa), "-B", "-X", "utf8", str(Path(__file__).resolve()), "--browser", base, str(out)]
    cfg = yaml.safe_load((ROOT / "config/gateway.yaml").read_bytes())
    assert set(cfg["services"]) == SERVICES
    for port, service in zip(ports[:4], cfg["services"].values(), strict=True):
        service.update(url=f"http://127.0.0.1:{port}/mcp", enabled=True)
    cfg["services"]["market"]["timeout"] = 10
    gateway_key, service_key = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    evidence = {"端口": ports, "接口": [], "说明": "本轮临时网关配置和空任务库。仅停止本轮的 case 子进程。"}
    with TemporaryDirectory() as tmp, (out / "进程.log").open("w", encoding="utf-8") as log:
        path = Path(tmp) / "gateway.yaml"
        path.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")
        with patch.dict(os.environ, RISK_SERVICE_KEY=service_key):
            stack = IsolatedStack(path, ports[4], ports[5], key=gateway_key, db_path=Path(tmp) / "tasks.sqlite3", log=log)
        stack.env["PYTHONDONTWRITEBYTECODE"] = "1"
        for key in ("OPENAI_API_KEY", "DEEPSEEK_API_KEY", "KIMI_API_KEY", "MOONSHOT_API_KEY"):
            stack.env.pop(key, None)
        with stack, httpx.Client(base_url=base, timeout=45, trust_env=False) as http:
            assert set(stack.children) == SERVICES | {"gateway", "web"}

            def request(method, action, expected=200, data=None, manage=True):
                headers = {"Origin": base}
                if manage:
                    headers["X-Workbench-Action"] = "manage"
                response = http.request(method, GATEWAY + action, headers=headers, json=data)
                assert response.status_code == expected, (method, action, response.status_code)
                public = response.text + str(response.headers)
                assert not any(value in public for value in (gateway_key, service_key, "Bearer ", "GATEWAY_API_KEY",
                                                               "RISK_SERVICE_KEY", "Authorization"))
                evidence["接口"].append([method, action, expected])
                if expected == 200 and action != "tools":
                    assert "no-store" in response.headers["cache-control"]
                return response.json()

            def verify_disk(payload, market, offline=False):
                rows = services(payload, offline)
                assert payload["url"] == f"http://127.0.0.1:{ports[4]}/mcp"
                cfg["services"]["market"]["timeout"] = market
                raw = path.read_bytes()
                assert yaml.safe_load(raw) == cfg and payload["revision"] == sha256(raw).hexdigest()
                for name, s in cfg["services"].items():
                    assert rows[name]["url"] == s["url"] and rows[name]["timeout"] == s["timeout"]
                aliases = {tool["name"] for r in rows.values() for tool in r["tools"] if tool["available"]}
                assert {t["name"] for t in request("GET", "tools")} == aliases
                return sorted(aliases)

            initial = request("GET", "status")
            verify_disk(initial, 10)
            request("POST", "check", 403, manage=False)
            checked = request("POST", "check")
            assert checked["checked_at"] != initial["checked_at"]
            evidence["在线工具"] = verify_disk(checked, 10)
            timeouts = {name: row["timeout"] for name, row in services(checked).items()}
            original = path.read_bytes()
            update = {"revision": checked["revision"], "timeouts": timeouts}
            for invalid in (0, 121):
                timeouts["market"] = invalid
                request("PUT", "config", 422, update)
                assert path.read_bytes() == original
            timeouts["market"] = 17
            request("PUT", "config", 422, dict(update, key=gateway_key))
            request("PUT", "config", 403, update, manage=False)
            assert path.read_bytes() == original
            saved = request("PUT", "config", data=update)
            verify_disk(saved, 17)
            request("PUT", "config", 409, update)
            verify_disk(request("GET", "status"), 17)
            subprocess.run(browser, check=True, cwd=ROOT)
            verify_disk(request("GET", "status"), 19)
            assert all(p.poll() is None for p in stack.children.values())
            case = stack.children["case"]
            case.terminate()
            case.wait(timeout=10)
            offline = request("POST", "check")
            evidence["离线工具"] = verify_disk(offline, 19, offline=True)
            assert set(evidence["在线工具"]) - set(evidence["离线工具"]) == {"case__search_cases"}
            subprocess.run([*browser, "--offline"], check=True, cwd=ROOT)
            assert all(p.poll() is None for name, p in stack.children.items() if name != "case")
            evidence["超时秒数"] = {"拒绝": [0, 121], "初始": 10, "接口写入": 17, "浏览器写入": 19}
            evidence["脱敏"] = "已核对所有直接 HTTP 响应正文及响应头均不含两项临时凭据。"
    write_json(out / "网关实测.json", evidence)
    print("通过。超时保存 10 → 17 → 19 秒，可用工具 4 → 3。模型接口全程拦截。")


if __name__ == "__main__":
    if sys.argv[1:2] == ["--browser"]:
        browser_test(sys.argv[2], Path(sys.argv[3]), "--offline" in sys.argv[4:])
    else:
        run()
