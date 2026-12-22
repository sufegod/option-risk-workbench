"""M36 问答记录界面复演。使用本机 Edge、离线夹具与公开投影，仅调用页面函数及 DOM 属性。"""
if not __package__:
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from tools.support.assets import static_file
import asyncio
import hashlib
import json
import sys
from pathlib import Path
from time import monotonic
from urllib.parse import parse_qs, urlsplit

from tools.browser.check_m33_ui import AT, BASE, CURRENT, ROOT, SESSION, STATIC, fixtures


def examples(older):
    from riskapp.qa.records.execution import public_row

    def row(key, question, steps, calls=(), events=(), *, kind="calculation", outcome="answered",
            skills=None, detail=""):
        return public_row({
            "request_id": key, "question": question, "quote": "", "answer": "" if detail else "隔离示例答复",
            "created_at": AT, "elapsed_ms": steps[-1]["ms"] if steps else None,
            "status": "failed" if detail else "answered", "detail": detail,
            "usage": {"kind": kind, "outcome": outcome, "skills": skills or {}, "steps": steps,
                      "calls": list(calls), "events": list(events)},
        })

    start = {"label": "核对报告与快照", "ms": 0}
    plan = {"label": "原模型确认计算范围", "ms": 63, "call_index": 0}
    call = {"stage": "plan", "status": "ok", "validation": "passed", "model": "gemini-4-neon",
            "actual_model": "gemini-4-neon", "reasoning_effort": "medium", "input_tokens": 831,
            "output_tokens": 16, "latency_ms": 5913, "total_tokens": 1415}
    explain = call | {"stage": "explain", "input_tokens": 2526, "output_tokens": 96,
                      "latency_ms": 12678, "total_tokens": 4028}
    history = {"operation": "case__history_stats", "status": "ok", "elapsed_ms": 4109}
    steps = [start, plan, {"label": "正在核算历史统计", "ms": 6094, "event_index": 0},
             {"label": "历史统计已完成", "ms": 10203, "event_index": 0},
             {"label": "原模型解读核算结果", "ms": 10203, "call_index": 1},
             {"label": "答复完成", "ms": 23000}]
    sample = row("history", "这类预警在历史上出现过多少次？", steps, [call, explain], [history],
                 skills={"report_qa": "1.5.0", "historical_statistics": "1.1.0"})
    assert sample["steps"] == steps and sample["execution"]["total_tokens"] == 5443
    # 相同起点、相同耗时的两项应各占一个节点。局部失败时未调用解读模型。
    partial = row("partial", "核算持仓并比较不同情景。", [
        start, plan, {"label": "正在核算持仓补算", "ms": 6094, "event_index": 0},
        {"label": "持仓补算已完成", "ms": 6094, "event_index": 0},
        {"label": "正在核算情景试算", "ms": 6094, "event_index": 1},
        {"label": "情景试算未完成", "ms": 6094, "event_index": 1}, {"label": "答复完成", "ms": 6095}],
        [call], [{"operation": "local", "status": "ok", "elapsed_ms": 0},
                 {"operation": "risk__scenario_compare", "status": "denied", "elapsed_ms": 0}],
        outcome="partial", skills={"report_qa": "1.5.0", "scenario_analysis": "1.0.0"})
    direct_steps = [start, {"label": "原模型解读报告", "ms": 1, "call_index": 0},
                    {"label": "答复完成", "ms": 13000}]
    direct = row("direct", "解释报告中的风险指标。", direct_steps, [explain], kind="report",
                 skills={"report_qa": "1.5.0"})
    fallback = row("fallback", "解释这一项。" + "X" * 300, direct_steps,
                   [explain | {"validation": "rejected", "model": "m" * 200, "actual_model": "a" * 200}],
                   kind="report", outcome="fallback")
    failed = row("failed", "核算历史预警。", [start, plan, {"label": "本轮未完成", "ms": 1064}],
                 [call | {"status": "timeout", "validation": None, "latency_ms": 1000,
                          "actual_model": None, "input_tokens": None, "output_tokens": None, "total_tokens": None}],
                 outcome="failed", detail="原模型响应超时。")
    rule = row("rule", "请直接保存修改。", [start, {"label": "答复完成", "ms": 1}], kind="rule", outcome="rule")
    no_steps = row("no-steps", "早期轮次只记录用量。", [], [explain], kind="report")
    return [sample, partial, direct, fallback, failed, rule, older[0], older[2], no_steps]


