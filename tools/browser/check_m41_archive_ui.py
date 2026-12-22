"""M40、M41 归档与浏览器展示验证。调用页面函数直接设置状态，无键鼠操作。"""
if not __package__:
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from tools.support.assets import static_file
import asyncio
import hashlib
import json
import os
import shutil
import sys
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import urlsplit

from tools.browser.check_m33_ui import BASE, CURRENT, ROOT, STATIC, fixtures

sys.path.insert(0, str(ROOT))
from riskapp.agent import planning as analysis_loop
from riskapp.analysis.market_risk import diagnostics
from riskapp.integrations.mcp.business_tools import save_report
from riskapp.integrations.mcp.contracts import ToolRequest
from riskapp.integrations.mcp.types import GatewayError
from riskapp.market.snapshots import load_snapshot
from riskapp.reports.interpretation import assemble, prepare_reading
from riskapp.reports.archive import as_markdown, store_assessment
from riskapp.agent.skill_loader import analysis_catalog, load_catalog

ARCHIVE = ROOT / "var/reports/05042739b87d2e992ece73d8b3dc2551b6e09203931196b0ddc8af3d3307fd51/report.json"
GOAL = "这处下凹主要是谁变了？落在预警区域的持仓，主要集中在哪两笔？"


def seed(folder, proof):
    doc = json.loads(ARCHIVE.read_bytes())
    assert doc["as_of"] == "2026-12-18" and doc["workbench"]["portfolio"] == "P05"
    risk = json.loads((ROOT / "var/assessments" / (doc["evidence_ref"] + ".json")).read_bytes())
    market = folder / "market"
    market.mkdir()
    for key in (risk["data_id"], risk["history_ids"][-1]):
        shutil.copyfile(ROOT / "var/market" / (key + ".json"), market / (key + ".json"))
    risk["trace_id"] = CURRENT
    risk["evidence_ref"] = store_assessment(risk)
    for key in ("history_ids", "history_days", "history_events"):
        del risk[key]
    events = []
    specs = load_catalog()
    reasons = {k: "隔离展示样例" for k in doc["analysis"]["skills"]}

    def on_event(kind, state, summary, elapsed_ms=None):
        events.append(dict(event_type=kind, status=state, summary=summary, event_id=len(events)+1, elapsed_ms=elapsed_ms,
                           created_at=datetime.now(timezone.utc).isoformat()))

    with patch.object(diagnostics, "compute", wraps=diagnostics.compute) as compute:
        checks = asyncio.run(analysis_loop.supplement(
            risk=risk, entries=analysis_catalog(specs), goal=GOAL, proposals=[], choose=None,
            load_skill=lambda k,s: reasons.update({k:s}), log=on_event,
        ))
        items = checks["items"]
        assert {i["id"] for i in items} == {diagnostics.CURVE, diagnostics.GAMMA}
        assert all(i["source"]=="user" and i["status"]=="ok" for i in items)
        body, evidence = prepare_reading(risk, doc["case"], GOAL, [specs[k].explanation() for k in reasons])
        reading = assemble(risk, doc["case"], body, evidence, None, "离线复演")
        analysis = dict(intent=GOAL, provider="离线", requested_model="隔离测试", tokens=0, latency_ms=0,
                        skills=list(reasons), skill_reasons=reasons, skill_versions={k:specs[k].version for k in reasons},
                        model_calls=[], reading=reading, supplemental=checks)
        req = ToolRequest(trace_id=CURRENT, data_id=risk["data_id"], source="real", as_of=risk["as_of"],
                          tool="report__save_report", arguments=dict(risk=risk, case=doc["case"], model="隔离测试",
                                                                   narrative=reading["summary"], analysis=analysis))
        for key in ("previous_data_id","previous_day","previous_ivs","contracts","center_change_pp","right_weight"):
            current = deepcopy(req)
            entry = next(i for i in current.arguments["analysis"]["supplemental"]["items"] if i["id"] == diagnostics.CURVE)
            facts = entry["result"]
            if key == "previous_ivs":
                facts[key][1] += .01
            elif key == "contracts":
                facts[key][1] = "other"
            elif key == "center_change_pp":
                facts[key] += 1
                facts["residual_change_pp"] += 1
            elif key == "right_weight":
                facts[key] = 0.2
            else:
                facts[key] = "other"
            entry["summary"] = diagnostics.format_summary(diagnostics.CURVE, facts)
            try:
                save_report(current)
            except GatewayError:
                proof.setdefault("篡改拒绝", []).append(key)
            else:
                raise AssertionError(key)
        payload = save_report(req).payload
        assert compute.call_count == 2
        proof["实际独立计算次数"] = compute.call_count

    path = folder / payload["report_path"]
    saved = json.loads(path.read_bytes())
    assert saved == payload["report"] and saved["supplemental"] == checks
    md = path.with_suffix(".md").read_text(encoding="utf-8")
    assert md == as_markdown(saved)
    assert all(md.count(i["summary"]) == 1 for i in items)
    assert all(s in md for s in ("59.57%","46.94%","18.50","1.55","20.05","2026-12-17 IV","2026-12-18 IV"))
    assert saved["alert_level"] == doc["alert_level"] == 2 and saved["features"] == doc["features"]
    section = md.split("## 二、补充分析")[1].split("## 三、")[0]
    proof["Markdown"] = "\n".join(line for line in section.splitlines() if not line.startswith("前日快照")).strip()
    assert all(i["summary"] in proof["Markdown"] for i in items)
    proof["归档"] = dict(目录数=len(list((folder / "reports").iterdir())), 评级及五项原指标不变=True,
                      归档与返回JSON一致=True, Markdown同源=True, 两项摘要各一次=True)
    routes, _ = fixtures()
    task = routes["/api/tasks/"+CURRENT]
    task.update(created_at=events[0]["created_at"], report_path=payload["report_path"], tokens=0,
                elapsed_ms=round((datetime.fromisoformat(events[-1]["created_at"])
                                 - datetime.fromisoformat(events[0]["created_at"])).total_seconds()*1000),
                inputs=dict(goal=GOAL, source="real", as_of=risk["as_of"], data_id=risk["data_id"],
                            workbench=risk["workbench"], provider="离线", model="隔离测试"),
                plan=[dict(tool=tool,run_if="on_alert" if tool.startswith("case") else "always")
                      for tool in specs["comprehensive"].tools],
                result=dict(risk=risk, case=doc["case"], report=saved,
                            **{k:v for k,v in analysis.items() if k not in ("reading","supplemental")}))
    routes["/api/tasks/"+CURRENT+"/timeline"] = events
    routes["/api/snapshots/"+risk["data_id"]] = load_snapshot(risk["data_id"])
    routes["/api/report-qa/"+CURRENT] = dict(rows=[],active=False,busy=False,notice="",unsaved=False)
    return routes, items


