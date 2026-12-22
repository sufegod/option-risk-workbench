"""M17 独立网页回归。临时配置、内存模拟行情、Edge 与真实本机管理接口，厂商 HTTP 均在传输层返回样例。"""

if not __package__:
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import asyncio
import json
import os
import secrets
import socket
import subprocess
import sys
import threading
import time
from collections import Counter
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
ADMIN = "/api/model-admin/"
NEON = "gemini-4-neon"
HYDROGEN = "gemini-4-hydrogen"
GOOGLE = "generativelanguage.googleapis.com"
ALIAS = "答辩专用 Gemini"
BOUNDARIES = "--boundaries" in sys.argv
busy_seen = threading.Event()


def write(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def presets():
    """仅复原需要验证的型号、档位和顺序，不读取本机配置。"""
    def block(name, models, levels, default):
        return {"name": name, "default": models[0][0],
                "models": [{"id": mid, "name": label, "efforts": levels.split(), "default_effort": default}
                           for mid, label in models]}

    return {
        "deepseek": block("DeepSeek", [("deepseek-flash", "V4.1 Flash"), ("deepseek-v4-pro", "V4 Pro")],
                          "none low high max", "high"),
        "kimi": block("Kimi", [("kimi-k3.1-pro", "K3.1 Pro"), ("kimi-k3.1-pro-highspeed", "K3.1 Pro Highspeed"),
                               ("kimi-k3", "K3")], "low high max", "max"),
        "gpt": block("GPT", [("gpt-4.1-mini", "GPT-4.1 mini")], "default", "default"),
    }


def intercepted(keys, calls):
    import httpx

    async def transport(_this, request):
        assert request.url.host == GOOGLE, "已拦截非预期调用"
        key = request.headers.get("x-goog-api-key") or request.headers["authorization"].removeprefix("Bearer ")
        tag = next((k for k, v in keys.items() if v == key), None)
        assert tag is not None, "传输层仅接受本轮临时凭据"
        if request.method == "GET":
            assert request.url.path == "/v1beta/models"
            calls.append([tag, "目录"])
            if tag == "无效":
                return httpx.Response(401, json={"error": {"message": "模拟无效"}})
            return httpx.Response(200, json={"models": [
                {"name": "models/" + mid, "inputTokenLimit": 8192} for mid in (HYDROGEN, NEON)]})
        assert request.method == "POST" and request.url.path == "/v1beta/openai/chat/completions"
        body = json.loads(request.content)
        if BOUNDARIES and "max_tokens" not in body:
            assert tag == "初始" and body["model"] == NEON
            calls.append([tag, "正式 _complete 模拟 HTTP 401", NEON])
            return httpx.Response(401, json={"error": {"message": "模拟失效"}})
        sample = json.loads(body["messages"][-1]["content"])
        assert tag != "无效" and body["model"] in (NEON, HYDROGEN) and "max_tokens" in body
        if "必要工具" in sample:
            calls.append([tag, "规划测试", body["model"]])
            answer = {"steps": [{"tool": "market__get_iv_surface", "arguments": {}, "run_if": "always"},
                                {"tool": "risk__assess_market", "arguments": {"mode": "comprehensive"},
                                 "run_if": "always"}]}
        else:
            assert sample["格式"] == "reading-v1"
            calls.append([tag, "报告测试", body["model"]])
            answer = {"summary": "模拟市场综合预警为2级。", "market": "认沽翼隐含波动率相对上升。",
                      "portfolio": "近月认沽空头承压。"}
        return httpx.Response(200, json={"id": "fixture", "model": body["model"], "created": 1,
                               "object": "chat.completion", "choices": [{"index": 0, "finish_reason": "stop",
                               "message": {"role": "assistant", "content": json.dumps(answer)}}]})

    return transport


async def complete_fixture(*, store, trace_id, provider, **inputs):
    """本回归只验证接纳任务后的偏好和历史，入队后不触发任何金融服务。"""
    assert inputs["source"] == "simulated"
    store.start_task(trace_id, {**inputs, "provider": provider}, provider)
    if BOUNDARIES:
        from riskapp.integrations.models import client as models
        for _ in range(600):
            if busy_seen.is_set():
                break
            await asyncio.sleep(.05)
        assert busy_seen.is_set()
        try:
            await models._complete(provider, "模拟任务", {"问题": "模拟"}, planning=True, model=inputs["model"])
        except models.ModelAccessError as exc:
            assert exc.status_code == 401 and "鉴权失败" in str(exc)
            store.finish_task(trace_id, "failed", result={"error": str(exc)})
            return
        raise AssertionError("应拦截失效凭据")
    store.finish_task(trace_id, "completed", result={"provider": provider, "model": inputs["model"]})


def run():
    import httpx
    import uvicorn

    qa = os.environ.get("QA_PYTHON") or Path(os.environ["TEMP"]) / "option-risk-qa/Scripts/python.exe"
    label = "m17-boundaries" if BOUNDARIES else "m17-ui"
    out = next(p for n in range(1, 1000) if not (p := ROOT / f"var/checks/{label}-v{n}").exists())
    out.mkdir(parents=True)
    print(out, flush=True)
    def source_hashes():
        files = ("app.py", "integrations/models/client.py", "integrations/models/management.py", "integrations/models/settings.py", "integrations/models/storage.py", "runtime/workbench/tasks.py",
                 "static/core/app.js", "static/management/models.js", "static/index.html", "static/management/management.css")
        return {f: sha256((ROOT / "riskapp" / f).read_bytes()).hexdigest() for f in files}

    sources = source_hashes()
    keys = {k: "AIza" + secrets.token_hex(18) for k in ("初始", "无效", "新建", "导入后绑定")}
    legacy = {"DEEPSEEK_API_KEY": secrets.token_hex(22), "KIMI_API_KEY": secrets.token_hex(22)}
    calls = []

    connect = socket.socket.connect

    def deny(_sock, address):
        if address[0] == "127.0.0.1" and address[1] > 49151:
            return connect(_sock, address)  # Windows 事件循环本机唤醒套接字
        raise AssertionError("验收服务器禁止主动联网")

    safe = {k: v for k, v in os.environ.items()
            if not k.endswith(("_KEY", "_TOKEN", "_PROXY")) and not k.startswith(("RISK", "OPENAI_", "GATEWAY_"))}
    with TemporaryDirectory() as tmp, socket.socket() as sock:
        base = Path(tmp)
        state = base / "model_access.json"
        template = base / "models.yaml"
        write(template, presets())  # JSON 也是有效的 YAML。
        safe.update(RISKAPP_DATA_DIR=tmp, RISK_DB_PATH=str(base / "tasks.sqlite3"),
                    OPENAI_AGENTS_DISABLE_TRACING="1", PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1")
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        assert port not in {8765, 8770, 8771, 8772, 8773, 8774}
        with patch.dict(os.environ, safe, clear=True):
            from riskapp.integrations.models import client as models
            with (patch.object(models, "ACCESS_FILE", state),
                  patch.object(models, "CONFIG_FILE", template),
                  patch.object(models, "dotenv_values", return_value=legacy),
                  patch.object(httpx.AsyncHTTPTransport, "handle_async_request", intercepted(keys, calls)),
                  patch.object(socket.socket, "connect", deny)):
                from riskapp.integrations.models import storage as model_store
                from riskapp.runtime.workbench import tasks as web_tasks
                from riskapp.app import app

                if BOUNDARIES:
                    @app.middleware("http")
                    async def observe(request, call_next):
                        response = await call_next(request)
                        if request.url.path == ADMIN + "manage" and response.status_code == 409:
                            busy_seen.set()
                        return response

                assert model_store.directory() == base / "local"
                model_store.migrate()
                assert (base / "local" / "models_state.json").exists()
                server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
                th = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
                th.start()
                try:
                    for _ in range(300):
                        if server.started or not th.is_alive():
                            break
                        time.sleep(.1)
                    assert server.started
                    with patch.object(web_tasks, "execute_task", complete_fixture), \
                            patch.object(web_tasks, "check_analysis_tools"):
                        subprocess.run([str(qa), "-B", "-X", "utf8", str(Path(__file__).resolve()), "--browser",
                                        f"http://127.0.0.1:{port}", str(out), *(["--boundaries"] if BOUNDARIES else [])],
                                       check=True, cwd=ROOT,
                                       input=json.dumps(keys).encode(), timeout=240)
                finally:
                    server.should_exit = True
                    th.join(timeout=15)
                assert not th.is_alive()
                assert json.loads(template.read_bytes()) == presets()
                for path in [*(base / "local").rglob("*.json"), *out.glob("*.json")]:
                    data = path.read_bytes()
                    assert all(k.encode() not in data for k in [*keys.values(), *legacy.values()])
                if BOUNDARIES:
                    assert busy_seen.is_set() and len(calls) == 9
                    assert calls[5] == ["初始", "正式 _complete 模拟 HTTP 401", NEON]
                    assert sources == source_hashes()
                    write(out / "受控传输.json", {"调用顺序": calls, "版本摘要": sources})
                    print("通过，分析中 409、正式模拟 401、重绑恢复")
                    return
                assert ["无效", "目录"] in calls
                for tag, ids in [("初始", (NEON, HYDROGEN)), ("新建", (NEON, HYDROGEN)),
                                 ("导入后绑定", (NEON,))]:
                    for mid in ids:
                        assert [tag, "规划测试", mid] in calls and [tag, "报告测试", mid] in calls
                assert len(calls) == 14 and calls.count(["新建", "目录"]) == 1
                assert source_hashes() == sources, "联调期间源文件有修改，请用新版本复测"
                write(out / "受控传输.json", {"说明": "服务器禁止主动联网，厂商 HTTP 传输层使用样例，未发送真实请求。",
                                             "调用顺序": calls, "出厂预设保持原样": True, "未检出测试密钥明文": True,
                                             "版本摘要": sources})
                print("通过", len(calls), "次受控请求")


def browser(base, out, keys):
    from playwright.sync_api import expect, sync_playwright

    pages, errors, counts = {}, [], Counter()
    evidence = {"说明": "Edge 实际操作。真实管理接口、临时数据库与模拟市场。网关目录为空，验证模拟任务入队和历史回显，执行器使用替身。",
                "界面": pages, "接口": counts, "错误": errors}

    def intercept(route):
        req = route.request
        if req.url.startswith("blob:" + base + "/"):
            return route.continue_()
        if not req.url.startswith(base + "/"):
            errors.append("已阻止站外请求")
            return route.abort()
        path = req.url[len(base):].split("?")[0]
        if path == "/api/gateway/tools":
            return route.fulfill(json=[])
        if path.startswith(ADMIN):
            if req.method != "GET":
                assert req.headers.get("x-workbench-action") == "manage"
            counts[req.method + " " + path] += 1
            return route.continue_()
        if path.startswith("/api/tasks/") and req.method == "GET":
            return route.continue_()
        if path == "/api/tasks" and req.method == "POST":
            assert req.post_data_json["workbench"]["market"] == "simulated"
            counts["模拟任务"] += 1
            return route.continue_()
        if ((req.method == "GET" and (path in {"/", "/favicon.ico", "/api/tasks", "/api/samples", "/api/models",
                                                "/api/skills", "/api/desk/catalog"} or path.startswith("/static/")))
                or (req.method == "POST" and path == "/api/desk/preview"
                    and req.post_data_json["market"] == "simulated")):
            return route.continue_()
        errors.append("拒绝请求 " + req.method + " " + path)
        return route.abort()

    with sync_playwright() as pw:
        edge = pw.chromium.launch(channel="msedge", headless=True)
        evidence["Edge"] = edge.version
        page = edge.new_page(viewport={"width": 1366, "height": 900}, reduced_motion="reduce",
                             service_workers="block", accept_downloads=True)
        page.set_default_timeout(12000)
        page.on("pageerror", lambda exc: errors.append(str(exc)[:120]))
        page.route("**/*", intercept)
        find = page.locator

        def clean(text):
            assert "dpapi:" not in text.lower() and not any(key in text for key in keys.values())

        def get(path):
            response = page.request.get(base + path)
            assert response.ok, (path, response.status)
            clean(response.text())
            return response.json()

        def status():
            return get(ADMIN + "overview")

        def user(row, provider):
            return next(a for a in row["accounts"] if a["provider"] == provider)

        def snapshot(name, focus=None):
            clean(page.evaluate("JSON.stringify([localStorage, sessionStorage, document.body.innerText])"))
            dialog = find("#model-admin")
            expect(dialog).to_be_visible()
            for width in (1366, 320):
                page.set_viewport_size({"width": width, "height": 900})
                if focus is not None:
                    focus.evaluate("el => el.scrollIntoView({block:'center'})")
                data = dialog.evaluate("""el => {
                    const box = el.getBoundingClientRect(), body = el.querySelector('.management-body');
                    return {page: document.documentElement.scrollWidth, left: box.left, right: box.right,
                        dialog: el.scrollWidth - el.clientWidth, body: body ? body.scrollWidth - body.clientWidth : 0};
                }""")
                pages[f"{name}-{width}"] = data
                page.screenshot(path=out / f"{name}-{width}.png", animations="disabled")
                assert data["page"] <= width and data["left"] >= 0 and data["right"] <= width, data
                assert data["dialog"] <= 0 and data["body"] <= 0, data
            page.set_viewport_size({"width": 1366, "height": 900})

        def reload():
            page.goto(base + "/", wait_until="networkidle")
            expect(find("#preview-error")).to_contain_text("仍可使用模拟市场")
            expect(find("#start-task")).to_be_disabled()
            find('label:has(#source-simulated)').click()
            expect(find("#preview-error")).to_be_hidden()
            expect(find("#result")).to_have_attribute("data-ready", "false")
            expect(find("#features tr")).to_have_count(0)
            if not find("#provider").is_visible():
                find("#settings > summary").click()

        def action(el, path="manage", code=200):
            with page.expect_response(base + ADMIN + path) as response:
                el.click()
            answer = response.value
            assert answer.status == code, (path, answer.status)
            clean(answer.text())
            expect(find("#model-admin-close")).to_be_enabled()
            return answer.json()

        def open_admin():
            find("#open-model-admin").click()
            expect(find("#model-admin")).to_be_visible()
            expect(find("#installed-models")).to_contain_text("DeepSeek")
            expect(find("#model-source option")).to_have_count(6)

        def account(provider):
            return find(f'.installed-provider[data-provider="{provider}"]')

        def model(provider, mid):
            row = account(provider).locator(f'details.model-details[data-model="{mid}"]')
            if row.get_attribute("open") is None:
                row.locator("summary").first.click()
            return row

        def manage(provider, command, mid=None, value=None, path="manage", code=200):
            selector = f'[data-action="{command}"]'
            row = model(provider, mid) if mid else account(provider)
            if not mid and not row.locator(selector).is_visible():
                row.locator(".account-manage").click()
            row.locator(selector).click()
            expect(find("#model-action")).to_be_visible()
            if value is not None:
                find("#action-input").fill(value)
            return action(find("#action-confirm"), path, code)

        def sync(selected, update=False, retest=False):
            old_choice = (find("#provider").input_value(), find("#model").input_value())
            choices = find('#discovered-models input[type="checkbox"]')
            expect(choices).to_have_count(1 if retest else 2)
            if retest:
                expect(choices).to_be_checked()
                expect(choices).to_have_value(selected[0])
            else:
                for mid in (HYDROGEN, NEON):
                    find(f'#discovered-models input[value="{mid}"]').set_checked(mid in selected)
            expect(find("#sync-models")).to_be_disabled()
            expect(find("#selection-count")).to_contain_text(str(2 * len(selected)) + " 次生成请求")
            find("#test-models").click()
            expect(find('#discovered-models [data-state="passed"]')).to_have_count(len(selected), timeout=30000)
            if update:
                expect(find("#sync-models")).to_be_disabled()
                find("#confirm-updates").check()
            result = action(find("#sync-models"), "sync")
            expect(find("#use-synced")).to_be_visible()
            actual = (find("#provider").input_value(), find("#model").input_value())
            if update:
                assert old_choice == actual
            else:
                assert actual[0] == result["provider"] and actual[1] in selected
            return result["provider"]

        try:
            reload()
            initial = status()
            assert initial["managed"] and {a["kind"] for a in initial["accounts"]} == {"deepseek", "kimi"}
            assert sum(len(a["models"]) for a in initial["accounts"]) == 5
            expect(find("#provider")).to_have_value("deepseek")
            expect(find("#start-task")).to_be_enabled()
            open_admin()
            find("#model-key").fill(keys["初始"])
            expect(find("#connection-hint")).to_contain_text(GOOGLE)
            action(find("#discover-models"), "discover")
            gem = sync([NEON, HYDROGEN])
            expect(account(gem)).to_contain_text("Gemini")
            expect(find("#account-count")).to_contain_text("3 个账户 · 7 款模型")
            assert status()["preferences"]["fixed"] == initial["preferences"]["fixed"]
            assert len(get("/api/models")) == 3
            snapshot("01_三个模拟账户", account(gem))
            manage(gem, "rename", value=ALIAS)
            expect(account(gem)).to_contain_text(ALIAS)
            assert user(status(), gem)["name"] == ALIAS
            evidence["迁移与改名"] = "已迁入两家五款，未配置 GPT 隐藏。新增两款后共三家七款。改名后原账户 ID 不变。"

            row = model(gem, HYDROGEN)
            row.locator(".preferred-effort").select_option("low")
            action(row.locator('[data-action="set_effort"]'))
            row = model(gem, NEON)
            row.locator(".preferred-effort").select_option("xhigh")
            action(row.locator('[data-action="set_default"]'))
            preferred = status()["preferences"]
            assert preferred["mode"] == "fixed" and preferred["fixed"]["provider"] == gem
            assert preferred["fixed"]["model"] == NEON and preferred["fixed"]["reasoning_effort"] == "xhigh"
            reload()
            expect(find("#provider")).to_have_value(gem)
            expect(find("#model")).to_have_value(NEON)
            expect(find("#effort input:checked")).to_have_value("xhigh")
            evidence["固定默认"] = find("#selected-model").inner_text()
            if BOUNDARIES:
                with page.expect_response(lambda r: r.url == base + "/api/tasks" and r.request.method == "POST",
                                          timeout=60000) as task:
                    find("#start-task").click()
                assert task.value.status == 202
                open_admin()
                answer = manage(gem, "rename", value="不应生效的名称", code=409)
                expect(find("#model-feedback")).to_contain_text("正在运行分析")
                evidence["任务执行期间"] = [409, answer["detail"], find("#model-feedback").inner_text()]
                page.screenshot(path=out / "01_运行中禁止写入.png")
                find("#model-admin-close").click()
                expect(find("#task-status")).to_have_attribute("data-status", "failed")
                detail = get("/api/tasks/" + task.value.json()["trace_id"])
                assert "鉴权失败" in detail["result"]["error"]
                reload()
                expect(find("#model-message")).to_contain_text("鉴权失败")
                expect(find("#model-message")).to_contain_text("重新绑定")
                expect(find("#start-task")).to_be_disabled()
                expect(find("#provider")).to_have_value("")
                assert {x["provider"] for x in get("/api/models")} == {"deepseek", "kimi"}
                evidence["正式调用失败"] = [detail["result"]["error"], find("#model-message").inner_text(),
                                      "刷新后另两家仍可用，但账户未选，运行分析禁用"]
                page.screenshot(path=out / "02_鉴权失败不切换.png")
                open_admin()
                expect(account(gem)).to_contain_text(ALIAS)
                expect(account(gem)).to_contain_text("待绑定密钥")
                snapshot("03_等待重绑", account(gem))
                manage(gem, "replace_key", value=keys["新建"], path="discover")
                assert sync([NEON], update=True) == gem
                reload()
                expect(find("#provider")).to_have_value(gem)
                expect(find("#model")).to_have_value(NEON)
                expect(find("#start-task")).to_be_enabled()
                evidence["重绑恢复"] = find("#selected-model").inner_text()
                page.screenshot(path=out / "04_重绑恢复.png")
                assert not errors
                write(out / "网页.json", evidence)
                return
            find("#model").select_option(HYDROGEN)
            expect(find("#effort input:checked")).to_have_value("low")
            evidence["另一型号"] = find("#selected-model").inner_text()
            find("#model").select_option(NEON)
            expect(find("#effort input:checked")).to_have_value("xhigh")
            open_admin()
            find("#admin-tab-preferences").click()
            snapshot("02_固定偏好")
            find("#preference-mode").select_option("last")
            action(find("#save-preference"))
            assert status()["preferences"]["mode"] == "last"
            find("#model-admin-close").click()
            find("#model").select_option(HYDROGEN)
            with page.expect_response(lambda r: r.request.method == "POST" and r.url == base + "/api/tasks",
                                      timeout=60000) as queued:
                find("#start-task").click()
            assert queued.value.status == 202
            trace = queued.value.json()["trace_id"]
            expect(find("#task-status")).to_have_attribute("data-status", "completed")
            reload()
            expect(find("#model")).to_have_value(HYDROGEN)
            expect(find("#effort input:checked")).to_have_value("low")
            assert status()["preferences"]["last"]["model"] == HYDROGEN
            evidence["上次使用"] = find("#selected-model").inner_text()
            open_admin()
            find("#admin-tab-preferences").click()
            find("#preference-mode").select_option("fixed")
            action(find("#save-preference"))
            assert status()["preferences"]["mode"] == "fixed"
            find("#admin-tab-accounts").click()

            manage(gem, "enable_model", mid=NEON)
            assert NEON not in {m["id"] for a in get("/api/models") for m in a["models"]}
            assert not next(m for m in user(status(), gem)["models"] if m["id"] == NEON)["enabled"]
            expect(account(gem).locator(f'[data-model="{NEON}"] .model-status')).to_have_text("已停用")
            reload()
            expect(find("#start-task")).to_be_disabled()
            expect(find("#model-message")).to_be_visible()
            assert not (find("#provider").input_value() and find("#model").input_value())
            evidence["默认停用"] = find("#model-message").inner_text()
            page.screenshot(path=out / "03_不自动切换账户.png", animations="disabled")
            open_admin()
            manage(gem, "enable_model", mid=NEON)
            assert NEON in {m["id"] for a in get("/api/models") for m in a["models"]}
            for expected in (False, True):
                manage("kimi", "enable_account")
                expect(account("kimi")).to_be_visible()
                assert user(status(), "kimi")["enabled"] is expected
                assert ("kimi" in {a["provider"] for a in get("/api/models")}) is expected
            evidence["启停"] = "停用后管理页可见，工作台隐藏。重新启用后可选。已覆盖单项型号和整账户。"

            previous = status()
            manage(gem, "replace_key", value=keys["无效"], path="discover", code=502)
            if find("#model-action").is_visible():
                find("#action-cancel").click()
            assert status() == previous
            manage(gem, "replace_key", value=keys["新建"], path="discover")
            assert sync([NEON], update=True) == gem
            current = status()
            states = {m["id"]: m["state"] for m in user(current, gem)["models"]}
            assert states == {NEON: "ready", HYDROGEN: "stale"}
            assert {m["id"] for m in user({"accounts": get("/api/models")}, gem)["models"]} == {NEON}
            evidence["更换密钥"] = {"无效新密钥": "401 转为管理接口 502，原记录及版本不变", "仅重测一款": states}
            expect(account(gem)).to_contain_text(ALIAS)
            expect(account(gem).locator(f'[data-model="{HYDROGEN}"] .model-status')).to_have_text("待复测")
            snapshot("04_更换后只放行已复测型号", account(gem))
            action(model(gem, HYDROGEN).locator('[data-action="retest"]'), "discover")
            assert sync([HYDROGEN], update=True, retest=True) == gem
            assert all(m["state"] == "ready" for m in user(status(), gem)["models"])
            evidence["复测"] = "选中待复测的 Hydrogen，复用当前账户，仅测试这款。确认更新后两款均可用。"

            find("#admin-tab-transfer").click()
            with page.expect_download() as receipt:
                find("#export-models").click()
            data = receipt.value.path().read_bytes()
            raw = data.decode("utf-8-sig")
            clean(raw)
            assert ALIAS in json.dumps(json.loads(raw), ensure_ascii=False)
            for field in ("secret", "api_key", "credentials", "checks", "tested_at", "key_version", "binding"):
                assert f'"{field}"' not in raw
            before = status()
            find("#model-import-file").set_input_files(
                {"name": "模型配置.json", "mimeType": "application/json", "buffer": data})
            preview = action(find("#preview-import"), "import")
            assert len(preview["accounts"]) == 3 and status() == before
            snapshot("05_脱敏导入预览")
            action(find("#confirm-import"), "import")
            after = status()
            new = [r for r in after["accounts"] if r["provider"] not in {a["provider"] for a in before["accounts"]}]
            assert len(new) == 3 and all(not a["bound"] for a in new)
            assert all(m["state"] in {"unbound", "disabled"} for a in new for m in a["models"])
            assert {a["provider"] for a in get("/api/models")} == {"deepseek", "kimi", gem}
            evidence["导出导入"] = {"导出": "不含密钥、密文、测试记录和版本绑定", "预览未提交": True,
                                    "待绑定账户": len(new), "可用账户": len(get("/api/models"))}

            find("#admin-tab-accounts").click()
            imported = next(a["provider"] for a in new if a["kind"] == "gemini")
            expect(account(imported)).to_contain_text("待绑定")
            snapshot("06_导入后待绑定", account(imported))
            manage(imported, "replace_key", value=keys["新建"], path="discover", code=422)
            assert status() == after
            manage(imported, "replace_key", value=keys["导入后绑定"], path="discover")
            assert sync([NEON], update=True) == imported
            current = status()
            assert {m["id"]: m["state"] for m in user(current, imported)["models"]} == states
            assert all(m["state"] == "ready" for m in user(current, gem)["models"])
            assert current["preferences"] == before["preferences"]
            assert len(get("/api/models")) == 4
            evidence["重新绑定"] = "已绑定密钥被本地拒绝。新密钥仅复测 Neon，导入账户另一款未放行。原账户两款仍可用，偏好不变。"
            evidence["工作台联动"] = "新增时临时选中新型号；换密钥、复测、给导入账户绑定密钥均未改变当前选择。"
            manage(imported, "delete_account")
            assert len(get("/api/models")) == 3
            manage(gem, "remove_model", mid=HYDROGEN)
            assert {m["id"] for m in user(status(), gem)["models"]} == {NEON}
            manage(gem, "delete_account")
            assert gem not in {a["provider"] for a in status()["accounts"]}
            assert len(get("/api/models")) == 2
            reload()
            assert gem not in {a["provider"] for a in status()["accounts"]}
            evidence["移除"] = "移除一款不影响另一款，随后删除该测试账户，刷新后未重新出现。"
            history = find(f'#history [data-trace="{trace}"]')
            expect(history).to_contain_text(ALIAS)
            expect(history).to_contain_text(HYDROGEN)
            evidence["删除后历史展示"] = history.locator("small").first.text_content()
            assert not errors and len(get("/api/tasks")) == counts["模拟任务"] == 1
            write(out / "网页.json", evidence)
        except Exception:
            # 只记录无密钥的错误定位图。拒绝在输出中转录接口参数或配置全文。
            if not any(k in page.locator("body").inner_text() for k in keys.values()):
                page.screenshot(path=out / "失败定位.png", animations="disabled", mask=[find('input[type=password]')])
            raise
        finally:
            edge.close()


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("本工具需要启用断言")
    if sys.argv[1:2] == ["--browser"]:
        browser(sys.argv[2], Path(sys.argv[3]), json.loads(sys.stdin.buffer.read()))
    else:
        run()
