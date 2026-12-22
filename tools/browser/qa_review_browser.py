"""补测 Q05 至 Q07。仅允许在 qa_review_stack 隔离栈中使用。"""
if not __package__:
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import argparse
import hashlib
import json
import re
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from uuid import uuid4

from playwright.sync_api import expect, sync_playwright

from tools.validation.check_report_qa import log, save
from tools.browser.qa_browser_steps import fault


def digest(data):
    return hashlib.sha256(data).hexdigest()


def sha(data):
    return digest(json.dumps(data, sort_keys=True, ensure_ascii=False).encode())


def check(page, work, out, base):
    loc = page.locator
    facts = {}
    local = {"X-Report-QA": "local"}
    source = page.request
    release = work / "release"
    draft = "未发草稿：另选久期"
    a_slow = "慢答：旧任务的 RR25 分位如何理解？"
    b_query = "这个数的历史分位怎么算的？"

    def note(name, data):
        facts[name] = data
        save(out / "隔离.json", facts)
        print(name, "完成", flush=True)

    def record():
        return [sum(e["kind"] == k for e in log(work)) for k in ("model", "gateway")]

    def task(trace):
        return source.get(base + "/api/tasks/" + trace).json()

    def url(trace):
        return base + "/api/report-qa/" + trace

    def rows(trace):
        return source.get(url(trace), headers=local).json()["rows"]

    def new_task(success=True):
        with page.expect_response(lambda r: r.url == base + "/api/tasks" and r.request.method == "POST",
                                  timeout=60000) as event:
            loc("#start-task").click()
        data = event.value.json()
        assert event.value.status == 202, data.get("detail")
        trace = data["trace_id"]
        expect(loc("#trace-id")).to_have_text(trace, timeout=30000)
        expect(loc("#task-status")).to_have_attribute("data-status", re.compile("completed|partial|failed"), timeout=160000)
        expect(loc("#start-task")).to_be_enabled(timeout=30000)
        t = task(trace)
        if success:
            assert t.get("report_path"), (t["status"], (t.get("result") or {}).get("error"))
            expect(loc("#qa-label")).to_have_text("报告问答")
            expect(loc("#qa-toggle")).to_be_visible()
            assert t["inputs"]["as_of"] == "2026-11-30" and t["inputs"]["workbench"]["portfolio"] == "P01"
            assert not t["inputs"]["workbench"]["quantities"]
        return trace, data["qa_session"]

    def critical(traces):
        docs = {}
        with closing(sqlite3.connect((work/"tasks.sqlite3").as_uri() + "?mode=ro", uri=True)) as db:
            tasks = db.execute("select * from tasks order by trace_id").fetchall()
            events = db.execute("select * from trace_events order by event_id").fetchall()
            summary = db.execute("select trace_id,status,created_at,updated_at from tasks order by trace_id").fetchall()
        for trace in traces:
            t = task(trace)
            ref = t["inputs"]["data_id"]
            rp = work / t["report_path"]
            ap = work / "assessments" / (t["result"]["risk"]["evidence_ref"] + ".json")
            files = [work / "market" / (ref + ".json"), rp, rp.with_suffix(".md"), ap]
            downloads = {}
            for ext in ("md", "json"):
                response = source.get(base + "/api/tasks/" + trace + "/report." + ext)
                assert response.ok
                downloads[ext] = digest(response.body())
                assert downloads[ext] == digest(rp.with_suffix("." + ext).read_bytes())
            docs[trace] = {"快照编号": ref, "下载": downloads,
                           "持仓": sha([t["inputs"]["workbench"], t["result"]["risk"]["portfolio"]]),
                           "文件": {f.relative_to(work).as_posix(): [f.stat().st_mtime_ns, digest(f.read_bytes())] for f in files}}
        contents = {p.relative_to(work).as_posix(): [p.stat().st_mtime_ns, digest(p.read_bytes())]
                    for directory in ["reports", "assessments", "study_v5"] for p in (work / directory).rglob("*.*")}
        return {"任务数": len(tasks), "事件数": len(events), "任务": sha(tasks), "事件": sha(events),
                "时间和状态": summary, "档案与研究输入": sha(contents), "归档": docs}

    def ask(trace, text):
        loc("#qa-input").fill(text)
        with page.expect_response(url(trace) + "/ask", timeout=40000) as event:
            loc("#qa-send").click()
        assert event.value.ok, event.value.json().get("detail")
        expect(loc(".qa-pending")).to_have_count(0)
        return event.value.request.post_data_json

    def attach():
        loc("#narrative").scroll_into_view_if_needed()
        excerpt = loc("#narrative").evaluate("""el => {
          const r = document.createRange(); r.setStart(el.firstChild,0);
          r.setEnd(el.firstChild,Math.min(el.firstChild.length,23));
          const s = getSelection();s.removeAllRanges();s.addRange(r);return s.toString().trim();
        }""")
        loc("#qa-quote-action").click()
        expect(loc("#qa-quote")).to_have_text(excerpt)
        loc("#qa-input").fill(draft)
        assert excerpt
        return excerpt

    def clear_ui(trace):
        other = page.context.new_page()
        try:
            other.goto(base, wait_until="networkidle", timeout=50000)
            other.locator("#archive > summary").click()
            other.locator(f'#history button[data-trace="{trace}"]').click()
            expect(other.locator("#qa-label")).to_have_text("查看问答")
            other.locator("#qa-toggle").click()
            other.once("dialog", lambda d: d.accept())
            with other.expect_response(url(trace) + "/clear") as e:
                other.locator("#qa-clear").click()
            assert e.value.ok and not rows(trace)
            expect(other.locator("#qa-recover")).to_be_hidden()
            expect(other.locator("#qa-turns")).to_contain_text("暂无问答记录")
        finally:
            other.close()

    def attempt(trace, token, data):
        headers = {**local, "X-QA-Session": token}
        return [source.post(url(trace) + op, headers=headers, data=body).status
                for op, body in [("/recover", {}), ("/ask", data)]]

    def payloads():
        return [json.loads(line) for line in (work / "载荷.jsonl").read_text(encoding="utf8").splitlines()]

    def trial_settings():
        loc("#sim-edit").click()
        loc("#draft-legs input").first.fill("37")
        loc("#sim-apply").click()
        expect(loc("#sim-custom")).to_be_visible()

    def reset_trial():
        loc("#sim-edit").click()
        loc("#sim-reset").click()
        expect(loc("#sim-custom")).to_be_hidden()

    page.set_default_timeout(16000)
    page.goto(base, wait_until="networkidle", timeout=50000)
    for part, val in zip(["trade-year", "trade-month", "trade-day", "sim-portfolio"],
                         ["2026", "11", "30", "P01"], strict=True):
        loc("#" + part).select_option(val)
    assert loc("#provider").input_value() not in ("local", "")
    before = record()
    expect(loc("#qa-toggle")).to_be_hidden()
    expect(loc("#qa-quote-action")).to_be_hidden()
    invalid = {"request_id": str(uuid4()), "question": "能否提问？", "quote": ""}
    empty = source.post(url("no-task") + "/ask", headers=local, data=invalid)
    assert empty.status == 403 and before == record()
    page.screenshot(path=out / "初始.png")
    with fault(work, "task"):
        trace, token = new_task(False)
    failed = task(trace)
    assert failed["status"] == "failed" and not failed.get("report_path")
    expect(loc("#qa-toggle")).to_be_hidden()
    expect(loc("#qa-quote-action")).to_be_hidden()
    code = source.post(url(trace) + "/ask", headers={**local, "X-QA-Session": token}, data=invalid).status
    assert code in [403, 409] and before == record()
    page.screenshot(path=out / "无报告.png")
    note("无报告", {"初始入口和引用": [False,False], "初始ask":empty.status, "任务":trace,
                    "归档":failed.get("report_path"),"失败任务入口和引用":[False,False],
                    "失败后持凭据ask":code,"调用前后":[before,record()]})

    # 单独做一次含自定义条件的本地试算。得到 A、B 正式报告前恢复同一预设。
    old_provider, old_model = loc("#provider").input_value(), loc("#model").input_value()
    trial_settings()
    loc("#settings > summary").click()
    loc("#provider").select_option("local")
    with page.expect_response(base + "/api/desk/preview", timeout=70000) as p:
        loc("#start-task").click()
    assert p.value.ok and p.value.request.post_data_json["quantities"][0] == 37
    expect(loc("#qa-toggle")).to_be_hidden()
    note("本地试算",{"张数":p.value.request.post_data_json["quantities"], "入口":False})
    loc("#provider").select_option(old_provider)
    loc("#model").select_option(old_model)
    loc("#settings > summary").click()
    reset_trial()
    for group in ("保留", "清理", "待补存"):
        release.unlink(missing_ok=True)
        a, a_token = new_task()
        a_input = task(a)["inputs"]
        old = critical([a])
        loc("#qa-toggle").click()
        ask(a, "旧任务专属标记，偏斜是多少级？")
        expect(loc(".qa-answer")).to_have_count(1)
        if group == "待补存":
            with fault(work, "finish"):
                submitted = ask(a,"待补存标记，分位是什么？")
                expect(loc("#qa-recover")).to_be_visible()
            excerpt = attach()
            trial_settings()
        else:
            with fault(work, "qa"):
                ask(a, a_slow)
                expect(loc(".qa-retry")).to_have_count(1)
            excerpt = attach()
            trial_settings()
            payload_size = len(payloads())
            with page.expect_request(url(a) + "/ask") as submission:
                loc(".qa-retry").click()
            submitted = submission.value.post_data_json
            expect(loc(".qa-pending")).to_be_visible()
            deadline = time.monotonic() + 15
            while len(payloads()) == payload_size and time.monotonic() < deadline:
                page.wait_for_timeout(80)
            assert len(payloads()) > payload_size and rows(a)[-1]["status"] == "pending"
        expect(loc("#qa-input")).to_have_value(draft)
        expect(loc("#qa-quote")).to_have_text(excerpt)
        expect(loc("#qa-stale")).to_be_visible()
        page.evaluate("scrollTo(0,0)")
        page.screenshot(path=out / (group + "_A.png"))
        reset_trial()
        assert old == critical([a])
        if group == "待补存":
            with fault(work, "finish"), page.expect_response(url(a) + "/end",timeout=160000) as ended:
                b, b_token = new_task()
        else:
            with page.expect_response(url(a) + "/end",timeout=160000) as ended:
                b, b_token = new_task()
        assert ended.value.ok and ended.value.request.post_data_json == {}
        b_input = task(b)["inputs"]
        assert a != b and a_input["data_id"] == b_input["data_id"] and a_input["workbench"] == b_input["workbench"]
        before = critical([a,b])
        assert before["归档"][a] == old["归档"][a] and before["任务数"] == old["任务数"]+1
        assert before["归档"][a]["持仓"] == before["归档"][b]["持仓"]
        save(out/(group + "_前.json"), before)
        loc("#qa-toggle").click()
        expect(loc("#qa-input")).to_have_value("")
        expect(loc("#qa-quote")).to_have_text("")
        expect(loc(".qa-turn")).to_have_count(0)
        assert not rows(b)
        current = ask(b,b_query)
        expect(loc(".qa-answer")).to_have_count(1)
        payload = payloads()[-1]
        assert set(current) == {"question","request_id","quote"} and current["quote"] == "" and current["question"] == b_query
        assert payload["问题"] == b_query and payload["引用"] == "" and payload["相关前文"] == []
        assert not any(v in json.dumps(payload,ensure_ascii=False) for v in
                       ["旧任务专属标记",a_slow,draft,"待补存标记","试算条件","quantities", "37 张", "自定义张数"])
        saved = rows(b)
        initial_text = loc("#qa-turns").inner_text()
        if group != "保留":
            clear_ui(a)
        if group != "待补存":
            with page.expect_response(url(a) + "/ask",timeout=20000) as returned:
                release.touch()
            assert returned.value.ok and not returned.value.json()["active"]
        if group != "保留":
            rejected = attempt(a,a_token,submitted)
            assert rejected == [403,403] and not rows(a)
        else:
            rejected = []
            assert rows(a)[-1]["status"]=="answered" and rows(a)[-1]["question"]==a_slow
        page.wait_for_timeout(320)
        assert rows(b)==saved and initial_text==loc("#qa-turns").inner_text() and len(saved)==1
        expect(loc(".qa-turn")).to_have_count(1)
        expect(loc(".qa-question")).to_have_text(b_query)
        page.screenshot(path=out / (group + "_B.png"))
        after=critical([a,b])
        save(out/(group + "_后.json"),after)
        assert before==after
        note(group,{"A":a,"B":b,"快照":a_input["data_id"],"A待发引用":excerpt,"A草稿":draft,"A表单自定义首笔":37,
                    "恢复预设后生成B":True,"B初始行":0,"B请求":current,
                    "B模型输入检查":{k:payload[k] for k in ("问题","引用","相关前文")},
                    "B入模旧内容及试算字段":False,"B入模字段":list(payload),"A最终状态":[r["status"] for r in rows(a)],
                    "补存和重放":rejected,"B页面和记录前后": [sha([initial_text,saved]),sha([loc("#qa-turns").inner_text(),rows(b)])],
                    "正式任务事件数":[before["任务数"],before["事件数"]],"核验摘要前后":[sha(before),sha(after)]})
    from tools.validation.qa_review_history import history
    history(page, work, out, b, b_token)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("work", type=Path)
    parser.add_argument("base")
    args = parser.parse_args()
    work, base = args.work.resolve(), args.base
    assert work.parent == Path("var/checks").resolve() and re.fullmatch(r"http://127\.0\.0\.1:\d+",base)
    out = next(work / f"补测_v{i}" for i in range(1,1000) if not (work / f"补测_v{i}").exists())
    out.mkdir()
    print(out, flush=True)
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="msedge",headless=True)
        context = browser.new_context(viewport={"width":1440,"height":920},reduced_motion="reduce",locale="zh-CN")
        page = context.new_page()
        errors=[]
        page.on("pageerror",lambda e: errors.append(str(e)))
        try:
            check(page, work, out, base)
        except Exception:
            page.screenshot(path=out/"诊断.png")
            raise
        finally:
            (work/"release").touch()
            save(out/"网页错误.json",errors)
            browser.close()


if __name__=="__main__":
    main()