def browser(routes, items, folder, proof):
    from playwright.sync_api import sync_playwright
    errors = []

    def intercept(route):
        url = urlsplit(route.request.url)
        assert route.request.method == "GET" and route.request.url.startswith(BASE + "/")
        if url.path == "/":
            return route.fulfill(path=STATIC/"index.html")
        if url.path.startswith("/static/"):
            return route.fulfill(path=static_file(STATIC, url.path))
        if url.path in routes:
            return route.fulfill(json=routes[url.path])
        errors.append(url.path)
        route.abort()

    with sync_playwright() as engine:
        edge = engine.chromium.launch(channel="msedge", headless=True, args=["--disable-background-networking"])
        proof["Edge"] = edge.version
        for w in (1366,390):
            page = edge.new_page(viewport={"width":w,"height":900},service_workers="block",reduced_motion="reduce")
            page.set_default_timeout(5500)
            page.context.route("**/*",intercept)
            page.on("pageerror",lambda error:errors.append(str(error)))
            page.goto(BASE)
            ev,loc = page.evaluate,page.locator
            page.wait_for_function("!$('start-task').disabled")
            ev("id=>replayTask(id)", CURRENT)
            section = loc("#supplemental")
            assert section.is_visible(), errors
            assert section.locator("article > p").all_inner_texts() == [i["summary"] for i in items]
            ev("()=>document.querySelectorAll('#supplemental details').forEach(e=>e.open=true)")
            assert all(x in section.inner_text() for x in ("10011433","10012992","10013001","查看计算依据"))
            proof[str(w)] = row = {"报告摘要逐字相同":True}
            def layout(ids):
                dims = ev("""ids => ids.map(id=> {const el=$(id); return [id,el.clientWidth,el.scrollWidth]})""",ids)
                assert all(0<client and client+1>=scroll for _,client,scroll in dims), dims
                return dims

            row["展示宽度"] = layout(["report-block","supplemental"])
            section.screenshot(path=folder/f"补充分析_{w}.png")
            ev("id=>taskRecords.inspect(id)", CURRENT)
            ev("()=>document.querySelectorAll('#analysis-checks details').forEach(e=>e.open=true)")
            assert loc("#analysis-checks").is_visible()
            assert loc("#plan li").count() == 4
            assert loc("#analysis-checks details").count() == 2
            assert all(i["summary"] in loc("#analysis-checks").inner_text() for i in items)
            names = loc("#events .evt-name").all_inner_texts()
            assert "补充分析选择" in names and "本地补充分析" in names
            row["执行记录"] = dict(主计划步数=4, 补充分析数=2, 时间线=names)
            row["展示宽度"] += layout(["record-scroll","analysis-checks","events"])
            loc("#records").screenshot(path=folder/f"执行记录_{w}.png")
            ev("()=>$('records').close()")
            ev("()=>$('directory').open=true")
            page.wait_for_function("$('skills-portfolio') && $('skills-surface')")
            for key in ("portfolio","surface"):
                node = loc("#skills-"+key)
                node.evaluate("e=>e.open=true")
                entry = next(i for i in items if i["owner"] == key)
                names = node.inner_text()
                assert entry["goal"] in names and "主责 · " in names and "所需证据 · " in names
                if key == "portfolio":
                    assert "引用专业规则" in names and "Greeks 截面集中度分析" in names
                row["展示宽度"] += layout(["skills-"+key])
            row["目录核对"] = "持仓与曲面显示已登记目标、主责及证据，持仓展示 Greeks 规则链接"
            row["对照样例"] = ev("""items => {
                const checks = {selection:"仅验证状态与展示",items};
                const [a,b] = items;
                Object.assign(a, {summary:"前一交易日不可核对。",result:{},status:"unavailable"});
                Object.assign(b, {summary:"未完成核查。",result:{},source:"model",status:"failed"});
                renderSupplemental(checks);
                renderTask({inputs:{},result:{supplemental:checks,
                    model_calls:["规划","补充选择","报告解读"].map(stage=>({stage}))}}, true);
                return [$("supplemental").textContent,$("supplemental").querySelectorAll("details").length,
                    $("task-details").textContent,$("analysis-checks").textContent];
            }""", items)
            cards, num, stages, records = row["对照样例"]
            assert all(x in cards+records for x in ("依据不足","未完成","模型主动追加"))
            assert num == 0 and "3 次 · 规划 → 补充选择 → 报告解读" in stages
            ev("()=>{renderResult({});renderTask({inputs:{}},true)}")
            assert not section.is_visible() and section.inner_text() == ""
            assert not loc("#analysis-checks").text_content()
            row["切换后清空"] = True
            page.close()
        edge.close()
    assert not errors, errors
    proof["浏览器异常"]=errors


if __name__ == "__main__":
    folder = next(p for i in range(1,1000) if not (p:=ROOT/f"var/checks/M40_M41_展示_v{i}").exists())
    folder.mkdir()
    proof = dict(范围="12/18 P05 原归档临时副本、真实计算和 save_report 归档、Edge 前端复演。"
                    "模型未调用，主计划为目录示例、报告为本地解读。页面请求均在内存接管，不模拟键鼠。")
    original = ARCHIVE.read_bytes()
    with TemporaryDirectory() as storage, patch.dict(os.environ, RISKAPP_DATA_DIR=storage):
        routes, items = seed(Path(storage), proof)
        browser(routes, items, folder, proof)
    assert ARCHIVE.read_bytes() == original
    proof["原归档未改写"] = True
    proof["摘要"] = {s:hashlib.sha256((STATIC/s).read_bytes()).hexdigest()
                      for s in ("core/app.js","index.html","core/style.css","records/records.js")}
    (folder/"结果.json").write_text(json.dumps(proof, ensure_ascii=False, indent=2), encoding="utf-8")
    print(folder.name)