def stored_round():
    """用临时报告从问答接口发起持仓补算，读回实际入库轮次。替换上游模型，不替换进度与本地算法。"""
    from tools.support.qa_records import QARecordFixture, reply
    from tools.support.qa_positions import _SHARE

    case = QARecordFixture()
    try:
        case.setUp()
        before = case.fingerprint()
        case.model.side_effect = [reply({"operations": ["local"]}),
                                  reply([{"id": "local", "dir": "未知", "t": "两月合计占 96.87%。"}])]
        row = case.ask(_SHARE)
        assert case.read() == [row] and case.fingerprint() == before
        assert case.model.await_count == 2 and not case.tool.await_count
        assert row["execution"]["outcome"] == "answered"
        return row
    finally:
        case.doCleanups()


def interrupted_rounds():
    """通过问答接口读出执行中取消、进程丢失两个不同的中断分支。"""
    from tools.support.qa_records import QARecordFixture, reply
    from tools.support.qa_positions import _HISTORY, _JOINT

    case = QARecordFixture()
    try:
        case.setUp()
        case.model.return_value = reply({"operations": ["history"], "history": _JOINT})
        case.tool.side_effect = asyncio.CancelledError()
        cancelled = case.ask(_HISTORY)
        assert cancelled["execution"]["events"][0]["status"] == "interrupted"
        assert cancelled["execution"]["outcome"] == "interrupted"
        assert [s["event_index"] for s in cancelled["steps"] if "event_index" in s] == [0]
        case.qa.store.begin(case.trace, "lost", "进程丢失示例")
        case.qa.running[case.trace] = "lost"
        assert case.read()[-1]["status"] == "pending"
        case.qa.running.pop(case.trace)
        saved, lost = case.read()
        assert saved == cancelled and "steps" not in lost and lost["execution"]["outcome"] == "interrupted"
        return [saved, lost]
    finally:
        case.doCleanups()


def same_object_update(page, rows):
    """同一数组和同一对象先追加步骤，再写入终态。记录首轮详情的 DOM 身份。"""
    result = page.evaluate("""([id,rows]) => {
      const turns = $('record-turns'), first = turns.firstElementChild.querySelector('.record-call');
      const stable = () => first.isConnected && first.open;
      const latest = {request_id:'same',question:'同一对象进度测试',status:'pending',steps:[]};
      rows.push(latest);
      taskRecords.update(id,rows);
      const entry = turns.lastElementChild;
      entry.open = true;
      const current = () => entry.querySelector('.events > li:last-child')?.innerText || '';
      latest.steps.push({label:'核对报告与快照',ms:0});
      taskRecords.update(id,rows);
      const start = current(), startKept = stable();
      latest.steps.push({label:'正在核算历史统计',ms:6094});
      taskRecords.update(id,rows);
      const progress = current(), progressKept = stable();
      Object.assign(latest,rows[0],{request_id:'same'});
      taskRecords.update(id,rows);
      return {start,progress,finish:current(),state:entry.querySelector('.tag').innerText,
              models:entry.querySelectorAll('.record-call').length,
              firstKept:startKept && progressKept && stable(),sameEntry:entry.isConnected && entry.open};
    }""", [CURRENT, rows])
    assert "核对报告与快照" in result["start"] and "6.094" in result["progress"], result
    assert "答复完成" in result["finish"] and result["state"] == "已答复" and result["models"] == 2, result
    assert result["firstKept"] and result["sameEntry"], result
    return result


