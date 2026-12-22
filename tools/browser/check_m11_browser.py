"""新版 Edge 端到端。--live 首次点击提交，之后仅使用隔离库回放。"""
if not __package__:
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from hashlib import sha256
import argparse
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from urllib.parse import unquote

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))


def write(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf8")


def drive(url, folder, live, legacy):
    from playwright.sync_api import sync_playwright
    proof = {"posts": [], "errors": [], "files": {}, "records": []}
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="msedge", headless=True)
        proof["version"] = browser.version
        page = browser.new_page(viewport={"width":1440, "height":940}, reduced_motion="reduce")
        page.set_default_timeout(26000)
        page.on("pageerror", lambda exc:proof["errors"].append(str(exc)))
        page.on("request", lambda req:proof["posts"].append(req.url[len(url):]) if req.method=="POST" else None)
        page.goto(url,wait_until="domcontentloaded")
        loc = page.locator
        def ready():
            loc('#result[data-ready="true"]').wait_for()
        def note(*ids):
            return {i:loc("#"+i).inner_text() for i in ids}
        ready()
        for f in ("index.html","core/style.css","core/app.js","analysis/simulation.js"):
            resp = page.request.get(url+("/" if f=="index.html" else "/static/"+f))
            assert resp.body() == (ROOT / "riskapp/static" / f).read_bytes()
            proof["files"][f] = sha256(resp.body()).hexdigest()
        assert loc("#sim-link,#sample,#mode").count()==0
        assert loc("#sim-portfolio").input_value()==loc("#sim-scenario").input_value()==""
        trace_file=folder/"browser-id.json"
        start = live and not trace_file.exists()
        if not legacy:
            loc("#sim-portfolio").select_option("P02")
            ready()
            loc("#sim-scenario").select_option("S02")
            ready()
            assert loc("#sim-strength").input_value()=="strong"
            proof["before"]=note("desk-state","market-answer","position-answer","cases-answer","features")
            assert "不利" in proof["before"]["position-answer"]
            loc("#tab-position").click()
            loc("#sim-edit").click()
            loc("#sim-lines input").nth(4).fill("4500")
            loc("#sim-apply").click()
            ready()
            proof["hedged"]=note("desk-state","market-answer","position-answer","sim-preview","sim-lines")
            assert "有利" in proof["hedged"]["position-answer"]
            assert proof["hedged"]["market-answer"]==proof["before"]["market-answer"]
            if start:
                with page.expect_response(lambda r:r.url.endswith("/api/tasks") and r.request.method=="POST") as sent:
                    loc("#start-task").click()
                assert sent.value.status==202
                trace = sent.value.json()["trace_id"]
                write(trace_file, {"trace":trace,"request":sent.value.request.post_data_json,
                                   "status":sent.value.status,"files":proof["files"]})
                page.wait_for_function("['已完成','失败','部分完成'].includes(document.querySelector('#task-status').textContent.trim())",timeout=280000)
                assert loc("#task-status").inner_text()=="已完成",note("result-error","events")
                loc("#report-json:visible").wait_for()
            submitted=json.loads(trace_file.read_bytes())
            trace=submitted["trace"]
            result=page.request.get(url+"/api/tasks/"+trace).json()
            assert result["inputs"]["workbench"]["quantities"]==[-300,-800,-600,-400,4500,100]
            assert result["status"]=="completed" and result["result"]["risk"]["portfolio"]["scenario_pnl"] is None
            assert "有利" in result["result"]["risk"]["portfolio"]["status"]
            proof["submitted"]=submitted
            proof["timeline"]=page.request.get(url+"/api/tasks/"+trace+"/timeline").json()
            write(folder/"browser-task.json",result)
            page.reload(wait_until="domcontentloaded")
            ready()
        items=page.request.get(url+"/api/tasks").json()
        assert items
        loc("#archive > summary").click()
        for item in items:
            trace=item["trace_id"]
            loc("#history button").filter(has_text=trace).first.click()
            page.wait_for_function("id=>document.querySelector('#trace-id').textContent===id && !['运行中','排队中'].includes(document.querySelector('#task-status').textContent) && document.querySelector('#result').dataset.ready==='true'",arg=trace)
            if item.get("report_path"):
                page.wait_for_function("id=>document.querySelector('#report-json').getAttribute('href')?.includes(id)",arg=trace)
                doc=page.request.get(url+loc("#report-json").get_attribute("href"))
                md=page.request.get(url+loc("#report-md").get_attribute("href"))
                assert doc.ok and md.ok and doc.json()["trace_id"]==trace
                rr=doc.json()
                assert rr["narrative"] in md.text().replace("\r\n","\n")
                if not legacy:
                    assert all("【模拟持仓】【模拟叠加】" in unquote(x.headers["content-disposition"]) for x in (doc,md))
                    assert rr["workbench"]==result["inputs"]["workbench"] and rr["scenario"]["alert_level"]==3
                    assert rr["alert_level"]==2 and rr["portfolio"]==result["result"]["risk"]["portfolio"]
                    for field in ("focus","execution"):
                        if not loc("#"+field).evaluate("el=>el.open"):
                            loc("#"+field+" > summary").click()
                    proof["report"]=note("result-meta","narrative","highlights","events","skills","task-details")
                    assert all(proof["report"].values())
                    assert all(section["text"] in loc("#highlights").text_content()
                               for section in rr["analysis"]["highlights"])
                    loc("#tab-position").click()
                    proof["restored"]=note("position-answer","sim-lines","desk-state")
                    assert "4,500" in proof["restored"]["sim-lines"] or "4500" in proof["restored"]["sim-lines"]
                    loc("#position-panel").screenshot(path=str(folder/"模拟持仓回放.png"))
                    loc("#tab-cases").click()
                    proof["cases"]=note("case-status","cases")
                    loc("#tab-market").click()
                    proof["market"]=note("source-badge","features")
                    loc("#market-panel").screenshot(path=str(folder/"市场对照回放.png"))
            proof["records"].append([item["status"],item["inputs"]["as_of"],loc("#market-answer").inner_text()])
        assert proof["posts"].count("/api/tasks")==int(start) and not proof["errors"],proof["errors"]
        write(folder/("submit.json" if start else "replay.json"),proof)
        print("已核对",len(items),"条任务，提交",int(start),"条，浏览器脚本异常",proof["errors"])
        browser.close()


