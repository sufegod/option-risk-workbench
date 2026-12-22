"""M38/M39 前端隔离复演。临时数据库和内存行情，直接调用程序函数，不模拟键鼠。"""
if not __package__:
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from tools.support.assets import static_file
import hashlib
import json
import sys
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from tools.browser.check_m33_ui import AT, BASE, CURRENT, FAILED, OTHER, ROOT, SESSION, SHARED, STATIC, fixtures
from tools.browser.check_m36_ui import examples

sys.path.insert(0, str(ROOT))
from riskapp.qa.records.storage import QAStore
from riskapp.qa.records.timeline import public_timeline
from riskapp.runtime.records.search import Search, _search
from riskapp.runtime.records.tracing import TraceStore


def sample():
    entries = []

    def add(code, state, ms, **fields):
        stamp = datetime.fromisoformat(AT) + timedelta(milliseconds=ms)
        entries.append(dict(code=code, state=state, at=stamp.isoformat(), ms=ms, **fields))

    add("verify", "passed", 0, day="2026-11-30", source="real")
    add("skill", "loaded", 2, skill_id="report_qa", version="1.5.0")
    add("intent", "ok", 3, topics=["history", "rr25_change"])
    add("summary", "ok", 5, topics=["ratings"])
    add("plan", "ok", 5980, call_index=0)
    add("decision", "ok", 5981, topics=["history"])
    add("skill", "loaded", 5982, skill_id="historical_statistics", version="1.1.0")
    add("scope", "passed", 6011, operation="trend", count=10, metrics=["rr25_change"])
    add("gateway", "start", 6094, action="history", operation="trend", count=10, metrics=["rr25_change"])
    add("receive", "ok", 9631, action="history", elapsed_ms=3537)
    add("data", "passed", 10203, event_index=0, elapsed_ms=4109, dates=["2026-11-16", "2026-11-27"], days=10, valid=9, missing=1,
        gaps=["2026-11-26"])
    add("rule", "referenced", 10204, skill_id="surface", version="1.0.2")
    add("explain", "ok", 22992, call_index=1)
    add("answer", "passed", 22994, kept=3, replaced=0)
    add("finish", "answered", 23000)
    return public_timeline(entries)


def seed(folder):
    data, rounds = fixtures()
    store = TraceStore(folder / "tasks.db")
    qa = QAStore(folder / "qa.db")

    def stamp(seconds):
        return (datetime.fromisoformat(AT) - timedelta(seconds=seconds)).isoformat()

    for i in range(21):
        key = "web-" + str(i).zfill(32)
        store.start_task(key, {"goal": "隔离历史分析 " + str(i), "source": "real", "as_of": "2026-11-27"})
        store.finish_task(key, "completed", elapsed_ms=12000)
    with store.connect() as db:
        db.execute("UPDATE tasks SET created_at=?", (stamp(86400),))
    for i, task in enumerate(data["/api/tasks"]):
        tid = task["trace_id"]
        task["created_at"] = data["/api/tasks/" + tid]["created_at"] = stamp(120 + i * 180)
        data["/api/tasks/" + tid + "/timeline"][0]["created_at"] = task["created_at"]
        result = data["/api/tasks/" + tid]["result"]
        if tid == CURRENT:
            task["inputs"].update(provider="gemini", provider_name="Google Gemini",
                                  model="gemini-4-neon", model_name="Gemini 4 Neon")
            result["model_calls"][0]["actual_model"] = "gemini-4-neon"
            result["risk"]["valid_indicator_count"] = 4
            result["risk"]["alert_level"] = 2
            task["inputs"]["workbench"] = {"portfolio": None}
        if tid == OTHER:
            result["report"]["reading"] = {"generation": "mixed"}
        store.start_task(tid, task["inputs"])
        store.finish_task(tid, task["status"], result=result, report_path=task["report_path"], elapsed_ms=2100)
        with store.connect() as db:
            db.execute("UPDATE tasks SET created_at=? WHERE trace_id=?", (task["created_at"],tid))
    old = rounds[CURRENT][0]
    calc = examples(rounds[CURRENT])[0]
    calc.update(request_id=SHARED, question="请画出过去10个交易日 RR25 日变化的走势图，并列出哪些交易日的数据缺失。",
                answer="过去 10 个交易日中有 9 日有效，11 月 26 日缺失。", timeline=sample())
    calc["execution"]["skills"].append({"id": "surface", "version": "1.0.2"})
    rounds[CURRENT] = [rounds[CURRENT][2], old | {"request_id": "prior"}, calc]
    for tid in (OTHER, CURRENT):
        for i, row in enumerate(rounds[tid]):
            row["created_at"] = stamp((2 - i) * 40 if tid == CURRENT else 180)
            ex = row["execution"]
            key = row["request_id"]
            qa.begin(tid, key, row["question"])
            qa.finish(tid, key, answer=row["answer"], usage=ex, elapsed_ms=ex["elapsed_ms"])
            with qa._connect("rw") as db:
                db.execute("UPDATE qa_messages SET created_at=? WHERE trace_id=? AND request_id=?",
                           (row["created_at"],tid,key))
    return store, qa, data, rounds