def missing_id(page, rows):
    result = page.evaluate("""([id,rows]) => {
      const turns = $('record-turns');
      const missing = {...rows[0],question:'异常记录',answer:'不得串到其他轮次'};
      delete missing.request_id;
      rows.push(missing);
      taskRecords.update(id,rows);
      const entry = turns.lastElementChild;
      entry.open = true;
      taskRecords.update(id,structuredClone(rows));
      taskRecords.openAnswer('');
      taskRecords.openAnswer(undefined);
      return {request:entry.dataset.request, sameEntry:entry===turns.lastElementChild && entry.open,
              disabled:entry.querySelector('.record-head button').disabled,
              hidden:entry.querySelector('.record-answer').hidden,
              firstKept:turns.firstElementChild.querySelector('.record-call').open};
    }""", [CURRENT, rows])
    assert result == {"request": "", "sameEntry": True, "disabled": True, "hidden": True, "firstKept": True}, result
    return result


def progress_poll(edge, sample):
    """使用网页自己的提问流程与定时器，拦截全部 HTTP；响应只在此独立上下文内构造。"""
    from playwright.sync_api import expect

    data, _ = fixtures()
    base = "/api/report-qa/" + CURRENT
    issued, times, errors = [], [], []
    reply = {"rows": [], "active": True, "busy": False, "unsaved": False, "notice": ""}
    data[base] = reply

    def handle(route):
        req = route.request
        url = urlsplit(req.url)
        path = url.path
        if req.url.startswith(BASE + "/"):
            if req.method == "GET" and path == "/":
                return route.fulfill(path=STATIC / "index.html")
            if req.method == "GET" and path.startswith("/static/"):
                return route.fulfill(path=static_file(STATIC, path))
            if req.method == "GET" and path in data:
                return route.fulfill(json=data[path])
            if req.headers.get("x-qa-session") == SESSION:
                if path == base + "/ask" and req.method == "POST" and not issued:
                    issued.append((route, req.post_data_json["request_id"], monotonic()))
                    return
                if (issued and path == base + "/progress" and req.method == "GET"
                        and parse_qs(url.query).get("request_id") == [issued[0][1]]):
                    times.append(round((monotonic() - issued[0][2]) * 1000))
                    progress = [{"ms": s["ms"], "label": s["label"]} for s in sample["steps"]]
                    return route.fulfill(json={"steps": progress[:2 if len(times) == 1 else 3]})
        errors.append(path)
        route.abort()

    page = edge.new_page(viewport={"width": 1366, "height": 950}, service_workers="block")
    page.context.route("**/*", handle)
    page.on("pageerror", lambda err: errors.append(str(err)))
    page.goto(BASE)
    expect(page.locator("#start-task")).to_be_enabled()
    page.evaluate("""async ([id,key]) => {
      reportQA.issued(id,key);
      await openTask(id,false,desk.draft());
      $('records').open = true;
      $('record-qa').open = true;
      taskRecords.current();
      await reportQA.refresh();
      $('qa-input').value = '历史统计轮询验证';
      reportQA.connection();
      $('qa-composer').requestSubmit();
    }""", [CURRENT, SESSION])
    item = page.locator("#record-turns .record-round")
    expect(item).to_have_count(1)
    item.evaluate("e => e.open=true")
    expect(item.locator(".events")).to_contain_text("+63 ms")
    expect(item.locator(".events")).to_contain_text("+6.094 秒")
    assert not item.locator(".record-call").count()
    route, key, _ = issued[0]
    route.fulfill(json=reply | {"rows": [sample | {"request_id": key}]})
    expect(item.locator(".events")).to_contain_text("答复完成")
    expect(item.locator(".events .record-call")).to_have_count(2)
    count = len(times)
    page.wait_for_timeout(900)
    assert len(times) == count >= 2 and len(issued) == 1 and not errors, (times, errors)
    assert item.evaluate("e => e.open")
    page.close()
    return {"内存拦截提问次数": len(issued), "进度请求时间ms": times, "轮次": "规划→核算→答复完成，完成后停止轮询"}