def main(folder, live, source):
    from tools.regression.check_m11 import isolated
    folder.mkdir(exist_ok=True,parents=True)
    db=folder/"tasks.sqlite3"
    if source:
        assert source.is_file() and not live and source.resolve()!=db.resolve()
        if not db.exists():
            with sqlite3.connect(source.resolve().as_uri()+"?mode=ro",uri=True) as src, sqlite3.connect(db) as dst:
                src.backup(dst)
    elif not live and not (folder/"browser-id.json").is_file():
        raise ValueError("首次使用需 --live 或 --copy-db")
    qa=os.getenv("QA_PYTHON") or str(Path(os.environ["TEMP"])/"option-risk-qa/Scripts/python.exe")
    with isolated(folder) as (http,stack):
        write(folder/"processes.json",{k:p.pid for k,p in stack.children.items()})
        args=[qa,"-X","utf8",__file__,str(folder),"--browser",str(http.base_url).rstrip("/")]
        if live:
            args+=["--live"]
        if source:
            args+=["--copy-db",str(source)]
        subprocess.run(args,timeout=420,check=True)


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder",type=Path)
    parser.add_argument("--copy-db",type=Path)
    parser.add_argument("--live",action="store_true")
    parser.add_argument("--browser")
    a=parser.parse_args()
    if a.browser:
        drive(a.browser,a.folder,a.live,a.copy_db)
    else:
        main(a.folder.resolve(),a.live,a.copy_db)
