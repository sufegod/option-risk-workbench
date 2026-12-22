"""M08 六进程验证。--live 使用真实模型，普通复查复用本轮隔离任务库与归档。"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from urllib.parse import unquote

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))


def write(path, doc):
    path.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")


def browser_test(url, out, submit):
    from playwright.sync_api import sync_playwright
    proof = {"errors": [], "posts": [], "files": {}, "views": {}}
    tasks = json.loads((out / "tasks.json").read_bytes())
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="msedge", headless=True)
        proof["edge"] = browser.version
        page = browser.new_page(viewport={"width":1440, "height":920}, reduced_motion="reduce")
        page.set_default_timeout(30000)
        page.on("pageerror", lambda err: proof["errors"].append(str(err)))
        page.on("request", lambda req: proof["posts"].append(req.url[len(url):]) if req.method=="POST" else None)
        page.goto(url, wait_until="networkidle",timeout=60000)
        ids = page.locator
        for file in ["index.html", "core/app.js", "analysis/simulation.js", "core/style.css"]:
            raw=page.request.get(url+("/" if file=="index.html" else "/static/"+file)).body()
            assert raw==(ROOT/"riskapp/static"/file).read_bytes()
            proof["files"][file]=hashlib.sha256(raw).hexdigest()
        ids("#sim-link").click()
        ids("#sim-preview").wait_for()
        page.wait_for_function("!document.getElementById('start-task').disabled")
        assert [ids("#sim-"+k).input_value() for k in ("scenario","strength","portfolio")]==["S02","strong","P02"]
        proof["initial"] = ids("#sim-preview").inner_text()
        assert "超限" in proof["initial"]
        if submit:
            with page.expect_response(lambda r:r.url.endswith("/api/tasks") and r.request.method=="POST") as sent:
                ids("#start-task").click()
            assert sent.value.status==202
            tasks["strong"]=sent.value.json()["trace_id"]
            write(out/"tasks.json", tasks)
            page.wait_for_function("['已完成','失败','部分完成'].includes(document.querySelector('#task-status').textContent.trim())",timeout=300000)
            assert ids("#task-status").inner_text().strip()=="已完成",ids("#events").inner_text()[-300:]
        else:
            for name, trace in tasks.items():
                ids("#history button").filter(has_text=trace[:12]).first.click()
                page.wait_for_function("tid => document.querySelector('#trace-id').textContent === tid && !!document.querySelector('#report-json').getAttribute('href')", arg=trace)
                ids("#report-json:visible").wait_for()
                assert trace in ids("#report-json").get_attribute("href")
                report=page.request.get(url+ids("#report-json").get_attribute("href")).json()
                assert report["trace_id"]==trace
                if name!="real":
                    summaries=ids("#sim-impact details > summary")
                    assert summaries.count()==2
                    for summary in summaries.all():
                        summary.click()
                    assert ids("#sim-impact details[open] table:visible").count()==2
                    p=report["portfolio"]
                    rows=ids('#sim-impact table[aria-label="模拟持仓逐笔明细"] tbody tr')
                    groups=ids('#sim-impact table[aria-label="模拟持仓分区贡献"] tbody tr')
                    assert rows.count()==len(p["positions"]) and groups.count()==len(p["buckets"])
                    for row,leg in zip(rows.all(),p["positions"],strict=True):
                        cells=row.locator("td").all_inner_texts()
                        assert leg["contract_id"] in cells[0]
                        assert abs(float(cells[-1].splitlines()[0].replace(",",""))-leg["scenario_pnl"])<=.00501
                    assert all(b["bucket"] in groups.nth(i).inner_text() for i,b in enumerate(p["buckets"]))
                proof["views"][name] = {key:ids("#"+key).inner_text() for key in
                    ("task-details","skills","events","risk-level","triggers","case-status","sim-impact","result-meta","calibration",
                     "features","quality","narrative")}
                view=proof["views"][name]
                assert ids("#narrative").text_content()==report["narrative"]
                assert ids("#features tr").count()==len(report["features"])==5
                if name in ("strong","hedge","missing"):
                    assert all(s in view["features"] for s in ("30D","25Δ 认沽","K 2.91","2026-12-13"))
                if name=="real":
                    assert not ids("#sim-impact").is_visible()
                else:
                    assert "模拟" in view["result-meta"] and ids("#sim-impact").is_visible()
                    assert ("临时试算" if name=="hedge" else "标准用例") in view["sim-impact"]
                    if name=="missing":
                        assert "降级" in view["result-meta"]
                if name in ("strong","hedge","missing"):
                    ids("#result").screenshot(path=str(out/f"{name}_result.png"))
        write(out/("submit.json" if submit else "replay.json"),proof)
        assert proof["errors"]==[]
        assert proof["posts"].count("/api/tasks")==int(submit)
        browser.close()


def validate(http, out, name, trace):
    base="/api/tasks/"+trace
    def get(path):
        return http.get(path).raise_for_status()
    end=time.monotonic()+330
    while time.monotonic()<end:
        task=get(base).json()
        if task["status"] not in ("running","queued"):
            break
        time.sleep(1)
    assert task["status"]=="completed", (name,task["result"].get("error"))
    events=get(base+"/timeline").json()
    result=task["result"]
    risk=result["risk"]
    refs=task["inputs"]
    doc=get("/api/snapshots/"+refs["data_id"]).json()
    raw=get(base+"/report.json")
    text=get(base+"/report.md")
    report=raw.json()
    md=text.content.decode("utf-8").replace("\r\n","\n")
    assert result["report"]==report and report["data_id"]==doc["data_id"] and report["trace_id"]==trace
    for k in ("features","portfolio","alert_level","triggers","quality_flags","evidence_ref"):
        assert report[k]==risk[k]
    assert len(risk["features"])==5 and report["rule_version"]=="50etf-daily-v5"
    extracted=[(e["service"],e["status"]) for e in events if e["event_type"]=="tool"]
    expected=["market","risk"]+(["case"] if risk["alert_level"] else [])+["report"]
    assert extracted==[(service,"ok") for service in expected],extracted
    assert all(m["data_id"].startswith("mkt-"+doc["source"]+"-") and m["as_of"]<doc["as_of"]
               for m in report["case"]["matches"])
    assert report["narrative"] in md and report["evidence_ref"] in md
    assert report["analysis"]["skills"]==result["skills"]
    p=report["portfolio"]
    if name!="real":
        sim=report["simulation"]
        assert sim==risk["simulation"] and "portfolio" in result["skills"]
        assert report["source"]==p["source"]==sim["source"]=="simulated"
        assert all(sim[k]==doc["simulation"][k]==refs["simulation"][k] for k in ("portfolio","scenario","strength","custom"))
        assert sim["custom"]==(name=="hedge")
        assert sim["check"] is None if name=="hedge" else sim["check"]["passed"]
        assert (risk["alert_level"],p["status"])=={"strong":(3,"breach"),"hedge":(3,"normal"),
               "missing":(3,"normal"),"normal":(0,"normal")}[name]
        assert "【模拟测试】" in md and "【模拟持仓】" in md and "【模拟数据】" in md
        assert ("【降级数据】" in md)==sim["degraded"]==(name=="missing")
        for r in (raw,text):
            filename=unquote(r.headers["content-disposition"])
            assert "【模拟测试】" in filename
            assert ("【降级数据】" in filename)==(name=="missing")
        assert all(x["contract_id"] in md for x in p["positions"])
        assert f'{p["scenario_pnl"]:,.2f}' in md
        assert (name=="hedge")==("临时试算" in md)
    else:
        assert doc["source"]=="real" and "simulation" not in report
        assert report["triggers"]==["rr25_change"] and p["scenario_pnl"] is None
    outdoc={"trace":trace, "snapshot":doc["data_id"], "source":doc["source"], "report_path":task["report_path"],
            "status":task["status"], "model":report["analysis"]["requested_model"], "effort":report["analysis"]["reasoning_effort"],
            "tools":extracted,"skills":result["skill_reasons"], "case":report["case"]["status"],
            "simulation":report.get("simulation"),"position_status":p.get("status"),"pnl":p["scenario_pnl"],
            "grade":report["alert_level"],"triggers":report["triggers"],"quality":report["quality_flags"],
            "download_names":[unquote(r.headers.get("content-disposition","")) for r in (raw,text)],
            "feature_hash":hashlib.sha256(json.dumps(report["features"],sort_keys=True).encode()).hexdigest(),
            "md_sha256":hashlib.sha256(text.content).hexdigest(),"json_sha256":hashlib.sha256(raw.content).hexdigest()}
    print(name,trace,task["status"],outdoc["grade"],outdoc["position_status"],flush=True)
    return outdoc


def check(folder, live):
    import httpx
    import yaml
    from run_stack import LocalStack
    from tools.regression.check_t03 import free_ports
    from riskapp.market.snapshots import list_snapshots
    folder.mkdir(exist_ok=True,parents=True)
    task_file=folder/"tasks.json"
    if not task_file.exists():
        if not live:
            raise ValueError("首次核验请指定 --live 和独立目录")
        write(task_file,{})
    qa=os.getenv("QA_PYTHON") or str(Path(os.environ["TEMP"])/"option-risk-qa/Scripts/python.exe")
    ports=free_ports(6)
    config=yaml.safe_load((ROOT/"config/gateway.yaml").read_text(encoding="utf8"))
    for r,port in zip(config["services"].values(),ports):
        r["url"]=f"http://127.0.0.1:{port}/mcp"
    cfg=folder/"gateway.yaml"
    cfg.write_text(yaml.safe_dump(config),encoding="utf8")
    url=f"http://127.0.0.1:{ports[5]}"
    with (folder/"stack.log").open("a",encoding="utf-8") as log, LocalStack(
            cfg,ports[4],ports[5],db_path=folder/"tasks.sqlite3",log=log) as stack, httpx.Client(
                base_url=url,trust_env=False,timeout=50) as http:
        meta={"processes":{s:c.pid for s,c in stack.children.items()},"checks":{}}
        tasks=json.loads(task_file.read_bytes())
        def drive(action):
            return subprocess.run([qa,"-X","utf8",__file__,str(folder),"--browser",url,action],timeout=410,check=True)
        if live and "strong" not in tasks:
            drive("submit")
            tasks=json.loads(task_file.read_bytes())
        for name,selection in {
            "missing":dict(scenario="S09",portfolio="P01"),
            "normal":dict(scenario="S01",portfolio="P01"),
            "hedge":dict(scenario="S02",strength="strong",portfolio="P02",quantities=[-300,-800,-600,-400,1500,100]),
            "real":None}.items():
            if name in tasks or not live:
                continue
            if selection:
                data_id=http.post("/api/simulation/snapshot",json=selection).raise_for_status().json()["data_id"]
            else:
                data_id=list_snapshots(as_of="2026-11-27",source="real")[-1]["data_id"]
            body={"data_id":data_id,"provider":"deepseek","model":"deepseek-flash","reasoning_effort":"low",
                  "goal":"请解释曲面异常及模拟持仓影响。" if name=="hedge" else ""}
            tasks[name]=http.post("/api/tasks",json=body).raise_for_status().json()["trace_id"]
            write(task_file,tasks)
        for name,trace in tasks.items():
            meta["checks"][name]=validate(http,folder,name,trace)
            write(folder/"result.json",meta)
        assert len(tasks)==5 and meta["checks"]["strong"]["feature_hash"]==meta["checks"]["hedge"]["feature_hash"]
        drive("replay")
        meta["passed"]=True
        write(folder/"result.json",meta)


if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("folder",type=Path)
    p.add_argument("--live",action="store_true")
    p.add_argument("--browser",nargs=2)
    a=p.parse_args()
    if a.browser:
        browser_test(a.browser[0],a.folder,a.browser[1]=="submit")
    else:
        check(a.folder.resolve(),a.live)