def run(out):
    from playwright.sync_api import expect, sync_playwright

    routes, older = fixtures()
    rows = examples(older[CURRENT])
    rows.append(stored_round())
    rows.extend(interrupted_rounds())
    routes["/api/report-qa/" + CURRENT] = {"rows": rows, "active": False, "busy": False,
                                          "unsaved": False, "notice": ""}
    requests, errors = [], []
    files = [Path(__file__).resolve(), ROOT / "tools/browser/check_m33_ui.py", ROOT / "riskapp/qa/records/execution.py",
             STATIC / "records/records.css", STATIC / "records/records.js", STATIC / "qa/report_qa.js",
             STATIC / "core/style.css", STATIC / "index.html"]
    facts = {"范围": "合成问答经过公开投影，调用时间与用量复现样例，所有 HTTP 请求在内存截获。",
             "方式": "直接调用工作台函数与 DOM 属性，无键鼠模拟。真实模型、网关与正式服务均未连接。",
             "请求": requests, "错误": errors,
             "文件": {p.relative_to(ROOT).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest() for p in files}}

    def respond(route):
        req = route.request
        path = urlsplit(req.url).path
        if req.url.startswith(BASE + "/") and req.method == "GET":
            if path == "/":
                return route.fulfill(path=STATIC / "index.html")
            if path.startswith("/static/"):
                return route.fulfill(path=static_file(STATIC, path))
            if path in routes:
                requests.append(req.method + " " + path)
                return route.fulfill(json=routes[path])
        errors.append("未允许的请求 " + req.method + " " + path)
        return route.abort()

    with sync_playwright() as engine:
        edge = engine.chromium.launch(channel="msedge", headless=True, args=["--disable-background-networking"])
        facts["Edge"] = edge.version
        page = edge.new_page(viewport={"width": 1366, "height": 900}, service_workers="block", reduced_motion="reduce")
        page.context.route("**/*", respond)
        page.on("pageerror", lambda message: errors.append(str(message)))
        page.set_default_timeout(6000)
        page.goto(BASE)
        expect(page.locator("#history .list-row")).to_have_count(3)
        page.evaluate("id => taskRecords.inspect(id)", CURRENT)
        rounds = page.locator("#record-turns .record-round")
        expect(rounds).to_have_count(len(rows))
        expect(page.locator("#task-metrics")).to_contain_text("703")
        assert not errors, errors

        def show(i):
            item = rounds.nth(i)
            item.evaluate("e => e.open = true")
            return item

        def check_layout(name, item):
            report = facts[name + "布局"] = {}
            for width in (1366, 768, 390, 320):
                page.set_viewport_size({"width": width, "height": 900})
                info = item.evaluate("""el => {
                  const box = sel => el.querySelector(sel).getBoundingClientRect();
                  const a = box('.record-columns .plan'), b = box('.record-columns .events');
                  const overflow = Math.max(0,document.documentElement.scrollWidth-innerWidth,
                    ...[el,...el.querySelectorAll('.record-body,.record-columns,.events,.record-call,.plan')]
                    .map(e=>e.scrollWidth-e.clientWidth));
                  return {overflow, left:a.width, right:b.width, stacked:b.top >= a.bottom};
                }""")
                report[width] = info
                assert info["overflow"] <= 1, (name, width, info)
                if width == 1366:
                    assert not info["stacked"] and abs(info["left"] - info["right"]) <= 5, info
                if width <= 390:
                    assert info["stacked"], info
                if width in (1366, 390):
                    item.screenshot(path=str(out / f"{name}_{width}.png"))
            page.set_viewport_size({"width": 1366, "height": 900})

        first = show(0)
        events = first.locator(".record-columns .events")
        assert first.locator(".record-columns .plan > li").count() == 3
        assert events.locator(":scope > li").count() == 5
        assert first.locator(".record-unlinked,.record-call[open]").count() == 0
        assert events.locator(".record-call").count() == 2
        nodes = events.locator(":scope > li").all_inner_texts()
        for target, label, offset in zip(nodes, ("核对报告与快照", "模型规划", "历史统计", "模型解读", "答复完成"),
                                         ("+0 ms", "+63 ms", "+6.094 秒", "+10.203 秒", "+23 秒"), strict=True):
            assert label in target and offset in target, target
        assert "+10.203 秒" in nodes[2] and "4.109 秒" in nodes[2]
        styles = page.evaluate("""() => ['#plan','#events','.record-columns .plan','.record-columns .events']
          .map(selector => {
            const li = document.querySelector(selector + ' li');
            const line = getComputedStyle(li), dot = getComputedStyle(li,'::before');
            return [line.borderLeft, dot.width, dot.backgroundColor, dot.borderRadius];
          })""")
        assert styles[0] == styles[2] and styles[1] == styles[3] and styles[0][3] == "50%", styles
        facts["两种执行记录的竖线与节点样式"] = styles
        facts["历史统计"] = first.inner_text()
        for word in ["执行清单", "调用时间线", "模型调用 2 次", "MCP 请求 1 次", "5,443", "23 秒", "1.5.0",
                     "1.1.0", "case__history_stats", "5.913 秒", "1,415", "4.109 秒", "12.678 秒", "4,028"]:
            assert word in facts["历史统计"], (word, facts["历史统计"])
        assert "831" not in facts["历史统计"]
        check_layout("历史统计", first)
        model = events.locator(".record-call").first
        model.evaluate("e => e.open = true")
        assert events.locator(".record-call[open]").count() == 1
        facts["模型详情"] = model.inner_text()
        for word in ("831", "16", "未记录", "gemini-4-neon", "Medium"):
            assert word in facts["模型详情"], (word, facts["模型详情"])
        first.screenshot(path=str(out / "模型详情.png"))

        partial = show(1)
        facts["局部失败"] = partial.inner_text()
        for word in ("部分完成", "持仓", "risk__scenario_compare", "已拒绝", "MCP 请求 1 次", "模型调用 1 次"):
            assert word in facts["局部失败"], (word, facts["局部失败"])
        assert partial.locator(".record-columns .events > li").count() == 5
        assert partial.locator(".record-call").count() == 1
        assert "部分" in partial.locator(".record-columns .events > li").last.inner_text()
        partial.screenshot(path=str(out / "局部失败.png"))
        direct = show(2)
        facts["直接解读"] = direct.inner_text()
        assert "MCP 请求 0 次" in facts["直接解读"] and "规划" not in facts["直接解读"]
        assert direct.locator(".record-call").count() == 1
        fallback = show(3)
        fallback.locator(".record-call").evaluate("e => e.open = true")
        facts["模型返回但校验失败"] = fallback.inner_text()
        assert "采用程序结果" in facts["模型返回但校验失败"] and "校验未通过" in facts["模型返回但校验失败"]
        check_layout("长问题和长型号", fallback)
        facts["模型超时"] = show(4).inner_text()
        assert "超时" in facts["模型超时"] and "失败" in facts["模型超时"]
        rule = show(5)
        facts["规则处理"] = rule.inner_text()
        assert "模型调用 0 次" in facts["规则处理"] and not rule.locator(".record-call").count()
        legacy = show(6)
        assert legacy.locator(".record-unlinked").count() and not legacy.locator(".events .record-call").count()
        facts["无关联旧记录"] = legacy.inner_text()
        assert legacy.locator(".record-unlinked .record-call").count() == 2
        assert not legacy.locator(".record-unlinked .evt-time").count()
        legacy.screenshot(path=str(out / "未关联的旧记录.png"))
        facts["未采集旧记录"] = show(7).inner_text()
        assert "模型调用 未记录" in facts["未采集旧记录"] and "模型调用 0 次" not in facts["未采集旧记录"]
        no_steps = show(8)
        facts["只有模型明细的旧记录"] = no_steps.inner_text()
        assert "未记录时间线" in facts["只有模型明细的旧记录"] and "4,028" in facts["只有模型明细的旧记录"]
        assert no_steps.locator(".record-unlinked .record-call").count() == 1
        assert not no_steps.locator(".evt-time").count()
        saved = show(9)
        facts["接口回读"] = {"来源": "临时库问答 API，真实本地补算，离线模型替身。正式任务指纹不变。",
                         "步骤": rows[9]["steps"], "界面": saved.inner_text()}
        assert saved.locator(".events li").count() == 5
        assert saved.locator(".events .record-call").count() == 2
        assert not saved.locator(".record-unlinked").count()
        assert "MCP 请求 0 次" in saved.inner_text() and "本地持仓补算" in saved.inner_text()
        cancelled = show(10)
        events = cancelled.locator(".events > li").all_inner_texts()
        assert len(events) == 4 and "中断" in events[-1] and "中断" in events[-2], events
        assert "历史统计" in events[-2] and "结束于" not in events[-2] and events[-2].count("+") == 1
        facts["历史统计中断"] = {"步骤": rows[10]["steps"], "界面": cancelled.inner_text()}
        cancelled.screenshot(path=str(out / "调用中断.png"))
        lost = show(11)
        facts["进行中进程丢失"] = lost.inner_text()
        assert "中断" in facts["进行中进程丢失"] and "未记录时间线" in facts["进行中进程丢失"]
        assert not lost.locator(".evt-time,.record-call").count() and "模型调用 0 次" not in lost.inner_text()
        lost.screenshot(path=str(out / "失联轮次.png"))
        page.evaluate("id => taskRecords.openAnswer(id)", rows[0]["request_id"])
        expect(first.locator(".record-answer")).to_be_visible()

        def refresh(last):
            page.evaluate("([id,rows]) => taskRecords.update(id,rows)", [CURRENT, [*rows, last]])
            assert model.evaluate("e => e.open") and first.evaluate("e => e.open")

        live = {"request_id": "live", "status": "pending", "question": "正在核算的问题。"}
        refresh(live)
        latest = show(len(rows))
        assert "进行中" in latest.inner_text()
        live["steps"] = [{"label": s["label"], "ms": s["ms"]} for s in rows[0]["steps"][:3]]
        refresh(live)
        facts["实时进度"] = latest.inner_text()
        assert "6.094" in facts["实时进度"] and "答复完成" not in facts["实时进度"]
        for label in ("历史统计已完成", "历史统计未完成"):
            refresh(live | {"steps": [*live["steps"], {"label": label, "ms": 10203}]})
            end = latest.locator(".record-columns .events > li").last.inner_text()
            assert "进行中" in latest.locator(":scope > summary").inner_text()
            assert "进行中" not in end and label in end, end
            facts["等待答复时的" + label] = end
        refresh(rows[0] | {"request_id": "live"})
        assert "已答复" in latest.inner_text() and latest.locator(".record-call").count() == 2
        assert model.evaluate("e => e.open")
        expect(first.locator(".record-answer")).to_be_visible()
        facts["刷新结果"] = "进行中更新至答复完成，保留本轮展开和首轮模型详情、只读问答的展开状态。"
        facts["同一对象原地追加进度及终态"] = same_object_update(page, rows)
        facts["缺失请求编号"] = missing_id(page, rows)
        expect(page.locator("#task-metrics")).to_contain_text("703")
        expect(page.locator("#events")).not_to_contain_text("case__history_stats")
        assert sum("/api/report-qa/" in req for req in requests) == 1 and not errors, (requests, errors)
        facts["可写会话真实定时器"] = progress_poll(edge, rows[0])
        edge.close()

    with (out / "界面.json").open("x", encoding="utf8") as stream:
        json.dump(facts, stream, ensure_ascii=False, indent=2)


if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))
    folder = next(p for n in range(1, 1000) if not (p := ROOT / f"var/checks/m36-ui-v{n}").exists())
    folder.mkdir(parents=True)
    print(folder, flush=True)
    run(folder)
    print("M36 隔离 Edge 界面验证通过")
