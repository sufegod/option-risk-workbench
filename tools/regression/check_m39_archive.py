"""M39 只读归档复演。双库备份到临时目录，Edge 通过真实程序接口访问隔离副本。"""
import hashlib
import json
import os
import shutil
import sqlite3
import sys
from collections import Counter
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit
from uuid import uuid4

from tools.browser.check_m33_ui import ROOT, BASE, STATIC, fixtures

sys.path.insert(0, str(ROOT))
ORIGINAL = ROOT / "var"
HEADERS = {"X-Report-QA": "local"}
SEARCH = "/api/records/search"
REF = "05042739b87d2e992ece73d8b3dc2551b6e09203931196b0ddc8af3d3307fd51"


def prepare(folder):
    for name in ("tasks.sqlite3", "report_qa.sqlite3"):
        with closing(sqlite3.connect((ORIGINAL / name).as_uri() + "?mode=ro", uri=True)) as source:
            with closing(sqlite3.connect(folder / name)) as copy:
                source.backup(copy)
    os.environ.update(RISKAPP_DATA_DIR=str(folder), RISK_DB_PATH=str(folder / "tasks.sqlite3"))
    path = Path("reports") / REF / "report.json"
    report = json.loads((ORIGINAL / path).read_bytes())
    snapshot = Path("market") / (report["data_id"] + ".json")
    for source in (path, snapshot):
        assert (ORIGINAL / source).resolve().is_relative_to(ORIGINAL)
        (folder / source.parent).mkdir(parents=True)
        shutil.copyfile(ORIGINAL / source, folder / source)
    return report


def scan(client, **query):
    response = client.post(SEARCH, json=query, headers=HEADERS)
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    return response.json()


def private_keys(obj):
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k in {"answer", "quote", "usage", "detail", "timeline", "result", "report", "display", "steps"}:
                yield k
            yield from private_keys(v)
    elif isinstance(obj, list):
        for value in obj:
            yield from private_keys(value)


def archive(client, app, report, checks):
    trace = report["trace_id"]
    task = "/api/tasks/" + trace
    assert client.get(task + "/report.json").json() == report == client.get(task).json()["result"]["report"]
    events = client.get(task + "/timeline").json()
    rows = client.get("/api/report-qa/" + trace, headers=HEADERS).json()["rows"]
    assert events and len(rows) >= 2 and rows[1]["answer"] and len(rows[1]["execution"]["calls"]) == 2
    first = scan(client)
    all_rows = list(first["rows"])
    for n in range(2, first["pages"] + 1):
        all_rows += scan(client, page=n, anchor=first["anchor"])["rows"]
    assert len(all_rows) == first["total"]
    assert len({(r["trace_id"], r.get("request_id")) for r in all_rows}) == len(all_rows)
    assert not list(private_keys(all_rows))
    source_answers = {(tid, msg["request_id"]): msg["answer"]
                      for tid in {r["trace_id"] for r in all_rows if r["kind"] == "qa"}
                      for msg in app.state.report_qa.store.rows(tid)}
    assert len(source_answers) == first["counts"]["qa"]
    for row in all_rows:
        if row["kind"] == "qa":
            answer = source_answers[row["trace_id"], row["request_id"]]
            assert not answer or answer not in json.dumps(row, ensure_ascii=False)
    checks["原库副本"] = dict(分类=first["counts"], 全量页数=first["pages"], 递归检出答复及详情字段数=0,
                              问答核对条数=len(source_answers), 非空答复数=sum(map(bool, source_answers.values())),
                              原问答正文整串命中数=0, 去重后条数=len(all_rows))
    checks["归档"] = dict(日期=report["as_of"], 模型=report["model"], 问答轮数=len(rows),
                        正式事件=len(events), 报告文件与下载及任务详情完全一致=True)
    goal = next(r["task"]["inputs"]["goal"] for r in all_rows if r["kind"] == "analysis"
                and r["task"]["inputs"].get("goal", "").strip() and r["task"]["inputs"]["goal"] not in r["trace_id"])
    targets = {r["trace_id"] for r in all_rows if r["kind"] == "analysis"
               and goal.strip().lower() in r["task"]["inputs"].get("goal", "").lower()}
    by_goal = scan(client, kind="analysis", q=goal)
    assert targets == {r["trace_id"] for r in by_goal["rows"]}
    by_id = scan(client, q=trace)
    assert by_id["total"] == len(rows) + 1 and {r["trace_id"] for r in by_id["rows"]} == {trace}
    question = scan(client, q=rows[1]["request_id"])
    assert question["total"] == 1 and question["rows"][0]["round"] == 2
    checks["搜索"] = dict(原分析目标精确比对命中=len(targets), 任务编号仅所属记录=by_id["counts"],
                        问答编号唯一定位轮次=2)
    # 仅在临时副本增加占位行，保证真实的第 2 轮位于列表第 2 页中段。
    # 与筛选前逐行读取的日期及正式分析状态核对，避免只检查当前页。
    checks["筛选核对"] = {}
    for label, query in (("交易日", {"day":report["as_of"]}),
                         ("已完成分析", {"kind":"analysis","status":"completed"}),
                         ("交易日及已完成分析", {"day":report["as_of"],"kind":"analysis","status":"completed"})):
        subset = scan(client, **query)
        found = list(subset["rows"])
        for n in range(2, subset["pages"] + 1):
            found += scan(client, **query, page=n, anchor=subset["anchor"])["rows"]
        expected = [r for r in all_rows if
                    ("day" not in query or (r["task"]["inputs"].get("source") == "real"
                                             and r["task"]["inputs"].get("as_of") == query["day"]))
                    and ("status" not in query or (r["kind"]=="analysis" and r["status"]=="completed"))]
        assert len(expected) == subset["total"] and found == expected and expected, label
        checks["筛选核对"][label] = dict(条件=query, 命中条数=len(found), 全部分页逐项相同=True)

    real = [r for r in all_rows if r["task"]["inputs"].get("source") == "real"]
    offset = next(i for i, r in enumerate(real) if r.get("request_id") == rows[1]["request_id"]
                  and r["trace_id"] == trace)
    store = app.state.traces
    def insert(n):
        key = "web-" + uuid4().hex
        store.start_task(key, {"source": "real", "as_of": report["as_of"], "goal": "隔离占位" + str(n)})
        store.finish_task(key, "failed", result={"error": "仅用于隔离验证"})
        with store.connect() as db:
            db.execute("UPDATE tasks SET created_at=? WHERE trace_id=?", (f"2099-01-01T00:00:{n:02}+00:00", key))
        return key
    for i in range(31 - offset):
        insert(i)
    checks["临时占位条数"] = 31 - offset
    other = next(r["trace_id"] for r in real if r["kind"] == "qa" and r["trace_id"] != trace)
    def append():
        key, req = insert(59), str(uuid4())
        qa = app.state.report_qa.store
        assert qa.begin(other, req, "隔离新增问题")
        assert qa.finish(other, req, answer="隔离答复", usage={}, elapsed_ms=1)
        return key, req
    return rows, len(events), append


