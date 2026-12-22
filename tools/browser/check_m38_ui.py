"""M37 / M38 只读归档、脱敏实测事件与隔离浏览器断言。仅调用前端函数，不模拟键鼠。"""
if not __package__:
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from tools.support.assets import static_file
import json
import re
import hashlib
from datetime import datetime, timedelta
from pathlib import Path
from time import monotonic
from urllib.parse import urlsplit

from tools.browser.check_m39_ui import BASE, CURRENT, ROOT, STATIC, fixtures
from riskapp.qa.calculations import history as qa_history
from riskapp.qa.records import timeline as qa_timeline
from riskapp.qa import orchestrator as report_qa
from riskapp.reports.archive import data_root

CHECKS = ROOT / "var/checks"
DAY = "2026-12-18"
PARAMS = dict(period="sessions", count=5, operation="diagnose", metrics=["rr25_change"], window="around", anchor=DAY)
ARCHIVE = "05042739b87d2e992ece73d8b3dc2551b6e09203931196b0ddc8af3d3307fd51"


def prepared():
    record = json.loads((CHECKS/"M37_M39_链路_v1.json").read_bytes())
    report = json.loads((data_root() / "reports" / ARCHIVE / "report.json").read_bytes())
    assert report["as_of"] == DAY and report["workbench"]["portfolio"] == "P05"
    stats = qa_history.history_stats(report, PARAMS)
    assert stats["facts"]["缺失日期"] == "2026-12-17、2026-12-18" and stats["facts"]["有效日"] == 4
    row = {k:record[k] for k in ("execution","timeline","answer","status")}
    row.update(request_id="chain", question="12月18日前后几天为什么无法计算 RR25 偏斜变化？", display=[stats])
    assert len(row["timeline"]) == 18

    # 直接执行同一份报告的同版专业规则选择，不返回技能正文。
    raw, versions = [], {}
    token = qa_timeline.begin(monotonic(),raw)
    try:
        skill = report_qa._skill("report_qa")
        qa_timeline.skill(skill.name,skill.version)
        versions[skill.name] = skill.version
        assert report_qa._rules(report, ["portfolio", "case_review"], versions)
    finally:
        qa_timeline.end(token)
    public = qa_timeline.public_timeline(raw)
    assert [e["kind"] for e in public] == ["skill","rule","rule"]
    skills = [{"id":k, "version":v} for k,v in versions.items()]
    rule = dict(request_id="rule", question="核对专业规则", status="answered", timeline=public,execution={"skills":skills})
    legacy = dict(request_id="legacy", question="旧轮次",status="answered",steps=[{"label":"核对报告与快照","ms":15}])

    # 对照组，模型超时未记录耗时、用量，另一个网关请求实测为零毫秒。
    def recent(name, code, state, **kw):
        line = qa_timeline.public_timeline([dict(code=code,state=state,ms=15,at=public[0]["at"],**kw)])
        return dict(request_id=name,status="failed",question=name,timeline=line,
                    execution=dict(outcome="failed",total_tokens=None,elapsed_ms=None))
    timeout = recent("timeout","plan","timeout",call_index=0)
    timeout["execution"]["calls"] = [dict(stage="plan",status="timeout",latency_ms=None,total_tokens=None)]
    denied = recent("denied","receive","denied",action="history")
    zero = recent("zero","receive","denied",action="history",elapsed_ms=0)
    return [row,rule,legacy,timeout,denied,zero]


def as_time(ms):
    return f"{ms} ms" if ms < 1000 else f"{ms/1000:g} 秒"


