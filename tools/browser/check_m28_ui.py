"""M28 管理界面回归。临时配置与凭据，真实网关、独立本机 MCP 服务及 Edge。"""

if not __package__:
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import hashlib
import json
import os
import secrets
import subprocess
import sys
import threading
import time
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
ADMIN = "/api/gateway/"


def save(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf8")


def browser(base, endpoint, out):
    from playwright.sync_api import expect, sync_playwright

    token = os.environ.pop("QA_EXTERNAL_TOKEN")
    facts = {"请求": [], "错误": [], "宽度": {}}

    def route(r):
        req = r.request
        if not req.url.startswith(base + "/"):
            facts["错误"].append("阻止非本轮工作台请求")
            return r.abort()
        path = req.url[len(base) :].split("?")[0]
        if path == "/api/models":
            return r.fulfill(json=[])
        if path == "/api/model-admin/overview":
            return r.fulfill(json={"managed": False, "accounts": [], "selection": None})
        if path.startswith(ADMIN):
            assert path.removeprefix(ADMIN) in (
                "probe",
                "check",
                "config",
                "tools",
                "status",
            )
            facts["请求"].append(req.method + " " + path)
            assert (
                req.method == "GET" or req.headers.get("x-workbench-action") == "manage"
            )
        elif req.method != "GET" or path.startswith("/api/model-admin/"):
            facts["错误"].append("阻止未授权提交")
            return r.abort()
        r.continue_()

    with sync_playwright() as pw:
        edge = pw.chromium.launch(channel="msedge", headless=True)
        page = edge.new_page(
            viewport={"width": 1366, "height": 900},
            service_workers="block",
            reduced_motion="reduce",
        )
        page.set_default_timeout(16000)
        page.route("**/*", route)
        page.on(
            "pageerror", lambda e: facts["错误"].append(str(e).replace(token, "***"))
        )
        facts["Edge"] = edge.version
        loc = page.locator

        def click_response(selector, path, expected=200):
            with page.expect_response(base + ADMIN + path) as event:
                loc(selector).click()
            res = event.value
            assert res.status == expected, (path, res.status)
            assert token not in res.text()
            if path == "config" and expected == 200:
                expect(loc("#gateway-feedback")).to_contain_text("已保存")
                expect(loc("#save-gateway")).to_be_disabled()
            return res.json()

        def totals(*numbers):
            expect(loc("#gateway-totals strong")).to_have_text(list(map(str, numbers)))

        def current_service(response):
            svc = next(s for s in response["services"] if s["name"] == "ext_research")
            assert "token" not in svc
            assert {t["name"] for t in svc["tools"] if t["allowed"]} == {
                "ext_research__search"
            }
            return {k: svc[k] for k in ("label", "timeout", "auth", "status", "url")}

        def edit_form():
            expect(loc("#external-token")).to_have_value("")
            return {
                "弹窗原文": loc("#gateway-editor").inner_text(),
                "名称": loc("#external-label").input_value(),
                "超时秒数": loc("#external-timeout").input_value(),
                "认证方式": loc("#external-auth").input_value(),
                "凭据输入框留空": True,
            }

        def capture(name, dialog="#gateway-admin", detail=None):
            for w in (1366, 768, 390, 320):
                page.set_viewport_size({"width": w, "height": 900})
                if detail:
                    loc(detail).evaluate('el => el.scrollIntoView({block:"nearest"})')
                    bottom = loc(dialog + " .gateway-footer").bounding_box()["y"]
                    info = loc(detail).bounding_box()
                    assert info["y"] + info["height"] <= bottom + 1
                sizes = loc(dialog).evaluate("""el => {
                    const r = el.getBoundingClientRect();
                    const body = el.querySelector(".management-body");
                    return [r.x, r.right, Math.max(
                        el.scrollWidth - el.clientWidth, body.scrollWidth - body.clientWidth
                    )];
                }""")
                assert sizes[0] >= 0 and sizes[1] <= w and sizes[2] <= 0, (w, sizes)
                facts["宽度"][f"{name}-{w}"] = sizes
                if w in (1366, 390):
                    page.screenshot(path=out / f"{name}_{w}.png")
            page.set_viewport_size({"width": 1366, "height": 900})

        try:
            page.goto(base, wait_until="networkidle")
            initial = click_response("#open-gateway-admin", "status")
            totals(4, 4, 4, 4, 4)
            assert len(initial["services"]) == 4
            expect(loc("#gateway-internal .gw-remove")).to_have_count(0)
            expect(loc("#gateway-external")).to_be_empty()
            overview = loc("#gateway-admin").inner_text()
            assert all(
                x in overview
                for x in ("网关已连接", "已授权工具", "内置服务", "外部服务")
            )
            expect(
                loc('#gateway-admin [role="tab"], #gateway-admin [role="tablist"]')
            ).to_have_count(0)
            expect(
                loc("#gateway-admin").get_by_text("工具权限", exact=True)
            ).to_have_count(4)
            expect(
                loc("#gateway-admin").get_by_text("工具权限", exact=True).first
            ).to_be_hidden()
            expect(
                loc("#gateway-admin .gw-detail").get_by_text("工具权限", exact=True)
            ).to_have_count(4)
            assert "工具权限" not in overview.splitlines()
            facts["概览页首原文"] = overview
            facts["独立权限页签"] = {"页签数": 0, "内置服务详情中的工具权限": 4}
            capture("概览")
            loc('[data-service="case"] .gw-expand').click()
            case = "#gw-detail-case .gateway-tool input"
            switch = '[data-service="case"] input[role="switch"]'
            loc(case).uncheck()
            expect(loc("#gateway-impact")).to_contain_text("仍会评级并生成报告")
            expect(loc("#gateway-add")).to_be_disabled()
            facts["禁权影响"] = loc("#gateway-impact").text_content()
            click_response("#save-gateway", "config")
            totals(4, 4, 4, 3, 3)
            expect(loc("#tools [data-scope=analysis] details")).to_have_count(3)
            expect(loc("#gw-detail-case")).to_contain_text("未授权")
            assert "已接入分析流程" in loc("#gw-detail-case").inner_text()
            loc(case).check()
            loc(switch).uncheck()
            click_response("#save-gateway", "config")
            totals(3, 3, 3, 4, 3)
            expect(loc(case)).to_be_checked()
            expect(loc('[data-check="case"]')).to_be_disabled()
            expect(loc("#tools [data-scope=analysis] details")).to_have_count(3)
            facts["停用保留授权"] = loc('[data-service="case"]').inner_text()
            capture("案例停用", detail="#gw-detail-case")
            loc(switch).check()
            click_response("#save-gateway", "config")
            totals(4, 4, 4, 4, 4)
            expect(loc("#tools [data-scope=analysis] details")).to_have_count(4)
            market = '[data-service="market"] [role="switch"]'
            case_timeout = '#gw-detail-case input[type="number"]'

            def drafts():
                return {
                    "案例超时秒数": loc(case_timeout).input_value(),
                    "案例授权": loc(case).is_checked(),
                    "市场接入": loc(market).is_checked(),
                }

            n_put = facts["请求"].count("PUT " + ADMIN + "config")
            before = drafts()
            assert before["案例授权"] and before["市场接入"]
            new_timeout = "23" if before["案例超时秒数"] != "23" else "24"
            loc(case_timeout).fill(new_timeout)
            loc(case).uncheck()
            loc(market).uncheck()
            draft = drafts()
            assert draft == {
                "案例超时秒数": new_timeout,
                "案例授权": False,
                "市场接入": False,
            }
            expect(loc("#save-gateway")).to_be_enabled()
            expect(loc("#gateway-impact")).to_contain_text("无法启动")
            facts["必需工具停用"] = loc("#gateway-impact").text_content()
            loc("#reset-gateway").click()
            assert drafts() == before
            expect(loc("#save-gateway")).to_be_disabled()
            expect(loc("#reset-gateway")).to_be_disabled()
            assert facts["请求"].count("PUT " + ADMIN + "config") == n_put
            facts["多项撤销"] = {
                "修改前": before,
                "修改中": draft,
                "撤销后": drafts(),
                "新增写入请求": 0,
            }
            loc('[data-service="case"] .gw-expand').click()
            loc("#gateway-add").click()
            loc("#external-label").fill("本机研究资料库")
            loc("#external-url").fill("https://example.invalid/mcp")
            loc("#external-probe").click()
            expect(loc("#external-feedback")).to_contain_text("127.0.0.1")
            assert not any("probe" in t for t in facts["请求"])
            loc("#external-url").fill(endpoint)
            loc("#external-name").fill("ext_research")
            loc("#external-auth").select_option("bearer")
            loc("#external-token").fill("incorrect")
            click_response("#external-probe", "probe", 422)
            expect(loc("#external-save")).to_be_disabled()
            facts["错误凭据"] = loc("#external-feedback").inner_text()
            loc("#external-token").fill(token)
            data = click_response("#external-probe", "probe")
            assert len(data["tools"]) == 2
            expect(loc("#external-tools input:checked")).to_have_count(0)
            loc('#external-tools [value="ext_research__search"]').check()
            facts["新服务"] = loc("#gateway-editor").inner_text()
            capture("发现与勾选", "#gateway-editor", "#external-discovery")
            add = click_response("#external-save", "config")
            totals(5, 5, 6, 5, 5)
            expect(loc("#external-token")).to_have_value("")
            external = "#gw-detail-ext_research"
            expect(loc(external)).to_be_visible()
            expect(loc(external)).to_contain_text("暂未接入分析流程")
            expect(loc("#tools [data-scope=analysis] details")).to_have_count(4)
            assert "ext_research" not in loc("#tools").text_content()
            facts["外部授权"] = loc(external).inner_text()
            assert "试调用" not in facts["外部授权"]
            saved = next(s for s in add["services"] if s["external"])
            assert {t["name"] for t in saved["tools"] if t["available"]} == {
                "ext_research__search"
            }
            capture("授权与可用性", detail=external)
            service_before = current_service(add)
            assert service_before == {
                "label": "本机研究资料库",
                "timeout": 10,
                "auth": "bearer",
                "status": "online",
                "url": endpoint,
            }
            loc(external + " .gw-settings button").first.click()
            original_form = edit_form()
            assert "留空沿用已保存的凭据" in original_form["弹窗原文"]
            assert original_form["名称"] == "本机研究资料库"
            assert original_form["超时秒数"] == "10"
            assert original_form["认证方式"] == "bearer"
            loc("#external-url").fill(endpoint + "/other")
            loc("#external-probe").click()
            expect(loc("#external-feedback")).to_contain_text("Token")
            loc("#external-url").fill(endpoint)
            loc("#external-label").fill("本机归档检索")
            loc("#external-timeout").fill("21")
            with page.expect_request(base + ADMIN + "probe") as probe:
                click_response("#external-probe", "probe")
            assert "token" not in probe.value.post_data_json
            expect(
                loc('#external-tools [value="ext_research__search"]')
            ).to_be_checked()
            changed_form = edit_form()
            assert changed_form["名称"] == "本机归档检索"
            assert changed_form["超时秒数"] == "21"
            assert changed_form["认证方式"] == "bearer"
            page.screenshot(path=out / "编辑服务_1366.png")
            with page.expect_request(base + ADMIN + "config") as save_req:
                updated = click_response("#external-save", "config")
            assert (
                "token" not in save_req.value.post_data_json["services"]["ext_research"]
            )
            target = {**service_before, "label": "本机归档检索", "timeout": 21}
            assert current_service(updated) == target
            feedback = loc("#gateway-feedback").inner_text()
            expect(loc("#gateway-external")).to_contain_text("本机归档检索")
            loc("#gateway-admin-close").click()
            reloaded = click_response("#open-gateway-admin", "status")
            after = current_service(reloaded)
            assert after == target and updated["revision"] == reloaded["revision"]
            loc('[data-service="ext_research"] .gw-expand').click()
            expect(loc(external + ' input[type="number"]')).to_have_value("21")
            expect(loc(external)).to_contain_text("独立 Bearer 认证")
            expect(loc(external + ' [value="ext_research__search"]')).to_be_checked()
            facts["同址编辑"] = {
                "原配置": service_before,
                "打开时": original_form,
                "确认保存前": changed_form,
                "检查与保存均未传入新凭据": True,
                "保存提示原文": feedback,
                "保存响应": current_service(updated),
                "关闭后重新打开读取的状态": after,
                "读回服务行原文": loc('[data-service="ext_research"]').inner_text(),
                "授权工具": "ext_research__search",
            }
            Path(os.environ["QA_DISCOVERY_EVENT"]).touch()
            result = click_response('[data-check="ext_research"]', "check")
            totals(5, 5, 7, 5, 5)
            assert {
                i["name"]: i["checked_at"] for i in add["services"] if not i["external"]
            } == {
                i["name"]: i["checked_at"]
                for i in result["services"]
                if not i["external"]
            }
            expect(
                loc(external + ' [value="ext_research__latest"]')
            ).not_to_be_checked()
            facts["单项重新发现"] = loc(external).inner_text()
            loc(external + " .gw-remove").click()
            facts["移除确认"] = loc("#gateway-confirm").inner_text()
            loc('#gateway-confirm [value="back"]').click()
            expect(loc(external)).to_be_visible()
            loc(external + " .gw-remove").click()
            click_response("#gateway-confirm-yes", "config")
            totals(4, 4, 4, 4, 4)
            expect(loc("#gateway-external")).to_be_empty()
            expect(loc("#tools [data-scope=analysis] details")).to_have_count(4)
            assert token not in page.evaluate(
                "JSON.stringify([localStorage, sessionStorage, document.body.innerText])"
            )
            facts["结果"] = "通过"
            assert not facts["错误"] and token not in str(facts)
            save(out / "界面.json", facts)
        except Exception:
            page.screenshot(path=out / "定位.png")
            print(
                loc("#gateway-feedback").text_content(),
                loc("#external-feedback").text_content(),
            )
            print(facts["错误"])
            raise
        finally:
            edge.close()


def run():
    import uvicorn
    import yaml
    from mcp import types
    from mcp.server import Server
    from riskapp.integrations.mcp.transport import ServiceAuth, mcp_app
    from run_stack import LocalStack
    from tools.regression.check_t03 import free_ports

    class IsolatedStack(LocalStack):
        def spawn(self, name, args, env):
            if name == "web":
                args = (
                    "-m",
                    "uvicorn",
                    "riskapp.app:app",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(self.web_port),
                )
            return super().spawn(name, args, env)

    qa = (
        os.environ.get("QA_PYTHON")
        or Path(os.environ["TEMP"]) / "option-risk-qa/Scripts/python.exe"
    )
    out = next(
        p
        for n in range(1, 1000)
        if not (p := ROOT / f"var/checks/m28-ui-v{n}").exists()
    )
    out.mkdir(parents=True)
    print(out, flush=True)
    hashes = {
        f.relative_to(ROOT).as_posix(): hashlib.sha256(f.read_bytes()).hexdigest()
        for f in (
            Path(__file__),
            *ROOT.glob("riskapp/static/**/*.*"),
            *ROOT.glob("riskapp/integrations/mcp/*.py"),
        )
    }
    save(out / "版本.json", hashes)
    seen = {"发现": 0, "业务调用": 0}
    service = Server("local-research")
    token = secrets.token_hex(26)

    @service.list_tools()
    async def list_tools():
        seen["发现"] += 1
        tools = {
            "search": "按日期、主题查询本地研究资料",
            "categories": "列出已收录的资料分类",
        }
        if event.exists():
            tools["latest"] = "列出最新收录的资料"
        return [
            types.Tool(name=k, description=v, inputSchema={"type": "object"})
            for k, v in tools.items()
        ]

    @service.call_tool()
    async def call(name, arguments):
        seen["业务调用"] += 1
        raise AssertionError("管理端不应调用外部工具")

    ports = free_ports(7)
    assert not set(ports).intersection({8765, 8770, 8771, 8772, 8773, 8774})
    cfg = yaml.safe_load((ROOT / "config/gateway.yaml").read_bytes())
    for port, s in zip(ports[:4], cfg["services"].values(), strict=True):
        s.update(url=f"http://127.0.0.1:{port}/mcp", enabled=True)
    cfg["allowlist"] = [
        "market__get_iv_surface",
        "risk__assess_market",
        "case__search_cases",
        "report__save_report",
    ]
    with TemporaryDirectory() as tmp:
        event = Path(tmp) / "discover-latest"
        path = Path(tmp) / "gateway.yaml"
        path.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf8")
        stack = IsolatedStack(
            path,
            ports[4],
            ports[5],
            key=secrets.token_hex(24),
            db_path=Path(tmp) / "tasks.sqlite3",
            log=subprocess.DEVNULL,
        )
        stack.env.update(
            PYTHONDONTWRITEBYTECODE="1", RISK_SERVICE_KEY=secrets.token_hex(24)
        )
        server = uvicorn.Server(
            uvicorn.Config(
                ServiceAuth(mcp_app(service), token),
                host="127.0.0.1",
                port=ports[6],
                log_level="error",
            )
        )
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        try:
            for _ in range(100):
                if server.started:
                    break
                time.sleep(0.1)
            assert server.started
            with stack:
                subprocess.run(
                    [
                        str(qa),
                        "-B",
                        "-X",
                        "utf8",
                        str(Path(__file__).resolve()),
                        "--browser",
                        f"http://127.0.0.1:{ports[5]}",
                        f"http://127.0.0.1:{ports[6]}/mcp",
                        str(out),
                    ],
                    check=True,
                    env={
                        **os.environ,
                        "QA_EXTERNAL_TOKEN": token,
                        "QA_DISCOVERY_EVENT": str(event),
                    },
                )
                assert thread.is_alive()
                assert seen["业务调用"] == 0 and seen["发现"] >= 4
                external = path.parent / "local" / "gateway.yaml.external.json"
                assert not external.exists() or json.loads(external.read_bytes()) == {}
                save(
                    out / "外部服务.json",
                    {**seen, "移除后独立进程继续运行": True, "外部配置已清空": True},
                )
                print(seen, "专项网页测试通过")
        finally:
            server.should_exit = True
            thread.join(timeout=10)


if __name__ == "__main__":
    if sys.argv[1:2] == ["--browser"]:
        browser(sys.argv[2], sys.argv[3], Path(sys.argv[4]))
    else:
        run()