def browser(client, app, report, checks):
    from playwright.sync_api import sync_playwright, expect
    rows, event_count, append = archive(client, app, report, checks)
    trace = report["trace_id"]
    init, _ = fixtures()
    errors, requests, searches = [], Counter(), []

    def route(handler):
        req = handler.request
        path = urlsplit(req.url).path
        assert req.url.startswith(BASE + "/")
        if path == SEARCH or path.startswith(("/api/report-qa/", "/api/tasks/", "/api/snapshots/", "/static/")) or path == "/":
            assert req.method == ("POST" if path == SEARCH else "GET") and not req.headers.get("x-qa-session")
            headers = {k: v for k, v in req.headers.items() if k in ("origin", "x-report-qa", "content-type")}
            response = client.request(req.method, path, content=req.post_data_buffer, headers=headers)
            assert response.status_code == 200
            if path == SEARCH:
                assert not list(private_keys(response.json()["rows"]))
                searches.append((req.post_data_json, response.json()))
            if path.startswith("/api/"):
                name = "timeline" if path.endswith("/timeline") else path.split("/")[2]
                requests[name] += 1
            return handler.fulfill(body=response.content, content_type=response.headers["content-type"])
        if path in init and req.method == "GET":
            return handler.fulfill(json=init[path])
        errors.append("unexpected")
        return handler.abort()

    with sync_playwright() as engine:
        edge = engine.chromium.launch(channel="msedge", headless=True, args=["--disable-background-networking"])
        checks["Edge"] = edge.version
        p = edge.new_page(viewport={"width": 1366, "height": 810}, service_workers="block", reduced_motion="reduce")
        p.set_default_timeout(6000)
        p.context.route("**/*", route)
        p.on("pageerror", lambda error: errors.append(type(error).__name__))
        e, loc = p.evaluate, p.locator
        p.goto(BASE)
        expect(loc("#start-task")).to_be_enabled()
        e("taskRecords.open()")
        wait = lambda: p.wait_for_function("document.getElementById('history').getAttribute('aria-busy')==='false'")
        wait()
        expect(loc("#record-current")).to_be_disabled()
        assert not e("reportQA.currentId()")
        checks["无报告时仅当前报告禁用"] = True
        e("()=>{$('record-market').value='real';$('record-filter').requestSubmit()}")
        wait()
        first = searches[-1][1]
        assert len(first["rows"]) == 20
        e("taskRecords.changePage(1)")
        wait()
        second = searches[-1][1]
        assert second["page"] == 2 and len(second["rows"]) == 20 and second["anchor"] == first["anchor"]
        assert second["rows"][11]["request_id"] == rows[1]["request_id"]
        e("""()=>{const g=$('record-grid'),n=$('history').children[11];
            g.scrollTop=n.getBoundingClientRect().top-g.getBoundingClientRect().top-80;
            n.querySelector('.record-title').focus({preventScroll:true})}""")
        state = """()=>[$('record-page').textContent,$('record-grid').scrollTop,$('record-market').value,
                     [...$('history').children].findIndex(n=>n.contains(document.activeElement))]"""
        before = e(state)
        assert before[1] > 0 and before[2:] == ["real", 11], before
        def turn(i):
            row = rows[i]
            e("([id,r])=>taskRecords.locate(id,r)", [trace, row["request_id"]])
            assert loc("#record-summary h3").text_content() == row["question"]
            assert f"第 {i+1} 轮" in loc("#record-summary").inner_text()
            body = e("""text=>{const a=$('record-qa').querySelector('.record-answer');a.open=true;
                const expected=document.createElement('p');qaDisplay.inline(expected,text);
                return a.querySelector('p').textContent===expected.textContent}""", row["answer"])
            assert body and report["model"] in loc("#record-qa").text_content()
            assert len(row["execution"]["calls"]) > 0
        turn(1)
        assert HISTORY_ID in loc("#record-qa").text_content()
        assert "所属风险分析" in loc("#record-actions").inner_text()
        e("id=>taskRecords.inspect(id)", trace)
        assert loc("#events > li").count() == event_count
        assert f"关联问答 {len(rows)} 轮" in loc("#record-actions").inner_text()
        turn(0)
        turn(1)
        e("taskRecords.back()")
        wait()
        after = e(state)
        assert before == after and searches[-1][1]["rows"] == second["rows"], (before, after)
        checks["列表往返"] = dict(路径="第2页第12项→第2轮→所属分析→第1轮→第2轮→返回",
                               字段="页码/总页数、纵向像素、市场、焦点行(从0开始)", 进入前=before, 返回后=after,
                               整页20条相同=True, 原问题和答复全文逐轮匹配=True, 模型及历史统计工具匹配=True,
                               两轮模型调用数=[len(r["execution"]["calls"]) for r in rows[:2]], 正式事件数=event_count)
        key, req = append()
        e("taskRecords.changePage(-1)")
        old = searches[-1][1]
        assert old == first
        e("taskRecords.refresh()")
        payload, new = searches[-1]
        assert not payload.get("anchor") and new["anchor"] != old["anchor"] and new["total"] == old["total"] + 2
        for field, value in (("trace_id", key), ("request_id", req)):
            assert not scan(client, q=value, anchor=old["anchor"])["total"]
            assert scan(client, q=value, anchor=new["anchor"])["rows"][0][field] == value
        checks["刷新"] = dict(首次=first["anchor"], 翻页=second["anchor"], 插入后翻回=old["anchor"],
                            插入后首页逐条不变=True, 刷新=new["anchor"], 刷新前后总数=[old["total"], new["total"]],
                            新分析及新问答仅新上界可检索=True)
        e("id=>window.replayTask(id)", trace)
        assert e("reportQA.currentId()") == trace
        e("taskRecords.open()")
        wait()
        expect(loc("#record-current")).to_be_enabled()
        e("()=>{$('record-current').checked=true;$('record-filter').requestSubmit()}")
        wait()
        payload, current = searches[-1]
        assert payload["trace_id"] == trace and current["counts"] == {"analysis":1,"qa":len(rows),"all":1+len(rows)}
        assert set(loc(".record-item").evaluate_all("ns=>ns.map(n=>n.dataset.trace)")) == {trace}
        assert loc(".record-item").count() == len(rows) + 1
        checks["仅当前报告"] = current["counts"]
        e("id=>taskRecords.showRelated(id,'当前报告')", trace)
        wait()
        assert loc(".record-item").count() == len(rows) and searches[-1][0]["kind"] == "qa"
        assert all(r["trace_id"] == trace and r["kind"] == "qa" for r in searches[-1][1]["rows"])
        assert not errors and not app.state.report_qa.sessions
        checks.update(关联问答独立筛选轮数=len(rows), 浏览器调用真实接口=dict(requests), 新建问答会话数=0, 页面异常数=0)
        edge.close()


HISTORY_ID = "case__history_stats"
if __name__ == "__main__":
    with TemporaryDirectory() as temp:
        report = prepare(Path(temp))
        from fastapi.testclient import TestClient
        from riskapp.app import app
        checks = dict(版本=app.version, 范围="只读备份双库、原报告及快照。Edge 静态页及记录、详情、快照经 FastAPI TestClient。"
                      "未模拟键鼠，行情同步、模型、网关目录等无关初始化请求使用夹具。",
                      记录脚本摘要=hashlib.sha256((STATIC / "records/records.js").read_bytes()).hexdigest())
        with TestClient(app, base_url=BASE) as client:
            browser(client, app, report, checks)
    out = next(path for i in range(1,1000) if not (path := ROOT / f"var/checks/M39_归档复演_v{i}.json").exists())
    text = json.dumps(checks, ensure_ascii=False, indent=2)
    with out.open("x", encoding="utf-8") as f:
        f.write(text)
    print(out.name, text)