def run():
    from playwright.sync_api import sync_playwright
    examples = prepared()
    chain = examples[0]
    proof = {"范围":"实测链路 v1 公开投影、同日同报告只读逐日复算。浏览器请求均拦截，异常与中段/全缺失对照为人工构造。"}
    data, _ = fixtures()
    task = data["/api/tasks/"+CURRENT]
    task["inputs"].update(as_of=DAY,provider="gemini",provider_name="Google Gemini",model="gemini-4-neon",
                          model_name="Gemini 4 Neon",workbench={"portfolio":"P05"})
    errors = []

    def intercept(route):
        url = urlsplit(route.request.url)
        assert route.request.method == "GET" and route.request.url.startswith(BASE+"/")
        if url.path == "/":
            return route.fulfill(path=STATIC/"index.html")
        if url.path.startswith("/static/"):
            return route.fulfill(path=static_file(STATIC, url.path))
        if url.path == "/api/report-qa/"+CURRENT:
            return route.fulfill(json={"rows":examples,"active":False,"busy":False,"notice":"","unsaved":False})
        if url.path in data:
            return route.fulfill(json=data[url.path])
        errors.append(url.path)
        route.abort()

    with sync_playwright() as engine:
        edge = engine.chromium.launch(channel="msedge",headless=True,args=["--disable-background-networking"])
        page = edge.new_page(viewport={"width":1366,"height":900},service_workers="block",reduced_motion="reduce")
        proof["Edge"] = edge.version
        page.set_default_timeout(4500)
        page.context.route("**/*",intercept)
        page.on("pageerror",lambda error:errors.append(str(error)))
        page.goto(BASE)
        ev,loc = page.evaluate,page.locator
        page.wait_for_function("!$('start-task').disabled")

        def show(rid):
            ev("([id,rid])=>taskRecords.locate(id,rid)",[CURRENT,rid])
            ev("()=>document.querySelectorAll('#record-qa details').forEach(el=>el.open=true)")
            return loc("#record-qa .events > li")

        def expanded(event):
            return dict(zip(event.locator("dt").all_inner_texts(),event.locator("dd").all_inner_texts(),strict=True))

        events = show("chain")
        assert events.count()==18
        assert "北京时间" in loc("#record-qa .record-clock").inner_text()
        times,details = [],{}
        for i,raw in enumerate(chain["timeline"]):
            event = events.nth(i)
            stamp = datetime.fromisoformat(raw["at"])
            assert stamp.utcoffset() == timedelta(0)
            label = event.locator(".evt-name").inner_text()
            assert label == raw["label"]
            actual = " ".join(event.locator(".evt-time").inner_text().split())
            expected = (stamp+timedelta(hours=8)).strftime("%H:%M:%S") + " +" + as_time(raw["ms"])
            assert actual == expected,(actual,expected)
            times.append([raw["at"],raw["ms"],actual,label])
            facts = expanded(event)
            assert raw["details"].items() <= facts.items()
            if i in (6,10,12,13,15):
                assert event.locator("dl").is_visible()
                details[str(i)] = facts
            if "call_index" in raw:
                call = chain["execution"]["calls"][raw["call_index"]]
                assert facts["请求模型"]==facts["返回模型"]=="gemini-4-neon" and facts["请求档位"]=="Medium"
                assert facts["推理 Tokens"]=="未记录"
                for name,key in (("输入 Tokens","input_tokens"), ("输出 Tokens","output_tokens")):
                    assert int(facts[name].replace(",",""))==call[key]
                assert f"Tokens {call['total_tokens']:,}" in event.inner_text()
        summary = loc(".record-metrics strong").all_inner_texts()
        assert summary == ["2 次","1 次","38.671 秒","7,263"], summary
        assert "耗时 7.953 秒" in events.nth(12).inner_text() and "核算及校验耗时 8.813 秒" in events.nth(13).inner_text()
        assert "16.766 秒" not in loc("#record-qa").inner_text()
        proof.update(时间核对=times,明细=details,概览=summary,
                     耗时=[events.nth(i).locator(".evt-detail").inner_text() for i in (6,12,13,15)])

        def charts(name, record, expected):
            ev("([id,row])=>taskRecords.update(id,[row])",[CURRENT,record])
            ev("()=>document.querySelectorAll('#record-qa details').forEach(el=>el.open=true)")
            title = record["display"][0]["tables"][0]["title"]
            table = loc(f'#record-qa table[aria-label="{title}"]')
            assert table.is_visible()
            rows = table.evaluate("t=>[...t.tBodies[0].rows].map(r=>[...r.cells].map(c=>c.innerText))")
            values = record["display"][0]["tables"][0]["rows"]
            assert len(rows)==len(values)
            for line,original in zip(rows,values):
                assert line[0] == original[0] and line[3:] == original[3:]
                if original[1] is None:
                    assert line[1:3] == ["缺失"] * min(2,len(original)-1), line
                else:
                    assert abs(float(line[1])-original[1])<=1e-6
            fig = loc("#record-qa .qa-chart svg")
            result = {"表":rows,"SVG":fig.count()}
            if expected:
                assert fig.count()==1 and fig.is_visible()
                path = fig.locator("path").get_attribute("d")
                assert "".join(re.findall("[ML]",path))==expected
                points = fig.locator("circle").evaluate_all("ps=>ps.map(p=>[p.getAttribute('cx'),p.getAttribute('fill'),p.textContent])")
                assert re.findall(r"[ML]([0-9.]+)",path)==[p[0] for p,v in zip(points,values) if v[1] is not None]
                assert [p[2] for p in points if p[1]=="#fff"]==[v[0]+" · 缺失" for v in values if v[1] is None]
                result.update(路径=path,空心缺口=[p[2] for p in points if p[1]=="#fff"])
            else:
                assert not fig.count()
            proof[name]=result

        sample4=json.loads((CHECKS/"M37_闭环4_v1.json").read_bytes())
        assert len(sample4["display"][0]["tables"][0]["rows"]) == 10
        charts("十日趋势",chain|sample4,"M"+"L"*8)
        sample7=json.loads((CHECKS/"M37_闭环7_v1.json").read_bytes())
        charts("单个有效点",chain|sample7,"M")
        single=loc("#record-qa .qa-chart svg circle").evaluate_all(
            "ps=>ps.map(p=>[Number(p.getAttribute('cx')), Number(p.getAttribute('cy')),p.getAttribute('fill')])")
        assert len(single)==3 and [p[2] for p in single]==["#177763","#fff","#fff"]
        assert all(60<=x<=307 and 15.99<=y<=114.01 for x,y,_ in single)
        assert single[0][1]>single[1][1]==single[2][1]
        proof["单个有效点"]["坐标及填色"]=single
        charts("逐日核查",chain,"MLLL")
        page.set_viewport_size({"width":390,"height":850})
        chart = loc("#record-qa .qa-chart svg")
        assert chart.is_visible()
        bounds = ev("""()=>['#records','#record-scroll','.record-answer','.qa-grid','.qa-chart svg'].map(s=>{
            const e=document.querySelector(s);return [s,e.clientWidth,e.scrollWidth,getComputedStyle(e).overflowX]})""")
        assert all(0<w<=390 and (sw<=w+1 or (s==".qa-grid" and x=="auto")) for s,w,sw,x in bounds),bounds
        proof["390宽度_容器内容及溢出"]=bounds
        middle = [list(v) for v in chain["display"][0]["daily"][:4]]
        middle[1][1:]=[None,None,{}]
        for name,days,expected in [("人工中间缺失",middle,"MML"),("全缺失",chain["display"][0]["daily"][-2:],"")]:
            d=dict(facts={},charts=[],tables=[],formulas=[],limitations=[],source="缺失展示校验")
            qa_history._diagnose(PARAMS,days,d)
            charts(name,chain|{"display":[d]},expected)
            if not expected:
                assert not d["charts"] and not loc("#record-qa .qa-chart").count()

        rule = show("rule")
        text = loc("#record-qa .record-skills").inner_text()
        assert "引用规则" in text and "执行技能" in text
        assert "引用原报告同版解读规则" in rule.nth(1).inner_text()
        proof["同版规则"]=[text,examples[1]["timeline"]]
        for path in [CHECKS/"M37_闭环3_v1.json", CHECKS/"M37_样例3_v2.json"]:
            if not path.is_file():
                continue
            saved = json.loads(path.read_bytes())
            if len([v for v in saved["timeline"] if v["kind"]=="rule"])<2:
                continue
            row = {k:saved[k] for k in ("question","answer","status","timeline","execution")}
            row["request_id"]="rule"
            ev("([id,row])=>taskRecords.update(id,[row])",[CURRENT,row])
            tags=loc("#record-qa .record-skills").inner_text()
            assert "引用规则" in tags
            projection=[]
            for idx,entry in enumerate(row["timeline"]):
                if entry["kind"]=="rule":
                    item=rule.nth(idx)
                    item.locator("details").evaluate("e=>e.open=true")
                    assert entry["label"] in item.inner_text() and entry["summary"] in tags
                    assert expanded(item)==entry["details"]
                    projection.append(item.inner_text())
            proof["实测规则"] = [path.name,tags,projection]
            if saved["execution"]["outcome"]=="failed":
                idx = next(i for i,item in enumerate(row["timeline"]) if item.get("call_index")==1)
                failed = rule.nth(idx)
                failed.locator("details").evaluate("e=>e.open=true")
                usage = expanded(failed)
                failures = loc(".record-metrics strong").all_inner_texts()
                assert saved["execution"]["total_tokens"] is None and failures==["2 次","0 次","52.047 秒","未记录"]
                assert "失败" in failed.inner_text() and "耗时 47.297 秒" in failed.inner_text()
                assert "Tokens 0" not in failed.inner_text()
                assert all(usage[k]=="未记录" for k in ("返回模型","输入 Tokens","输出 Tokens","推理 Tokens"))
                proof["实测解读失败"]=[failures,failed.inner_text()]
            break
        assert "实测规则" in proof and "实测解读失败" in proof
        for key in ("legacy","timeout","denied","zero"):
            line = show(key)
            combined = loc(".record-metrics strong").all_inner_texts()
            assert combined[-2:] == ["未记录","未记录"]
            if key=="legacy":
                assert "历史记录仅展示" in loc("#record-summary").inner_text()
                assert "北京时间" not in loc("#record-qa").inner_text()
            elif key=="timeout":
                assert "超时" in line.inner_text() and "Tokens 0" not in line.inner_text()
                assert expanded(line)["输入 Tokens"]=="未记录"
            else:
                assert "未授权" in line.inner_text()
            assert ("耗时 0 ms" in line.inner_text()) == (key=="zero")
            proof[key]=[combined,line.inner_text()]
        edge.close()
    assert not errors,errors
    proof["浏览器异常"]=errors
    proof["资产摘要"]={p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in STATIC.rglob("*.js") if p.relative_to(STATIC).as_posix() in ("records/records.js","qa/display.js","qa/report_qa.js")}
    target=next(p for i in range(1,1000) if not (p:=CHECKS/f"M37_M38_界面补证_v{i}.json").exists())
    target.write_text(json.dumps(proof,ensure_ascii=False,indent=2), encoding="utf-8")
    print(target)


if __name__=="__main__":
    run()

