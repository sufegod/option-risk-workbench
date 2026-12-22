"""M12 / M14 网页回归。按 M18 交互显式运行本地试算，隔离模型目录并拦截模型任务。"""
if not __package__:
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import json
import os
import shutil
import sqlite3
import subprocess
import sys
from collections import Counter
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))


def verify(base, out):
    from playwright.sync_api import expect, sync_playwright

    receipts = {"错误": [], "统计": Counter(), "宽度": {}, "静态文件": {}, "提交拦截": [],
                "说明":"隔离六进程，旧库副本。显式运行本地试算。模型目录为样例，拦截所有模型提交，返回受控 409 或 202（延迟响应测试）。报告样例使用受控内容，不调用模型。"}
    errors, calls = receipts["错误"], receipts["统计"]
    mock={}

    def route(req):
        r = req.request
        path = r.url[len(base):].split("?")[0]
        if r.url.startswith(base + "/"):
            calls[r.method+" "+path] += 1
            if path == "/api/models":
                return req.fulfill(json=[{"provider":"deepseek", "name":"DeepSeek", "configured":True,
                                          "model":"deepseek-flash", "models":[{"id":"deepseek-flash",
                                          "name":"V4.1 Flash", "efforts":["low","high"], "default_effort":"high"}]}])
            if path == "/api/model-admin/overview":
                return req.fulfill(json={"managed": False})
            if path=="/api/tasks/test-only/timeline":
                return req.fulfill(json=[])
            if path=="/api/tasks/test-only":
                mock["waiting"]=req
                return
            if path == "/api/desk/preview":
                body = r.post_data_json
                sim = body.get("market") == "simulated"
                allowed = {"market", "portfolio","quantities"} | ({"scenario","strength"} if sim else {"data_id"})
                if set(body) != allowed:
                    errors.append("混合市场来源")
            if r.method == "GET" or (r.method == "POST" and path == "/api/desk/preview"):
                return req.continue_()
            if r.method == "POST" and path == "/api/tasks":
                assert r.post_data_json["provider"] == "deepseek"
                receipts["提交拦截"].append(r.post_data_json)
                if mock.get("hold"):
                    return req.fulfill(status=202,json={"trace_id":"test-only"})
                return req.fulfill(status=409, json={"detail":"验收已截获请求"})
        errors.append("非预期调用")
        return req.abort()

    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="msedge", headless=True)
        receipts["Edge"] = browser.version
        page = browser.new_page(viewport={"width":1366,"height":810}, reduced_motion="reduce", service_workers="block")
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.route("**/*", route)
        page.set_default_timeout(15000)
        loc = page.locator

        def save(name):
            page.screenshot(path=str(out/f"{name}.png"), full_page=True, animations="disabled")

        def proof(*items):
            return {k: loc("#"+k).inner_text() for k in items}

        def provider(name):
            if loc("#provider").input_value() != name:
                folded = not loc("#settings").evaluate("e=>e.open")
                if folded:
                    loc("#settings summary").click()
                loc("#provider").select_option(name)
                if folded:
                    loc("#settings summary").click()

        def preview():
            provider("local")
            if loc("#source-real").is_checked() and not loc("#trade-day").input_value():
                expect(loc("#start-task")).to_be_disabled()
                expect(loc("#date-message")).to_be_visible()
                return
            before = calls["POST /api/desk/preview"]
            with page.expect_response(base + "/api/desk/preview", timeout=60000) as result:
                loc("#start-task").click()
            assert result.value.ok, result.value.status
            expect(loc("#start-task")).to_be_enabled()
            expect(loc("#result")).to_have_attribute("data-ready", "true")
            expect(loc("#draft-message")).to_be_hidden()
            expect(loc("#form-message")).to_be_hidden()
            assert calls["POST /api/desk/preview"] == before + 1
            assert not errors, errors

        def choice(name, value):
            loc("#"+name).select_option(value)
            preview()

        def width(w, section="宽度"):
            page.set_viewport_size({"width":w,"height":900})
            actual = page.evaluate("document.documentElement.scrollWidth")
            assert actual <= w,(actual,w)
            receipts.setdefault(section, {})[w] = actual

        try:
            page.goto(base,wait_until="networkidle")
            expect(loc("#start-task")).to_be_enabled()
            expect(loc("#result")).to_have_attribute("data-ready", "false")
            assert calls["POST /api/desk/preview"] == calls["POST /api/tasks"] == 0
            receipts["等待运行"] = proof("desk-state", "business-tabs")
            for file in ["index.html","core/style.css","analysis/simulation.js","core/app.js"]:
                raw = page.request.get(base+("/" if file=="index.html" else "/static/"+file)).body()
                assert raw == (ROOT/"riskapp/static"/file).read_bytes()
                receipts["静态文件"][file] = sha256(raw).hexdigest()
            assert not loc("#sample, #sim-link, #simulation, #mode").count()

            sizes = [1440,1024,900,768,390,320,1366]

            def source(sim):
                loc("#source-"+("simulated" if sim else "real")).check()
                preview()
                assert loc("#source-real").is_checked() != sim
                for selector,hidden in (("#market-controls",sim),("#simulation-controls",not sim)):
                    assert loc(selector).is_hidden()==hidden
                    assert loc(selector+" select").first.is_disabled()==hidden

            def submit():
                provider("deepseek")
                expect(loc("#start-task")).to_be_enabled()
                with page.expect_response(lambda r: r.url==base+"/api/tasks" and r.request.method=="POST"):
                    loc("#start-task").click()
                loc("#form-message",has_text="截获").wait_for()
                provider("local")
                return receipts["提交拦截"][-1]

            def downloads(trace):
                for ext in ("md","json"):
                    link=loc("#report-"+ext)
                    assert link.is_visible() and link.get_attribute("href")==f"/api/tasks/{trace}/report.{ext}"
                return True

            source(False)
            assert not loc("#sim-portfolio").input_value()
            assert loc("#features tr").count() == 5
            first = proof("desk-state","business-tabs","features","triggers")
            receipts["初始"] = first
            save("01_交易日")
            choice("trade-day","23")
            receipts["市场降级"]=proof("desk-state","features","source-badge","market-answer","quality","triggers")
            assert "【降级数据】市场" in loc("#source-badge").inner_text()
            assert "3 级" in loc("#market-answer").inner_text()
            assert "截面集中度" in loc("#triggers").inner_text()
            assert loc("#features tr", has_text="RR25").locator("td").all_inner_texts() == ["—"] * 4
            assert not loc("#quality").inner_text()
            choice("trade-day","30")
            for kind in ("portfolio","scenario"):
                values = loc("#sim-"+kind+" option").evaluate_all("a=>a.map(o=>o.value)")
                expected = ([""] if kind == "portfolio" else []) + [f"{kind[0].upper()}0{i}" for i in range(1,9)]
                assert values == expected, values
                receipts.setdefault("模拟目录",{})[kind] = values
            loc("#tab-position").click()
            assert "未导入持仓" in loc("#sim-preview").inner_text() and loc("#sim-edit").is_hidden()
            source(True)
            assert "未导入持仓" in loc("#sim-preview").inner_text() and not loc("#sim-lines tr").count()
            receipts["空持仓"] = proof("business-tabs","sim-preview")
            loc("#tab-market").click()
            for k in receipts["模拟目录"]["scenario"]:
                choice("sim-scenario",k)
                assert loc("#strength-controls").is_hidden() == (k in ("S01","S06"))
                levels=loc("#sim-strength option").evaluate_all("a=>a.map(o=>o.value)")
                assert levels == (["standard"] if k in ("S01","S06") else ["light","medium","strong"]), (k,levels)
                receipts.setdefault("场景强度",{})[k]=levels
                assert "模拟市场" in loc("#source-badge").inner_text() and "未导入" in loc("#position-answer").inner_text()
                receipts.setdefault("独立模拟行情",{})[k] = proof("desk-state","business-tabs")
            choice("sim-scenario","S02")
            for level, strength in enumerate(["light","medium","strong"],1):
                choice("sim-strength",strength)
                assert f"{level} 级" in loc("#market-answer").inner_text()
                receipts[strength] = proof("source-badge","market-answer")
            choice("sim-portfolio","P02")
            assert "超限" in loc("#position-answer").inner_text()
            assert "仅主动检索" in loc("#cases-answer").inner_text()
            receipts["左翼重度"] = proof("business-tabs","features","source-badge","scenario-info","chart-caption")
            receipts["左翼重度"]["曲线"] = loc("#iv-chart").get_attribute("aria-label")
            loc("#sim-surface summary").click()
            receipts["冲击"] = loc("#sim-grid").inner_text()[:550]
            save("02_市场冲击")
            loc("#sim-surface summary").click()
            for w in [1440,1024,900,768,390,320,1366]:
                width(w)
                if w in (390,1024):
                    save(f"03_市场{w}")
            previews = calls["POST /api/desk/preview"]
            loc("#tab-position").click()
            assert loc("#sim-lines table").first.locator("tbody tr").count()==6
            assert calls["POST /api/desk/preview"]==previews
            save("04_持仓分析")
            receipts["持仓"] = proof("portfolio-title","sim-preview","sim-lines")

            assert "-285,583.50" in loc("#sim-preview").inner_text()
            loc("#sim-lines summary").click()
            assert "模拟损益（元）" in loc("#sim-lines details").inner_text()
            receipts["分区贡献"] = proof("sim-lines")
            for w in sizes:
                width(w,"持仓宽度")
            body=submit()
            if body:
                assert "data_id" not in body and body["workbench"]=={"market":"simulated","portfolio":"P02",
                    "quantities":None,"scenario":"S02","strength":"strong"}
            loc("#sim-edit").click()
            assert loc("#source-real").is_disabled()
            for w in sizes:
                width(w,"编辑宽度")
            for box in loc("#draft-legs input").all():
                box.fill("0")
            loc("#sim-apply").click()
            assert "非零" in loc("#edit-error").inner_text()
            receipts["拦截空仓"]=proof("edit-error")
            loc("#sim-cancel").click()
            assert loc("#sim-preview").inner_text()==receipts["持仓"]["sim-preview"]
            loc("#sim-edit").click()
            loc("#draft-legs input").nth(4).fill("4500")
            loc("#sim-apply").click()
            assert "+4,500" not in loc("#sim-lines").inner_text()
            preview()
            assert loc("#sim-custom").is_visible() and "+4,500" in loc("#sim-lines").inner_text()
            receipts["调整后"] = proof("business-tabs","sim-preview","sim-lines","desk-state")
            body=submit()
            if body:
                assert "data_id" not in body and body["workbench"]["quantities"]==[-300,-800,-600,-400,4500,100]
            source(False)
            assert "模拟预算" not in loc("#sim-preview").inner_text() and "+4,500" in loc("#sim-lines").inner_text()
            assert "2026-11-27 · 18.1%" in loc("#sim-lines").inner_text()
            receipts["回到真实"] = proof("business-tabs","desk-state","sim-lines","sim-preview")
            real_text=loc("#sim-preview").inner_text()
            assert "模拟损益" not in real_text and "不估算货币损益或预算等级" in real_text
            assert "模拟预算" not in real_text and "（元）" not in real_text
            loc("#tab-cases").click()
            loc("#case-results button").first.wait_for()
            assert "2026-11-13" in loc("#cases").inner_text()
            receipts["真实自动匹配"]=proof("case-status","cases","desk-state")
            loc("#tab-market").click()
            assert first["features"]==loc("#features").inner_text()
            source(True)
            assert loc("#sim-scenario").input_value()=="S02"
            loc("#tab-cases").click()
            rows=loc("#case-results button")
            rows.first.wait_for()
            receipts["仅主动检索"] = proof("case-status","cases","browse-note")
            for w in [1440,1024,900,768,390,320,1366]:
                width(w,"案例宽度")
            loc("#case-next").click()
            loc("#case-total",has_text="11–20 / 487").wait_for()
            receipts["第二页"] = proof("case-total")
            for field in ("start","end"):
                loc("#case-"+field).fill("2026-02-02")
            loc("#case-filter").click()
            loc("#case-total",has_text="1–2 / 2 项").wait_for()
            receipts["并列日"] = proof("case-total","case-results")
            loc("#case-direction").select_option("put_wing")
            loc("#case-filter").click()
            loc("#case-total",has_text="1–1 / 1 项").wait_for()
            receipts["按方向筛选"] = proof("case-total","case-results")
            loc("#case-search button[type=reset]").click()
            loc("#case-total",has_text="1–10 / 487").wait_for()
            loc("#case-level").select_option("3")
            loc("#case-indicator").select_option("rr25_change")
            with page.expect_response(lambda r: "/api/desk/cases?" in r.url and "level=3" in r.url):
                loc("#case-filter").click()
            rows.first.wait_for()
            assert "3 级" in loc("#case-results").inner_text()
            receipts["主动检索"] = proof("case-total","case-results")
            save("05_历史案例")
            chosen=rows.first.get_attribute("data-day")
            rows.first.click()
            expect(loc("#desk-state")).to_contain_text("模拟市场")
            preview()
            assert chosen in loc("#desk-state").inner_text() and loc("#source-real").is_checked() and loc("#simulation-controls").is_hidden()
            assert loc("#sim-portfolio").input_value()=="P02" and loc("#sim-custom").is_visible()
            loc("#tab-position").click()
            assert "+4,500" in loc("#sim-lines").inner_text()
            receipts["案例复盘"] = proof("desk-state","portfolio-title","sim-lines","sim-preview")
            loc("#sim-edit").click()
            loc("#sim-reset").click()
            preview()
            assert loc("#sim-custom").is_hidden()
            post_reset=proof("sim-lines","sim-preview","desk-state")
            assert "+300" in loc("#sim-lines tbody tr").nth(4).inner_text() and "+4,500" not in post_reset["sim-lines"]
            assert post_reset["sim-preview"]!=receipts["案例复盘"]["sim-preview"]
            choice("sim-portfolio","")
            choice("sim-portfolio","P02")
            assert post_reset==proof("sim-lines","sim-preview","desk-state")
            receipts["恢复预设且与重选一致"]=post_reset
            choice("trade-year","2022")
            choice("trade-month","06")
            choice("trade-day","06")
            before=proof("desk-state","business-tabs")
            source(True)
            simulated=proof("desk-state")
            source(False)
            restored=[loc("#trade-"+part).input_value() for part in ("year","month","day")]
            assert restored==["2022","06","06"] and before==proof("desk-state","business-tabs")
            receipts["指定交易日恢复"]=[before,simulated,restored,proof("desk-state")]
            loc("#tab-cases").click()
            assert "无预警" in loc("#case-status").inner_text()
            receipts["无预警"] = proof("desk-state","cases","case-status","case-total")
            choice("trade-month","01")
            choice("trade-day","26")
            loc("#tab-position").click()
            loc("#sim-edit").click()
            loc("#draft-legs input").nth(4).fill("4500")
            loc("#sim-apply").click()
            preview()
            assert loc("#sim-custom").is_visible()
            choice("sim-portfolio","P05")
            assert loc("#sim-custom").is_hidden() and "+4,500" not in loc("#sim-lines").inner_text()
            loc("#tab-market").click()
            assert "【降级数据】持仓" in loc("#source-badge").inner_text()
            receipts["持仓降级"] = proof("source-badge","position-answer","desk-state")
            loc("#tab-position").click()
            assert "6 / 8" in loc("#portfolio-title").inner_text()
            receipts["持仓降级"].update(proof("portfolio-title","sim-preview"))
            assert "核对缺失项" in loc("#sim-preview").inner_text()
            assert "查看净敏感度" not in loc("#sim-preview").inner_text()
            loc("#sim-edit").click()
            assert loc("#draft-legs input").count()==8
            loc("#sim-cancel").click()
            assert loc("#sim-preview").inner_text()==receipts["持仓降级"]["sim-preview"]
            choice("trade-month","06")
            choice("trade-day","06")
            choice("sim-portfolio","P02")
            loc("#tab-cases").click()

            loc("#settings summary").click()
            receipts["设置"] = proof("settings")
            assert not loc("#goal").input_value()
            body=submit()
            if body:
                assert "20220606" in body["data_id"]
                assert body["workbench"]=={"market":"real","portfolio":"P02","quantities":None}
            loc("#settings summary").click()
            loc("#tab-market").click()
            sample = {"version":"reading-v1", "summary":"受控展示样例。真实交易日的市场评估为 0 级。\n【模拟持仓】核对持仓影响。", "generation":"mixed",
                    "limitations":{"title":"数据完整性与分析局限","text":"受控缺项说明。\n<检查转义>"},
                    "sections":[{"id":key,"title":name,"text":"页面测试文本 · "+name+"<检查转义>"} for key,name in
                    [("market","市场风险"),("portfolio","持仓影响"),("cases","案例检索"),("watch","核查重点")]]}
            page.evaluate("""reading=>renderResult({trace_id:'test-only',report_path:'fixture',status:'completed',
                inputs:{as_of:'2022-06-06',source:'real'},result:{risk:{alert_level:0},report:{reading}}})""",sample)
            loc("#watch-reading").wait_for()
            assert "数据完整性与分析局限" in loc("#report-limitations").inner_text()
            assert "<检查转义>" in loc("#report-limitations").inner_text()
            assert loc("#narrative").text_content()==sample["summary"] and "联合解读" in loc("#result-meta").inner_text()
            assert loc("#report-block").evaluate("el=>el.getBoundingClientRect().bottom<=document.querySelector('#business-tabs').getBoundingClientRect().top")
            receipts["样例下载入口可见且路径一致"]=downloads("test-only")
            lines=loc("#narrative").evaluate("""el=>{
                const r=document.createRange();r.selectNodeContents(el);
                return {whiteSpace:getComputedStyle(el).whiteSpace,lines:new Set([...r.getClientRects()].map(row=>row.top)).size}
            }""")
            assert lines["whiteSpace"]=="pre-line" and lines["lines"]>=2
            receipts["换行"]=lines
            loc("#focus summary").click()
            assert loc("#highlights article").count()==3 and "<检查转义>" in loc("#highlights").inner_text()
            receipts["报告受控样例"] = proof("reading-title","result-meta","narrative","watch-reading","highlights","report-limitations")
            for w in sizes:
                width(w,"报告宽度")
                if w in (320,390):
                    a,b=[loc("#"+key).bounding_box() for key in ("narrative","watch-reading")]
                    assert a["width"]>=240 and a["y"]+a["height"]<=b["y"] and a["width"]==b["width"]
                    receipts.setdefault("窄屏单列",{})[w]=[a,b]
                if w in (390,1366):
                    save(f"06_报告布局样例{w}")
            page.evaluate("""()=>renderResult({trace_id:'err-only',status:'failed',
                inputs:{as_of:'2022-06-06',source:'real'},result:{error:'测试失败'}})""")
            assert loc("#report-block").is_visible() and loc("#result-error").inner_text()=="测试失败"
            assert loc("#report-limitations").is_hidden() and not loc("#report-limitations").text_content()
            assert loc("#focus").is_hidden() and not loc("#focus").evaluate("e=>e.open")
            assert not loc("#highlights article").count() and not loc("#narrative").text_content()
            assert not loc("#report-md[href],#report-json[href]").count()
            receipts["失败后"]=proof("result-error","narrative","highlights","watch-reading")
            for value in (None,{},[],[None]):
                page.evaluate("""sections=>renderResult({trace_id:'fallback',report_path:'fixture',status:'completed',
                    result:{risk:{alert_level:0},report:{narrative:'旧版说明',reading:{version:'reading-v1',
                    summary:'无效样例',sections}}}})""",value)
                assert loc("#narrative").inner_text()=="旧版说明" and loc("#focus").is_hidden()
            choice("sim-portfolio","")
            assert loc("#report-block").is_hidden() and loc("#position-answer").inner_text()=="未导入持仓"
            source(True)
            sim={"version":"SIM-DESK-V2","scenario":"S02","scenario_name":"左翼异常抬升","strength":"strong"}
            sample.pop("limitations")
            sample["summary"]="【模拟市场】受控展示样例。S02 左翼异常抬升。"
            test={"trace_id":"test-only","report_path":"fixture","status":"completed",
                  "inputs":{"source":"simulated","simulation":sim},
                  "result":{"risk":{"alert_level":3,"simulation":sim},"report":{"reading":sample}}}
            page.evaluate("item=>renderResult(item)",test)
            assert loc("#report-limitations").is_hidden()
            assert "【模拟市场】" in loc("#result-meta").inner_text() and downloads("test-only")
            receipts["模拟报告受控样例"]=proof("result-meta","narrative")
            provider("deepseek")
            mock["hold"]=True
            previous = proof("desk-state","business-tabs","narrative")
            before = calls["POST /api/desk/preview"]
            with page.expect_request(base+"/api/tasks/test-only"):
                loc("#start-task").click()
            page.wait_for_function("active?.id==='test-only' && active.running")
            loc("#source-real").check()
            expect(loc("#start-task")).to_be_disabled()
            mock["waiting"].fulfill(json=test)
            page.wait_for_function("!active.running && active.task?.trace_id==='test-only'")
            assert calls["POST /api/desk/preview"] == before
            assert previous == proof("desk-state","business-tabs","narrative")
            assert downloads("test-only") and loc("#report-block").is_visible()
            receipts["阻止迟到模拟任务"]=proof("desk-state","business-tabs","form-message")
            mock.clear()
            preview()
            assert loc("#report-block").is_hidden() and "2022-06-06" in loc("#desk-state").inner_text()
            loc("#directory > summary").click()
            assert loc("#skill-list [data-scope=analysis] details").count()==6 and loc("#tools [data-scope=analysis] details").count()==4
            loc("#skills-comprehensive summary").click()
            loc('#skills-comprehensive button[title="surface"]').click()
            loc('#skills-surface button[title="risk__assess_market"]').click()
            assert loc("#tools-risk__assess_market[open]").count()==1
            receipts["目录"] = proof("skill-message","gateway-message","skills-surface")
            for w in sizes:
                width(w,"目录宽度")
            loc("#directory > summary").click()
            loc("#archive > summary").click()
            history=loc("#history button")
            receipts["历史回放"] = []
            workspace = proof("desk-state", "business-tabs", "features")
            before = calls["POST /api/desk/preview"]
            for trace in history.evaluate_all("rows=>rows.map(row=>row.dataset.trace)"):
                loc(f'#history [data-trace="{trace}"]').click()
                expect(loc("#report-json")).to_have_attribute("href",f"/api/tasks/{trace}/report.json")
                page.wait_for_function("active?.replay && !active.running")
                assert loc("#trace-id").text_content()==trace
                assert downloads(trace) and loc("#watch-reading").is_hidden()
                assert loc("#report-block").is_visible() and loc("#narrative").text_content()
                assert loc("#start-task").is_disabled()
                assert loc("#replay").is_visible()
                if not receipts["历史回放"]:
                    for w in sizes:
                        width(w,"回放宽度")
                record = proof("replay-state","business-tabs","market-title")
                if "历史叠加" in record["replay-state"]:
                    assert "历史市场风险对照" in record["market-title"]
                receipts["历史回放"].append({"trace-id":trace, "两个下载可见且与任务一致":True,**record})
            if history.count():
                loc("#back-desk").click()
                expect(loc("#start-task")).to_be_enabled()
                assert workspace == proof("desk-state", "business-tabs", "features")
                assert calls["POST /api/desk/preview"] == before
                assert "2022-06-06" in loc("#desk-state").inner_text()
                assert loc("#report-block").is_hidden()
                if receipts["提交拦截"]:
                    assert loc("#start-task").is_enabled()
            assert len(receipts["提交拦截"]) == 4 and not errors
            (out/"实测.json").write_text(json.dumps(receipts,ensure_ascii=False,indent=2),encoding="utf8")
            print("通过",receipts["宽度"],"预览",calls["POST /api/desk/preview"],"历史",history.count())
        except Exception:
            print(errors,proof("preview-error","form-message","desk-state","case-error"),flush=True)
            save("核查")
            raise
        finally:
            browser.close()


