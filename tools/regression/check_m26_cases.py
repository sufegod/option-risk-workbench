"""M26 主动复盘与历史状态补证。临时目录和端口，使用真实网页、网关与业务服务，仅模拟模型厂商响应。"""
import json
import os
import secrets
import shutil
import subprocess
import sys
import threading
import time
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
TASKS = "/api/tasks"
PREVIEW = "/api/desk/preview"


def save(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def browser(base, out):
    from playwright.sync_api import expect, sync_playwright

    facts = {"请求": [], "状态": {}, "错误": []}
    posts = []
    stub = None
    with sync_playwright() as pw:
        edge = pw.chromium.launch(channel="msedge", headless=True)
        facts["Edge"] = edge.version
        page = edge.new_page(viewport={"width": 1440, "height": 1080}, service_workers="block", reduced_motion="reduce")
        page.set_default_timeout(20000)
        loc = page.locator
        page.on("pageerror", lambda e: facts["错误"].append(str(e)))

        def route(r):
            assert r.request.url.startswith(base + "/")
            path = r.request.url[len(base):]
            if path.startswith("/api/desk/cases") or r.request.method == "POST":
                facts["请求"].append(r.request.method + " " + path)
            if r.request.method == "POST":
                assert path in [TASKS, PREVIEW]
                posts.append(path)
            if stub and path == stub[0]:
                return r.fulfill(json=stub[1])
            r.continue_()

        def get(url):
            res = page.request.get(base + url)
            assert res.ok
            return res.json()

        def submit(path=PREVIEW):
            with page.expect_response(base + path) as sent:
                loc("#start-task").click()
            assert sent.value.ok
            expect(loc("#start-task")).to_be_enabled(timeout=90000)
            return sent.value.json()

        def state(status, tag, source):
            loc("#tab-cases").click()
            expect(loc("#case-status")).to_contain_text(tag)
            assert not loc("#cases table").count()
            facts["状态"][status] = dict(来源=source, 卡片=loc("#tab-cases").inner_text(),
                                        状态=loc("#case-status").inner_text(), 详情=loc("#cases").inner_text(), 匹配行数=0)
            loc("#cases-panel").screenshot(path=out/(status + ".png"))

        page.route("**/*", route)
        try:
            page.goto(base, wait_until="networkidle")
            loc("#settings summary").click()
            loc("#provider").select_option("local")
            loc("#source-simulated").check()
            loc("#sim-scenario").select_option("S01")
            result = submit()
            assert result["case"]["status"] == "not_requested"
            assert "限额" not in loc("#position-panel").text_content()
            facts["模拟无持仓"] = loc("#position-panel").text_content().strip()
            with page.expect_response("**/api/desk/cases?*") as entered:
                loc("#tab-cases").click()
            facts["首次浏览总数"] = entered.value.json()["total"]
            state("not_requested", "未自动检索", "S01 真实本地试算")
            loc("#source-real").check()
            for part, value in zip(("year","month","day"), ("2025","11","28")):
                loc("#trade-" + part).select_option(value)
            result = submit()
            assert result["case"]["status"] == "no_alert"
            state("no_alert", "无预警", "2025-11-28 真实本地试算")
            loc("#sim-portfolio").select_option("P01")
            loc("#case-start").fill("2024-08-06")
            loc("#case-end").fill("2024-08-06")
            loc("#case-level").select_option("3")
            loc("#case-indicator").select_option("iv_deviation")
            loc("#case-direction").select_option("above")
            with page.expect_response("**/api/desk/cases?*") as res:
                loc("#case-filter").click()
            reply = res.value.json()
            assert reply["total"] == 1 and reply["source"] == "real"
            row = reply["items"][0]
            assert row["as_of"] == "2024-08-06" and row["indicator"] == "iv_deviation" and row["direction"] == "above"
            expect(loc("#case-total")).to_have_text("1–1 / 1 项")
            facts["筛选"] = {"状态码": res.value.status, "表格":loc("#case-results").inner_text(),
                             "接口返回":{k:row[k] for k in ("as_of","indicator","level","direction","percentile")}}
            loc("#cases-panel").screenshot(path=out/"筛选.png")
            loc("#case-results button").click()
            day = "-".join(loc("#trade-"+k).input_value() for k in ("year","month","day"))
            assert day == row["as_of"] and not get(TASKS) and posts == [PREVIEW]*2
            expect(loc("#sim-portfolio")).to_have_value("P01")
            facts["复盘点击后"] = {"选中": day, "持仓": "P01", "任务数":0, "新增提交":0, "仍展示":loc("#desk-state").inner_text()}
            assert "2025-11-28" in facts["复盘点击后"]["仍展示"]
            page.screenshot(path=out/"待主动运行.png")
            loc("#provider").select_option("deepseek")
            path = TASKS + "/" + submit(TASKS)["trace_id"]
            expect(loc("#report-json")).to_have_attribute("href", path + "/report.json",timeout=90000)
            row, events, report = get(path), get(path+"/timeline"), get(path+"/report.json")
            assert row["status"] == "completed"
            case = row["result"]["case"]
            tools = [(e["tool"], e["status"]) for e in events if e.get("event_type")=="tool"]
            assert any(t=="case__search_cases" and s=="ok" for t,s in tools), tools
            assert case["status"] == "matched" and "case_review" in row["result"]["skills"]
            sec = [x["id"] for x in report["reading"]["sections"]]
            assert "cases" not in sec and "历史案例对照" not in loc("#highlights").text_content()
            loc("#tab-cases").click()
            facts["明确运行后"] = {"状态":case["status"],"实际工具":tools,"技能":row["result"]["skills"],"报告段落":sec,
                                  "案例表":loc("#cases").inner_text(),"状态栏":loc("#result-meta").inner_text()}
            assert len(case["matches"])==loc("#cases tbody tr").count()>0
            loc("#cases-panel").screenshot(path=out/"主动运行后自动匹配.png")
            loc("#archive > summary").click()
            loc("#refresh-history").click()
            for code,tag in [("no_match","未匹配到相似事件"),("unavailable","服务不可用")]:
                row["result"]["case"] = {"status":code,"matches":[]}
                stub = path, row
                loc("#history button[data-trace]").first.click()
                expect(loc("#desk-state")).to_contain_text("历史回放")
                state(code,tag,"拦截本次任务的回放GET，仅替换result.case，验证前端渲染")
                loc("#back-desk").click()
            assert posts == [PREVIEW]*2+[TASKS] and len(get(TASKS))==1 and not facts["错误"]
            facts["结果"] = "通过"
        finally:
            save(out/"网页.json",facts)
            edge.close()


def run():
    import httpx
    import uvicorn
    import yaml

    from riskapp.integrations.models import client as models
    from riskapp.agent import skill_loader as skill_catalog
    from run_stack import LocalStack
    from tools.browser.check_m17_ui import presets
    from tools.regression.check_t03 import free_ports

    qa = os.environ.get("QA_PYTHON") or Path(os.environ["TEMP"]) / "option-risk-qa/Scripts/python.exe"
    out = next(p for n in range(1, 1000) if not (p := ROOT / f"var/checks/m26-cases-v{n}").exists())
    out.mkdir(parents=True)
    print(out, flush=True)
    tracked = [ROOT / "riskapp" / f for f in ("static/index.html", "static/core/style.css", "static/core/app.js",
               "static/analysis/simulation.js", "agent/executor.py", "agent/skill_loader.py", "runtime/workbench/tasks.py", "integrations/mcp/business_tools.py",
               "reports/markdown.py", "reports/archive.py", "integrations/models/client.py", "reports/interpretation.py", "simulation/positions.py", "analysis/portfolio_risk/impact.py")]
    tracked += [Path(__file__).resolve(), *ROOT.glob("skills/*/*/SKILL.md")]

    def hashes():
        return {p.relative_to(ROOT).as_posix(): sha256(p.read_bytes()).hexdigest() for p in tracked}

    version = hashes()
    calls, sections = [], []
    specs = skill_catalog.load_catalog()
    ports = free_ports(6)
    assert not set(ports).intersection({8765, 8770, 8771, 8772, 8773, 8774})
    legacy = {"DEEPSEEK_API_KEY": secrets.token_hex(20), "KIMI_API_KEY": secrets.token_hex(20)}
    original = httpx.AsyncHTTPTransport.handle_async_request

    async def transport(this, request):
        if request.url.host == "127.0.0.1" and request.url.port == ports[4]:
            return await original(this, request)
        assert request.url.host == "api.deepseek.com" and request.method == "POST"
        assert request.headers.get("authorization") == "Bearer " + legacy["DEEPSEEK_API_KEY"]
        raw = json.loads(request.content)
        payload = json.loads(raw["messages"][-1]["content"])
        model, effort = raw["model"], raw["reasoning_effort"]
        assert "参考附录" not in raw["messages"][-1]["content"]
        assert "完整业务分析示例" not in str(raw["messages"])
        if "必要工具" in payload:
            text = payload["技能说明"]
            names = [k for k, s in specs.items() if s.prompt() in text]
            assert names and text.count("### 01 ") == len(names) and "### 05 " not in text
            sections.append(["规划", names])
        elif "专业口径" in payload:
            texts = payload["专业口径"]
            names = [k for k, s in specs.items() if s.explanation() in texts]
            assert names and len(names) == len(texts) and "### 01 " not in str(texts)
            sections.append(["解读", names])
        if "技能索引" in payload:
            phase = "意图"
            answer = {"skills": ["surface"]}
        elif "必要工具" in payload:
            phase = "规划"
            if effort == "low":
                calls.append([model, effort, "模拟 400"])
                return httpx.Response(400, json={"error": {"message": "模拟任务失败"}})
            answer = {"steps": [{"tool": t, "run_if": "on_alert" if t.startswith("case__") else "always",
                                  "arguments": {"mode": "comprehensive"} if t.startswith("risk__") else {}}
                                 for t in payload["必要工具"]]}
        else:
            phase = "解读"
            assert payload["格式"] == "reading-v1"
            assert payload["需要字段"] in (["summary", "market"], ["summary", "market", "portfolio"])
            answer = ({"market": "比较两翼报价时，要区分单侧变化与两翼同步移动。", "watch": "夹具越界核查事项", "cases": "夹具越界历史解读"}
                      if model == "deepseek-flash" else {})
        calls.append([model, effort, phase])
        return httpx.Response(200, json={"id": "fixture", "model": model, "created": 1, "object": "chat.completion",
                              "choices": [{"index": 0, "finish_reason": "stop",
                                           "message": {"role": "assistant", "content": json.dumps(answer)}}]})

    env = {k: v for k, v in os.environ.items()
           if not k.endswith(("_KEY", "_TOKEN", "_PROXY")) and not k.startswith(("RISK", "OPENAI_", "GATEWAY_"))}
    with TemporaryDirectory() as temp:
        work = Path(temp)
        config = yaml.safe_load((ROOT / "config/gateway.yaml").read_bytes())
        for port, service in zip(ports, config["services"].values()):
            service.update(url=f"http://127.0.0.1:{port}/mcp", enabled=True, timeout=40)
        path = work / "gateway.yaml"
        path.write_text(yaml.safe_dump(config), encoding="utf-8")
        save(work / "models.yaml", presets())
        # 只复制已索引的市场基础快照，排除正式工作台冻结的输入与用户持仓。
        (work / "market/index").mkdir(parents=True)
        for index in (ROOT / "var/market/index").glob("mkt-real-*.json"):
            shutil.copyfile(index, work / "market/index" / index.name)
            shutil.copyfile(index.parent.parent / index.name, work / "market" / index.name)
        shutil.copytree(ROOT / "var/study_v5", work / "study_v5")
        env.update(RISKAPP_DATA_DIR=temp, RISK_DB_PATH=str(work / "tasks.sqlite3"), PYTHONDONTWRITEBYTECODE="1",
                   OPENAI_AGENTS_DISABLE_TRACING="1", GATEWAY_API_KEY=secrets.token_urlsafe(32),
                   RISK_SERVICE_KEY=secrets.token_urlsafe(32), GATEWAY_URL=f"http://127.0.0.1:{ports[4]}/mcp")
        with (patch.dict(os.environ, env, clear=True),
              patch.object(models, "ACCESS_FILE", work / "model_access.json"),
              patch.object(models, "CONFIG_FILE", work / "models.yaml"),
              patch.object(models, "dotenv_values", return_value=legacy),
              patch.object(httpx.AsyncHTTPTransport, "handle_async_request", transport),
              (out / "进程.log").open("w", encoding="utf8") as log,
              LocalStack(path, ports[4], None, log=log)):
            from riskapp.integrations.models import storage as model_store
            from riskapp.app import app

            assert model_store.directory() == work / "local"
            model_store.migrate()
            server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=ports[5], log_level="error"))
            thread = threading.Thread(target=server.run, daemon=True)
            thread.start()
            try:
                for _ in range(100):
                    if server.started:
                        break
                    time.sleep(.1)
                assert server.started
                subprocess.run([str(qa), "-B", "-X", "utf8", str(Path(__file__).resolve()), "--browser",
                                f"http://127.0.0.1:{ports[5]}", str(out)], check=True)
                assert [c[-1] for c in calls] == ["规划","解读"] and version==hashes()
                save(out / "阶段加载.json", sections)
                save(out / "版本.json", version)
                print("通过", calls)
            finally:
                save(out / "模拟请求.json", calls)
                server.should_exit = True
                thread.join(timeout=15)


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("本工具需要启用断言")
    if sys.argv[1:2] == ["--browser"]:
        browser(sys.argv[2], Path(sys.argv[3]))
    else:
        run()

