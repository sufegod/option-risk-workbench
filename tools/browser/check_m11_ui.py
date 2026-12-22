"""M09 至 M11 统一工作台验收，在隔离端口使用真实行情，只拦截外部模型任务提交。"""
if not __package__:
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from collections import Counter
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))


def verify(base, out):
    from playwright.sync_api import sync_playwright

    receipts = {"错误": [], "统计": Counter(), "宽度": {}, "静态文件": {}, "提交拦截": [],
                "说明":"真实六进程服务及行情，历史任务使用旧库副本。只拦截运行按钮的模型任务提交，返回受控的 409。"}
    errors, calls = receipts["错误"], receipts["统计"]

    def route(req):
        r = req.request
        path = r.url[len(base):].split("?")[0]
        if r.url.startswith(base + "/"):
            calls[r.method+" "+path] += 1
            if r.method == "GET" or (r.method == "POST" and path == "/api/desk/preview"):
                return req.continue_()
            if r.method == "POST" and path == "/api/tasks":
                receipts["提交拦截"].append(r.post_data_json)
                return req.fulfill(status=409, json={"detail":"验收已截获请求"})
        errors.append("非预期调用")
        return req.abort()

    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="msedge", headless=True)
        receipts["Edge"] = browser.version
        page = browser.new_page(viewport={"width":1366,"height":810}, reduced_motion="reduce", service_workers="block")
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.route("**/*", route)
        page.set_default_timeout(45000)
        loc = page.locator

        def save(name):
            page.screenshot(path=str(out/f"{name}.png"), full_page=True, animations="disabled")

        def proof(*items):
            return {k: loc("#"+k).inner_text() for k in items}

        def wait():
            loc('#result[data-ready="true"]').wait_for()
            assert not errors, errors

        def choice(name, value):
            loc("#"+name).select_option(value)
            wait()

        def width(w, section="宽度"):
            page.set_viewport_size({"width":w,"height":900})
            actual = page.evaluate("document.documentElement.scrollWidth")
            assert actual <= w,(actual,w)
            receipts.setdefault(section, {})[w] = actual

        try:
            page.goto(base,wait_until="networkidle")
            wait()
            for file in ["index.html","core/style.css","analysis/simulation.js","core/app.js"]:
                raw = page.request.get(base+("/" if file=="index.html" else "/static/"+file)).body()
                assert raw == (ROOT/"riskapp/static"/file).read_bytes()
                receipts["静态文件"][file] = sha256(raw).hexdigest()
            assert not loc("#sample, #sim-link, #simulation, #mode").count()
            assert not loc("#sim-portfolio").input_value() and not loc("#sim-scenario").input_value()
            assert loc("#features tr").count() == 5
            first = proof("desk-state","business-tabs","features","triggers")
            receipts["初始"] = first
            save("01_交易日")
            options = {}
            for kind, expected in (("portfolio", [f"P0{i}" for i in range(1,9)]),
                                   ("scenario", [f"S0{i}" for i in range(2,9)])):
                values = loc("#sim-"+kind+" option").evaluate_all("a=>a.map(o=>o.value)")
                assert values == ["", *expected], values
                options[kind] = values
            receipts["模拟目录"] = options
            loc("#tab-position").click()
            receipts["空持仓"] = proof("position-answer","sim-preview")
            assert "未导入持仓" in loc("#sim-preview").inner_text() and loc("#sim-edit").is_hidden()
            choice("sim-scenario","S02")
            receipts["仅叠加"] = proof("business-tabs","sim-preview","desk-state")
            assert "2 级 → 假设 3 级" in loc("#market-answer").inner_text()
            assert "未导入持仓" in loc("#sim-preview").inner_text() and not loc("#sim-lines tr").count()
            choice("sim-scenario","")
            loc("#tab-market").click()
            receipts["清除独立叠加"] = proof("business-tabs","features","desk-state")
            assert loc("#features").inner_text()==first["features"]
            choice("trade-day","23")
            choice("sim-portfolio","P05")
            choice("sim-scenario","S04")
            choice("sim-strength","medium")
            receipts["证据不足"] = proof("business-tabs","features","source-badge","quality","desk-state","triggers")
            assert "不可评估 → 假设 不可评估" in loc("#market-answer").inner_text()
            assert "【降级数据】市场、情景" in loc("#source-badge").inner_text()
            assert "净方向不利" in loc("#position-answer").inner_text()
            assert loc("#features tr").count()==5 and "部分目标合约缺少 IV" in loc("#quality").inner_text()
            assert "scenario_" not in loc("#quality").inner_text()
            save("06_等级缺证")
            choice("sim-scenario","")
            choice("trade-day","30")
            choice("sim-portfolio","P02")
            assert loc("#features").inner_text() == first["features"]
            choice("sim-scenario","S02")
            assert "持续 · 加剧" in loc("#features").inner_text()
            assert "12" in loc("#source-badge").inner_text()
            assert "净方向不利" in loc("#position-answer").inner_text()
            assert "交易日基准" in loc("#market-panel").inner_text()
            receipts["叠加"] = proof("business-tabs","features","source-badge","scenario-info","chart-caption")
            receipts["叠加"]["曲线"] = loc("#iv-chart").get_attribute("aria-label")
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
            loc("#sim-edit").click()
            loc("#sim-lines input").nth(4).fill("4500")
            loc("#sim-apply").click()
            wait()
            loc("#sim-preview summary").click()
            loc("#sim-lines summary").click()
            receipts["抵销"] = proof("business-tabs","sim-preview","sim-lines")
            assert "净方向有利" in loc("#position-answer").inner_text()
            for text in ["抵销 51.4%","抵销 50.6%","Vega 冲击单位未核准"]:
                assert text in loc("#sim-preview").inner_text()
            assert "绝对 Gamma 占比" in loc("#sim-lines").inner_text()
            for w in [1440,1024,900,768,390,320,1366]:
                width(w,"持仓宽度")
            save("07_抵销依据")
            loc("#sim-edit").click()
            assert loc("#start-task").is_disabled()
            loc("#sim-lines input").nth(4).fill("1500")
            loc("#sim-apply").click()
            wait()
            assert "+1,500" in loc("#sim-lines").inner_text()
            receipts["调整"] = proof("desk-state","sim-preview","sim-lines")
            loc("#tab-market").click()
            assert loc("#features").inner_text()==receipts["叠加"]["features"]
            choice("sim-scenario","S03")
            receipts["右翼"] = proof("business-tabs","source-badge")
            choice("sim-scenario","S06")
            loc("#tab-position").click()
            assert "情景净 Vega" in loc("#sim-preview").inner_text()
            receipts["敏感度情景"] = proof("business-tabs","sim-preview")
            choice("sim-scenario","")
            loc("#tab-market").click()
            assert loc("#features").inner_text()==first["features"]
            choice("sim-scenario","S02")
            choice("sim-strength","light")
            receipts["轻度"] = proof("source-badge","market-answer")
            choice("sim-strength","medium")
            receipts["中度"] = proof("source-badge","market-answer")
            loc("#tab-cases").click()
            rows=loc("#case-results button")
            rows.first.wait_for()
            receipts["自动检索"] = proof("case-status","cases")
            for w in [1440,1024,900,768,390,320,1366]:
                width(w,"案例宽度")
            loc("#case-next").click()
            loc("#case-total",has_text="11–20 / 358").wait_for()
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
            loc("#case-total",has_text="1–10 / 358").wait_for()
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
            wait()
            assert chosen in loc("#desk-state").inner_text() and loc("#sim-scenario").input_value()==""
            assert loc("#sim-portfolio").input_value()=="P02" and loc("#sim-custom").is_visible()
            loc("#tab-position").click()
            assert "+1,500" in loc("#sim-lines").inner_text()
            receipts["案例复盘"] = proof("desk-state","portfolio-title","sim-lines")
            loc("#sim-reset").click()
            wait()
            assert loc("#sim-custom").is_hidden()
            choice("trade-year","2022")
            choice("trade-month","06")
            choice("trade-day","06")
            loc("#tab-cases").click()
            assert "无预警" in loc("#case-status").inner_text()
            receipts["无预警"] = proof("desk-state","cases","case-status","case-total")
            choice("sim-scenario","S02")
            receipts["原日零级叠加"] = proof("desk-state","business-tabs","cases","case-status")
            assert "0 级 → 假设 3 级" in loc("#market-answer").inner_text()
            assert "无预警" in loc("#case-status").inner_text()
            choice("sim-scenario","")
            choice("trade-month","01")
            choice("trade-day","26")
            choice("sim-portfolio","P05")
            loc("#tab-market").click()
            assert "【降级数据】持仓" in loc("#source-badge").inner_text()
            receipts["持仓降级"] = proof("source-badge","position-answer","desk-state")
            loc("#tab-position").click()
            assert "6 / 8" in loc("#portfolio-title").inner_text()
            receipts["持仓降级"].update(proof("portfolio-title","sim-preview"))
            assert "核对缺失项" in loc("#sim-preview").inner_text()
            assert "查看净敏感度" not in loc("#sim-preview").inner_text()
            choice("trade-month","06")
            choice("trade-day","06")
            choice("sim-portfolio","P02")
            loc("#tab-cases").click()
            assert not receipts["提交拦截"]
            loc("#settings summary").click()
            receipts["设置"] = proof("settings")
            assert not loc("#goal").input_value()
            if loc("#start-task").is_enabled():
                loc("#start-task").click()
                loc("#form-message",has_text="截获").wait_for()
                assert len(receipts["提交拦截"])==1
                body = receipts["提交拦截"][0]
                assert "20220606" in body["data_id"] and body["workbench"]["portfolio"]=="P02"
                assert not body["workbench"]["scenario"] and not body["workbench"]["quantities"]
            loc("#directory > summary").click()
            assert loc("#skill-list [data-scope=analysis] details").count()==6 and loc("#tools [data-scope=analysis] details").count()==4
            loc("#skills-comprehensive summary").click()
            loc('#skills-comprehensive button[title="surface"]').click()
            loc('#skills-surface button[title="risk__assess_market"]').click()
            assert loc("#tools-risk__assess_market[open]").count()==1
            receipts["目录"] = proof("skill-message","gateway-message","skills-surface")
            loc("#directory > summary").click()
            loc("#archive > summary").click()
            history=loc("#history button")
            receipts["历史回放"] = []
            for item in history.all():
                trace=item.get_attribute("data-trace")
                item.click()
                wait()
                assert loc("#trace-id").text_content()==trace
                assert trace in loc("#report-md").get_attribute("href")
                receipts["历史回放"].append({"trace-id":trace,**proof("replay-state","business-tabs")})
            if history.count():
                loc("#back-desk").click()
                wait()
                assert "2022-06-06" in loc("#desk-state").inner_text()
            assert not errors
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

    qa = os.environ.get("QA_PYTHON") or Path(os.environ["TEMP"])/"option-risk-qa/Scripts/python.exe"
    out = next(path for n in range(1,1000) if not (path:=ROOT/f"var/checks/m11-ui-v{n}").exists())
    out.mkdir(parents=True)
    print(out,flush=True)
    with TemporaryDirectory() as tmp:
        ports = free_ports(6)
        assert not set(ports).intersection({8765,8785})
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
        with (out/"进程.log").open("w",encoding="utf8") as log, LocalStack(cfg,ports[4],ports[5],db_path=db,log=log) as stack:
            assert len(stack.children)==6
            subprocess.run([str(qa),"-X","utf8",str(Path(__file__).resolve()),"--browser",base,str(out)],check=True,cwd=ROOT)
            assert all(p.poll() is None for p in stack.children.values())


if __name__=="__main__":
    if len(sys.argv)>1 and sys.argv[1]=="--browser":
        verify(sys.argv[2],Path(sys.argv[3]))
    else:
        run()