def run(out, folder):
    from playwright.sync_api import sync_playwright, expect

    store, qa, data, rounds = seed(folder)
    checks, errors, logs = {}, [], []
    checks["范围"] = "Edge 加载真实静态资源，临时双库执行真实列表查询。离线夹具提供问答与分析详情，用合成事件通过公开白名单。"
    checks["文件"] = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in STATIC.rglob("*.*")}

    def intercept(route):
        req = route.request
        url = urlsplit(req.url)
        path = url.path
        assert req.url.startswith(BASE + "/"), req.url
        if path == "/":
            return route.fulfill(path=STATIC / "index.html")
        if path.startswith("/static/"):
            return route.fulfill(path=static_file(STATIC, path))
        logs.append((req.method, path))
        if path == "/api/records/search":
            assert req.method == "POST" and req.headers.get("x-report-qa") == "local"
            assert not url.query and not req.headers.get("x-qa-session")
            payload = Search(**req.post_data_json)
            return route.fulfill(json=_search(store.path, qa, payload, {}, {}))
        if path.startswith("/api/report-qa/"):
            trace = path.split("/")[3]
            token = req.headers.get("x-qa-session")
            assert req.headers.get("x-report-qa") == "local"
            if token:
                assert trace == CURRENT and token == SESSION
            assert req.method == "GET" and trace in rounds
            return route.fulfill(json={"rows": rounds[trace], "active": bool(token), "busy": False,
                                       "unsaved": False, "notice": ""})
        if req.method == "GET" and path in data:
            return route.fulfill(json=data[path])
        errors.append(path)
        return route.abort()

    with sync_playwright() as engine:
        edge = engine.chromium.launch(channel="msedge", headless=True, args=["--disable-background-networking"])
        page = edge.new_page(viewport={"width": 1366, "height": 900}, service_workers="block", reduced_motion="reduce")
        checks["Edge"] = edge.version
        page.set_default_timeout(5000)
        page.context.route("**/*", intercept)
        page.on("pageerror", lambda error: errors.append(str(error)))
        ev, loc = page.evaluate, page.locator
        page.goto(BASE)
        expect(loc("#start-task")).to_be_enabled()
        assert not errors and not any("/api/records/" in path for _, path in logs)
        ev("async ([id,session])=>{reportQA.issued(id,session); await openTask(id,false,desk.draft());}", [CURRENT,SESSION])
        ev("()=>{$('qa-input').value='保留我的草稿';taskRecords.open();}")
        expect(loc(".record-item")).to_have_count(20)
        expect(loc("#record-total")).to_have_text("共 28 条")
        checks["分类"] = loc("#record-tabs").inner_text()
        assert loc("#record-tabs span").all_inner_texts() == ["28", "24", "4"]

        def shot(name):
            for width in (1366, 390):
                page.set_viewport_size({"width":width, "height":900})
                pic = out / f"{name}_{width}.png"
                if name == "核查详情":
                    ev("""()=>$('record-qa').querySelector('[data-call="step-10"]')
                        .scrollIntoView({block:"center",behavior:"instant"})""")
                    position = ev("""()=>{const el=$('record-qa').querySelector('.record-columns > section');
                        return [getComputedStyle(el).position,el.getBoundingClientRect().top,
                                $('record-scroll').getBoundingClientRect().top];}""")
                    checks[f"执行计划_{width}"] = position
                    if width == 1366:
                        assert position[0] == "sticky" and position[1] >= position[2] - 1, position
                    else:
                        assert position[0] != "sticky", position
                loc("#records").screenshot(path=pic)
                widths = ev("""()=>['records','record-grid','record-scroll'].map(id=>{
                    const el=$(id); return [id,el.clientWidth,el.scrollWidth]; })""")
                assert all(a+1>=b for s,a,b in widths), widths
                checks[pic.name] = widths
            page.set_viewport_size({"width":1366, "height":900})

        shot("任务记录")
        ev("taskRecords.changePage(1)")
        expect(loc(".record-item")).to_have_count(8)
        ev("()=>{$('record-query').value='RR25'; $('record-filter').requestSubmit();}")
        expect(loc(".record-item")).to_have_count(1)
        expect(loc(".record-item")).to_contain_text("第 3 轮")
        checks["搜索"] = loc(".record-item").inner_text()
        ev("id=>taskRecords.locate(id,'" + SHARED + "')", CURRENT)
        expect(loc("#record-qa")).to_contain_text("执行技能")
        expect(loc("#record-qa")).to_contain_text("引用规则")
        expect(loc("#record-qa")).to_contain_text("2026-11-26")
        expect(loc("#record-qa .events > li")).to_have_count(15)
        assert not loc("#record-qa .record-unlinked").count()
        shot("问答详情")
        ev("""()=>{ const n=$('record-qa').querySelector('[data-call="step-10"]'); n.open=true;
          n.scrollIntoView({block:"center",behavior:"instant"});}""")
        shot("核查详情")
        checks["问答详情"] = loc("#record-execution").inner_text()
        ev("taskRecords.back()")
        expect(loc("#record-query")).to_have_value("RR25")
        expect(loc(".record-item")).to_have_count(1)
        ev("id=>taskRecords.inspect(id)", CURRENT)
        expect(loc("#events")).to_contain_text("当前正式事件")
        expect(loc("#record-actions")).to_contain_text("关联问答 3 轮")
        shot("分析详情")
        ev("id=>taskRecords.showRelated(id,'当前报告')", CURRENT)
        expect(loc(".record-item")).to_have_count(3)
        ev("id=>taskRecords.locate(id,'" + SHARED + "')", OTHER)
        expect(loc("#record-qa .record-answer")).to_contain_text("历史问答正文")
        expect(loc("#record-qa")).to_contain_text("未关联时间点")
        expect(loc("#record-actions")).not_to_contain_text("查看对应问答")
        ev("id=>taskRecords.inspect(id)", FAILED)
        expect(loc("#record-summary")).to_contain_text("隔离故障")
        expect(loc("#record-actions")).not_to_contain_text("回放报告")
        assert ev("reportQA.currentId()") == CURRENT and ev("$('qa-input').value") == "保留我的草稿"
        ev("id=>taskRecords.locate(id,'legacy')", CURRENT)
        expect(loc("#record-summary")).to_contain_text("未记录")
        ev("id=>taskRecords.locate(id,'" + SHARED + "')", CURRENT)
        extra = public_timeline([dict(code="read", state="ok", at=AT, ms=6000, topics=["rr25_change"])])
        pending = dict(request_id="progress",question="正在查询",status="pending",timeline=sample()[:4]+extra)
        ev("([id,rows])=>taskRecords.update(id,rows)", [CURRENT, [*rounds[CURRENT],pending]])
        expect(loc("#record-summary")).to_contain_text("过去10个交易日")
        expect(loc("#record-active")).to_contain_text("查看进度")
        ev("id=>taskRecords.locate(id,'progress')",CURRENT)
        expect(loc("#record-qa .events > li")).to_have_count(5)
        expect(loc("#record-qa .plan")).to_contain_text("补读原报告明细")
        answer = rounds[CURRENT][-1] | {"request_id":"progress"}
        ev("([id,rows])=>taskRecords.update(id,rows)", [CURRENT,[*rounds[CURRENT],answer]])
        expect(loc("#record-qa .events > li")).to_have_count(15)
        expect(loc("#record-active")).to_be_empty()
        # 本地有本批脱敏样例时复用其完整投影，记录节点和展示结果，不重复输出原问答。
        for specimen in (ROOT / "var/checks/M37_样例4_v1.json", ROOT / "var/checks/M37_M39_链路_v1.json"):
            if not specimen.exists():
                continue
            real = json.loads(specimen.read_text(encoding="utf-8-sig")) | {"request_id":"progress"}
            if "question" not in real:
                from tools.regression.check_m37_gateway import QUESTION
                real["question"] = QUESTION
            ev("([id,rows])=>taskRecords.update(id,rows)", [CURRENT,[*rounds[CURRENT],real]])
            events = loc("#record-qa .events > li")
            expect(events).to_have_count(len(real["timeline"]))
            assert events.locator(".evt-name").all_inner_texts() == [e["label"] for e in real["timeline"]]
            assert not loc("#record-qa .record-unlinked").count()
            expect(loc("#record-qa .plan")).to_contain_text("补读原报告明细")
            expect(loc("#record-qa .plan")).to_contain_text("case__history_stats")
            expect(loc("#record-qa .record-answer")).to_contain_text(real["answer"])
            label = "M37链路" if "链路" in specimen.name else "M37脱敏样例"
            checks[label] = {"文件":specimen.name,"节点":events.all_inner_texts(),
                                    "执行计划":loc("#record-qa .plan").inner_text()}
        ev("id=>taskRecords.locate(id,'prior')", CURRENT)
        expect(loc("#record-qa .record-answer")).to_contain_text("当前问答正文")
        ev("id=>taskRecords.inspect(id)", OTHER)
        assert "部分本地解读" in loc("#record-summary").inner_text()
        # 原会话有草稿，浏览历史时保持原会话。回放若被拒绝也不能产生副作用。
        dialogs = []

        def reject(dialog):
            dialogs.append(dialog.message)
            dialog.dismiss()

        page.on("dialog", reject)
        ev("id=>window.replayTask(id)", OTHER)
        assert len(dialogs)==1 and "草稿" in dialogs[0]
        assert ev("reportQA.currentId()") == CURRENT and ev("$('qa-input').value") == "保留我的草稿"
        checks["回放保护"] = dialogs
        ev("id=>taskRecords.locate(id,'prior')", CURRENT)
        qa.clear(CURRENT)
        rounds[CURRENT] = []
        ev("id=>taskRecords.update(id,[])",CURRENT)
        expect(loc("#record-summary")).to_contain_text("已清理")
        ev("taskRecords.back()")
        expect(loc(".record-item")).to_have_count(0)
        ev("$('records').close()")
        checks["校验"] = "双库分页 20+8，关键词保留轮次3，往返保留筛选，关联问答三轮，跨任务同请求号隔离，草稿保留，失败任务无回放，旧轮次缺项不补零，实时5→15节点，清理同步生效。"
        checks["请求"] = logs
        checks["错误"] = errors
        assert not errors, errors
        edge.close()
    (out / "界面.json").write_text(json.dumps(checks,ensure_ascii=False,indent=2), encoding="utf-8")


if __name__ == "__main__":
    output = next(p for n in range(1,1000) if not (p := ROOT / f"var/checks/m39-ui-v{n}").exists())
    output.mkdir(parents=True)
    print(output, flush=True)
    with TemporaryDirectory() as folder:
        run(output, Path(folder))
    print("M38 / M39 隔离界面复演通过")