def run():
    import yaml

    from run_stack import LocalStack
    from tools.regression.check_t03 import free_ports

    class IsolatedStack(LocalStack):
        # 不调用 run.py 的配置迁移。模型目录与提交在浏览器中使用受控响应。
        def launch(self, name, *args):
            if name == "web":
                args = ("-m", "uvicorn", "riskapp.app:app", "--host", "127.0.0.1",
                        "--port", str(self.web_port))
            super().launch(name, *args)

    qa = os.environ.get("QA_PYTHON") or Path(os.environ["TEMP"])/"option-risk-qa/Scripts/python.exe"
    out = next(path for n in range(1,1000) if not (path:=ROOT/f"var/checks/m12-ui-v{n}").exists())
    out.mkdir(parents=True)
    print(out,flush=True)
    with TemporaryDirectory() as tmp:
        ports = free_ports(6)
        assert not set(ports).intersection({8765, 8770, 8771, 8772, 8773, 8774, 8785})
        config = yaml.safe_load((ROOT/"config/gateway.yaml").read_bytes())
        for port,service in zip(ports,config["services"].values()):
            service["url"] = f"http://127.0.0.1:{port}/mcp"
        cfg=Path(tmp)/"gateway.yaml"
        cfg.write_text(yaml.safe_dump(config),encoding="utf8")
        base=f"http://127.0.0.1:{ports[5]}"
        db = Path(tmp)/"tasks.sqlite3"
        source = ROOT/"var/checks/m08-web-v1/tasks.sqlite3"
        if source.is_file():
            shutil.copyfile(source,db)
        # 只把两个既有验收库的已归档任务合并到临时副本，追踪事件重排自增主键。
        old_desk=ROOT/"var/checks/m11-live-v2/tasks.sqlite3"
        if old_desk.is_file():
            if not db.exists():
                shutil.copyfile(old_desk,db)
            else:
                con = sqlite3.connect(db.as_uri(),uri=True)
                try:
                    con.execute("ATTACH DATABASE ? AS history",(old_desk.as_uri()+"?mode=ro",))
                    con.execute("INSERT INTO tasks SELECT * FROM history.tasks")
                    fields = "trace_id,event_type,status,step_index,service,tool,data_id,summary,elapsed_ms,created_at"
                    con.execute(f"INSERT INTO trace_events ({fields}) SELECT {fields} FROM history.trace_events ORDER BY event_id")
                    con.commit()
                finally:
                    con.close()
        root = Path(tmp)
        market = root / "market"
        (market / "index").mkdir(parents=True)
        for item in (ROOT / "var/market/index").glob("mkt-real-*.json"):
            shutil.copyfile(item, market / "index" / item.name)
            shutil.copyfile(item.parent.parent / item.name, market / item.name)
        if db.exists():
            con = sqlite3.connect(db)
            try:
                for (raw,) in con.execute("SELECT inputs FROM tasks"):
                    ref = json.loads(raw)["data_id"] + ".json"
                    assert Path(ref).name == ref and ref.startswith("mkt-")
                    shutil.copyfile(ROOT / "var/market" / ref, market / ref)
            finally:
                con.close()
        shutil.copytree(ROOT / "var/study_v5", root / "study_v5")
        clean = {k: v for k, v in os.environ.items()
                 if not k.endswith(("_KEY", "_TOKEN", "_PROXY")) and not k.startswith(("RISK", "OPENAI_", "GATEWAY_"))}
        clean.update(RISKAPP_DATA_DIR=tmp, PYTHONDONTWRITEBYTECODE="1", OPENAI_AGENTS_DISABLE_TRACING="1")
        with (patch.dict(os.environ, clean, clear=True), (out/"进程.log").open("w",encoding="utf8") as log,
              IsolatedStack(cfg,ports[4],ports[5],db_path=db,log=log) as stack):
            assert len(stack.children)==6
            subprocess.run([str(qa),"-X","utf8",str(Path(__file__).resolve()),"--browser",base,str(out)],check=True,cwd=ROOT)
            assert all(p.poll() is None for p in stack.children.values())


if __name__=="__main__":
    if len(sys.argv)>1 and sys.argv[1]=="--browser":
        verify(sys.argv[2],Path(sys.argv[3]))
    else:
        run()
