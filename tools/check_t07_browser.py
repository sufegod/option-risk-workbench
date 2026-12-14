"""用已安装的 Chromium 浏览器从本地页面提交任务，保存首演截图与 SSE 摘录。"""
import json
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

def run(base, data_id, folder):
    folder=Path(folder)
    folder.mkdir(exist_ok=True,parents=True)
    with sync_playwright() as api:
        browser=api.chromium.launch(channel="msedge",headless=True)
        page=browser.new_page(viewport={"width":1440,"height":1000},device_scale_factor=1)
        cdp=page.context.new_cdp_session(page)
        frames=[]
        cdp.on("Network.eventSourceMessageReceived",lambda event: frames.append({"type":event["eventName"],"id":event.get("eventId"),"data":json.loads(event["data"])}))
        cdp.send("Network.enable")
        errors=[]
        page.on("pageerror",lambda err:errors.append(str(err)))
        page.goto(base,wait_until="domcontentloaded",timeout=40000)
        page.locator("#sim-link").click()
        page.locator("#sim-preview").wait_for(timeout=40000)
        page.wait_for_function("!document.querySelector('#start-task').disabled", timeout=40000)
        assert [page.input_value("#sim-"+k) for k in ("scenario","strength","portfolio")] == ["S02","strong","P02"]
        trade_date=data_id.split("-")[2]; day=f"{trade_date[:4]}-{trade_date[4:6]}-{trade_date[6:]}"
        page.select_option("#provider","deepseek")
        assert page.locator("#mode").count()==0 and page.input_value("#goal")==""
        assert page.locator('input[name=reasoning_effort]:checked').input_value()=="high"
        assert page.locator("#model").input_value()=="deepseek-flash"
        page.wait_for_function("document.querySelector('#chart-caption').textContent.includes('合约')",timeout=20000)
        page.screenshot(path=str(folder/"工作台.png"))
        with page.expect_response(lambda r:r.url.endswith('/api/tasks') and r.request.method=="POST",timeout=30000) as sent:
            page.click("#start-task")
        trace=sent.value.json()["trace_id"]
        resultpage=base.rstrip("/")+"/api/tasks/"+trace
        log={"trace_id":trace,"version":browser.version,"post_status":sent.value.status,
             "selected_data_id":data_id,"selected_as_of":day}
        def persist():
            (folder/"browser.json").write_text(json.dumps(log,ensure_ascii=False,indent=2),encoding="utf8")
        persist()
        page.wait_for_function("['已完成','部分完成','失败'].includes(document.querySelector('#task-status').textContent.trim())",timeout=210000)
        task=page.request.get(resultpage).json()
        assert task["status"]=="completed", (task["status"],task["result"].get("error"))
        page.wait_for_selector("#report-json:visible",timeout=20000)
        page.locator("#execution").screenshot(path=str(folder/"执行记录.png"))
        page.locator("#result").screenshot(path=str(folder/"量化与报告.png"))
        log["dom"]={id:page.locator("#"+id).inner_text() for id in ["source-badge","task-status","trace-id","events","plan","risk-level","triggers","features","case-status","portfolio","narrative"]}
        log["report_response"]={}
        for selector in ["report-json","report-md","result-snapshot"]:
            path=page.locator("#"+selector).get_attribute("href")
            resp=page.request.get(base.rstrip("/")+path)
            log["report_response"][selector]={"path":path,"http":resp.status,"bytes":len(resp.body())}
            assert resp.ok
        page.reload(wait_until="domcontentloaded")
        history=page.locator("#history button").filter(has_text=trace)
        history.click(timeout=25000)
        page.wait_for_selector("#result-snapshot:visible")
        assert data_id in page.locator("#result-snapshot").get_attribute("href")
        log["history_lookup"]={"trace":page.locator("#trace-id").inner_text(),"data_id":data_id,"grade":page.locator("#risk-level").inner_text()}
        log["frames"]=frames
        log["page_errors"]=errors
        persist()
        assert {f["type"] for f in frames}>={"trace","done"}
        assert any(f["data"].get("event_type")=="tool" and f["data"].get("service") for f in frames if f["type"]=="trace")
        assert "模拟" in log["dom"]["source-badge"] and not errors
        browser.close()


def inspect_real_report(base, trace, folder):
    """从真实任务的历史入口打开报告，逐字核对网页与两种归档。"""
    folder = Path(folder)
    with sync_playwright() as api:
        browser = api.chromium.launch(channel="msedge", headless=True)
        page = browser.new_page(viewport={"width": 1440, "height": 1000}, device_scale_factor=1)
        errors = []
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.goto(base, wait_until="domcontentloaded")
        page.locator("#history button").filter(has_text=trace).click(timeout=25000)
        page.locator("#report-json:visible").wait_for(timeout=25000)
        paths = {name: page.locator("#" + name).get_attribute("href") for name in ("report-json", "report-md")}
        responses = {k: page.request.get(base.rstrip("/") + v) for k, v in paths.items()}
        assert all(r.ok for r in responses.values())
        report = responses["report-json"].json()
        markdown = responses["report-md"].body().decode("utf-8").replace("\r\n", "\n")
        displayed = page.locator("#narrative").text_content()
        assert page.locator("#narrative").is_visible() and page.locator("#trace-id").inner_text() == trace
        assert report["trace_id"] == trace and report["source"] == "real" and not errors
        assert displayed == report["narrative"] and displayed in markdown
        assert "真实市场" in displayed and report["rule_version"]=="50etf-daily-v4" and report["triggers"]
        assert "第1.0百分位" not in displayed and "第1.0百分位" not in markdown
        page.locator("#result").screenshot(path=str(folder / "真实预警报告.png"))
        evidence = {"trace_id": trace, "data_id": report["data_id"], "source": report["source"],
                    "narrative": displayed, "page_matches_json_and_markdown": True,
                    "paths": paths, "page_errors": errors, "version": browser.version}
        (folder / "real_browser.json").write_text(json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8")
        browser.close()


if __name__=="__main__":
    _,action,url,ref,path=sys.argv
    if action == "submit":
        run(url, ref, path)
    elif action == "inspect-real":
        inspect_real_report(url, ref, path)
    else:
        raise SystemExit("请指定 submit 或 inspect-real。")

