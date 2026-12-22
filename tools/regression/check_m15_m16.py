"""通过隔离工作台验证新连接、两项兼容性测试、正式预警和网页报告。仅模拟外部厂商 HTTP。"""

import json
import os
import secrets
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
HOST = "generativelanguage.googleapis.com"


def browser(base, out):
    from playwright.sync_api import expect, sync_playwright

    events = []
    key = "AIza" + secrets.token_hex(21)
    with sync_playwright() as pw:
        edge = pw.chromium.launch(channel="msedge", headless=True)
        page = edge.new_page(viewport={"width": 1366, "height": 910}, service_workers="block")
        page.set_default_timeout(45000)
        page.on("pageerror", lambda exc: events.append("pageerror " + str(exc)))
        page.route("**/*", lambda route: route.continue_() if route.request.url.startswith(base + "/") else route.abort())
        page.goto(base)
        loc = page.locator
        expect(loc("#result")).to_have_attribute("data-ready", "false")
        expect(loc("#features tr")).to_have_count(0)
        loc("#open-model-admin").click()
        expect(loc("#model-source option")).to_have_count(6)
        loc("#model-key").fill(key)
        expect(loc("#model-source")).to_be_hidden()
        expect(loc("#connection-hint")).to_contain_text(HOST)
        loc("#discover-models").click()
        expect(loc("#discovered-models input")).to_have_count(2)
        loc('#discovered-models input[value="gemini-4-neon"]').check()
        expect(loc("#selection-count")).to_contain_text("2 次生成请求")
        budget = loc("#selection-count").inner_text() + "。" + loc("#test-cost").inner_text()
        assert "可能产生费用" in budget
        page.screenshot(path=out/"请求次数.png")
        expect(loc("#sync-models")).to_be_disabled()
        loc("#test-models").click()
        expect(loc("#sync-models")).to_be_enabled()
        expect(loc("#discovered-models")).to_contain_text("双项通过")
        loc("#discovered-models summary").first.click()
        page.screenshot(path=out/"双项通过.png")
        meta = loc("#discovered-models .model-spec").first.inner_text()
        assert "工具规划 通过" in meta and "报告解读 通过" in meta
        loc("#sync-models").click()
        loc("#use-synced").click()
        loc('#effort input[value=xhigh]').check(force=True)
        expect(loc("#selected-model")).to_contain_text("XHigh")
        assert len(set(loc("#effort label").evaluate_all("a=>a.map(e=>e.offsetTop)"))) == 1
        facts = {"Edge": edge.version, "测试前": budget, "接入": meta, "选择": loc("#selected-model").inner_text(), "任务": []}
        for year,day,level in (("2025","28",0), ("2026","23",3), ("2026","30",2)):
            for part, value in (("year", year), ("month","11"), ("day",day)):
                field = loc("#trade-" + part)
                if field.input_value() != value:
                    field.select_option(value)
            when = year + "-11-" + day
            with page.expect_response(lambda resp: resp.url == base+"/api/tasks" and resp.request.method == "POST") as sent:
                loc("#start-task").click()
            assert sent.value.status == 202
            trace = sent.value.json()["trace_id"]
            loc("#task-status[data-status=completed], #task-status[data-status=failed], #task-status[data-status=partial]").wait_for()
            row = page.request.get(base+"/api/tasks/"+trace).json()
            for _ in range(90):
                if row["status"] not in ("queued", "running"):
                    break
                time.sleep(.3)
                row = page.request.get(base+"/api/tasks/"+trace).json()
            assert row["status"] == "completed", (row["status"],row["result"].get("error"))
            expect(loc("#report-json")).to_have_attribute("href","/api/tasks/"+trace+"/report.json")
            expect(loc("#desk-state")).to_contain_text(when)
            expect(loc("#market-answer")).to_contain_text(str(level) + " 级")
            report = page.request.get(base+"/api/tasks/"+trace+"/report.json").json()
            md = page.request.get(base+"/api/tasks/"+trace+"/report.md").body().decode("utf-8").replace("\r\n", "\n")
            risk = row["result"]["risk"]
            assert report["alert_level"] == risk["alert_level"] == level and report["rule_version"].endswith("v5")
            assert row["inputs"]["reasoning_effort"] == "xhigh"
            analysis = report["analysis"]
            actual = [c.get("actual_model") for c in analysis["model_calls"]]
            assert actual == ["gemini-4-neon"] * 2 and analysis["requested_model"] == "gemini-4-neon"
            assert analysis["reasoning_effort"] == "xhigh" and analysis["provider_name"] == "Google Gemini"
            assert analysis["requested_model"] in md and "Google Gemini" in md
            assert report["case"]["status"] == ("matched" if level else "no_alert")
            n = risk["valid_indicator_count"]
            if n < 5:
                note = report["reading"]["limitations"]["text"]
                expect(loc("#report-limitations")).to_be_visible()
                assert loc("#report-limitations p").text_content() == note
                assert md.strip().endswith(note.replace("\n","\n\n"))
                assert loc("#features tr", has_text="RR25").locator("td").all_inner_texts() == ["—"] * 4
            else:
                expect(loc("#report-limitations")).to_be_hidden()
                assert "数据完整性与分析局限" not in md
            assert key not in md + json.dumps(report) + page.evaluate("JSON.stringify([localStorage,sessionStorage,document.body.innerText])")
            facts["任务"].append({"日期":when, "等级":level,"有效":n,"案例":report["case"]["status"],
                                  "归档账户":analysis["provider_name"], "请求型号":analysis["requested_model"],
                                  "接口实际返回":actual, "推理档位":analysis["reasoning_effort"],
                                  "触发":risk["triggers"], "报告末尾":loc("#report-limitations").text_content()})
            for width in (1366,390):
                page.set_viewport_size({"width":width, "height":910})
                assert page.evaluate("document.documentElement.scrollWidth") <= width
                if width==1366 or level==0:
                    page.screenshot(path=out/f"{when}_{width}.png", full_page=True)
            page.set_viewport_size({"width":1366,"height":910})
        # 仅最后一项边界预览在隔离服务内移除全部历史，真实样本本身均有至少三项有效。
        loc("#trade-day").select_option("24")
        if not loc("#provider").is_visible():
            loc("#settings summary").click()
        loc("#provider").select_option("local")
        expect(loc("#desk-state")).to_contain_text("2026-11-30")
        with page.expect_response(base + "/api/desk/preview") as empty:
            loc("#start-task").click()
        expect(loc("#desk-state")).to_contain_text("2026-11-24",timeout=20000)
        gap = empty.value.json()["risk"]
        assert gap["alert_level"] is None and gap["valid_indicator_count"] == 0
        assert loc("#features td").all_inner_texts() == ["—"] * 20
        expect(loc("#market-answer")).to_have_text("不可评估")
        facts["受控空历史"] = {k:loc("#"+k).inner_text() for k in ("market-answer","market-sub","features","triggers")}
        page.screenshot(path=out/"模拟空历史.png",full_page=True)
        assert not events, events
        (out/"网页.json").write_text(json.dumps(facts,ensure_ascii=False,indent=2), encoding="utf8")
        edge.close()


def run():
    import httpx
    import uvicorn
    import yaml

    from riskapp.runtime.workbench import inputs as desk
    from riskapp.integrations.models import client as models
    from riskapp.app import app
    from run_stack import LocalStack
    from tools.regression.check_t03 import free_ports

    qa = os.environ.get("QA_PYTHON") or Path(os.environ["TEMP"])/"option-risk-qa/Scripts/python.exe"
    out = next(p for n in range(1,1000) if not (p:=ROOT/f"var/checks/m15-m16-v{n}").exists())
    out.mkdir(parents=True)
    print(out,flush=True)
    calls = []
    original = httpx.AsyncHTTPTransport.handle_async_request
    history = desk.base_and_history

    def fixture_history(snapshot):
        return () if snapshot["as_of"] == "2026-11-24" else history(snapshot)

    async def transport(this, request):
        if request.url.host in ("127.0.0.1","localhost"):
            return await original(this,request)
        assert request.url.host == HOST
        if request.method == "GET":
            calls.append("目录")
            return httpx.Response(200,json={"models":[{"name":"models/gemini-4-neon","inputTokenLimit":8192},
                                                      {"name":"models/unknown-demo"}]})
        raw = json.loads(request.content)
        payload = json.loads(raw["messages"][-1]["content"])
        probe = "max_tokens" in raw
        assert raw["model"] == "gemini-4-neon"
        if not probe:
            assert raw["reasoning_effort"] == "xhigh"
        if "必要工具" in payload:
            calls.append("规划测试" if probe else "任务规划")
            reply = {"steps":[{"tool":t, "run_if":"on_alert" if t.startswith("case__") else "always",
                               "arguments":{"mode":"comprehensive"} if t.startswith("risk__") else {}}
                              for t in payload["必要工具"]]}
        elif probe:
            calls.append("报告测试")
            reply = {"summary":"模拟市场本次触发2级预警。","market":"认沽翼隐含波动率相对上升。","portfolio":"近月认沽空头承压。"}
        else:
            calls.append("任务解读")
            # 以不合格解读验证正式报告的本地回退。
            reply = {"summary":"五项指标全部正常。"}
        return httpx.Response(200,json={"id":"fixture","model":raw["model"],"created":1,"object":"chat.completion",
                              "choices":[{"index":0,"finish_reason":"stop","message":{"role":"assistant","content":json.dumps(reply)}}]})

    with TemporaryDirectory() as tmp:
        work = Path(tmp)
        ports = free_ports(6)
        cfg = yaml.safe_load((ROOT/"config/gateway.yaml").read_bytes())
        for port, service in zip(ports,cfg["services"].values()):
            service.update(url=f"http://127.0.0.1:{port}/mcp",enabled=True,timeout=40)
        path = work/"gateway.yaml"
        path.write_text(yaml.safe_dump(cfg),encoding="utf8")
        for sub in ("market","market/index"):
            (work/sub).mkdir()
            for src in (ROOT/"var"/sub).glob("mkt-real-*.json"):
                shutil.copyfile(src,work/sub/src.name)
        shutil.copytree(ROOT/"var/study_v5", work/"study_v5")
        env = {k:"" for _, names in models.PROVIDERS.values() for k in names}
        env.update(RISKAPP_DATA_DIR=tmp, RISK_DB_PATH=str(work/"tasks.sqlite3"),
                   GATEWAY_API_KEY=secrets.token_urlsafe(32),RISK_SERVICE_KEY=secrets.token_urlsafe(32),
                   GATEWAY_URL=f"http://127.0.0.1:{ports[4]}/mcp")
        with (patch.dict(os.environ,env),patch.object(models,"dotenv_values",return_value={}),
              patch.object(desk,"base_and_history",fixture_history),
              patch.object(models,"ACCESS_FILE",work/"models.json"),
              patch.object(httpx.AsyncHTTPTransport,"handle_async_request",transport),
              (out/"进程.log").open("w",encoding="utf8") as log,
              LocalStack(path,ports[4],None,log=log)):
            from riskapp.integrations.models import storage as model_store
            model_store.migrate()
            server = uvicorn.Server(uvicorn.Config(app,host="127.0.0.1",port=ports[5],log_level="error"))
            th = threading.Thread(target=server.run,daemon=True)
            th.start()
            try:
                for _ in range(100):
                    if server.started:
                        break
                    time.sleep(.1)
                assert server.started
                subprocess.run([str(qa),"-B","-X","utf8",str(Path(__file__).resolve()),"--browser",
                                f"http://127.0.0.1:{ports[5]}",str(out)],check=True)
                assert calls == ["目录","规划测试","报告测试"] + ["任务规划","任务解读"]*3, calls
                (out/"受控厂商.json").write_text(json.dumps(calls,ensure_ascii=False),encoding="utf8")
                print("通过",calls)
            finally:
                server.should_exit = True
                th.join(timeout=15)


if __name__ == "__main__":
    if sys.argv[1:2] == ["--browser"]:
        browser(sys.argv[2], Path(sys.argv[3]))
    else:
        run()
