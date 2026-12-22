"""M33 任务记录隔离验证。只调用页面函数和 DOM 属性，所有请求由内存中的夹具接管。"""
if not __package__:
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from tools.support.assets import static_file
import hashlib
import importlib.util
import json
import sys
from itertools import pairwise
from pathlib import Path
from tempfile import gettempdir
from time import monotonic
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[2]
STATIC = ROOT / "riskapp/static"
BASE = "http://127.0.0.1:19998"
CURRENT, OTHER, FAILED = ("web-" + letter * 32 for letter in "abc")
SHARED = "11111111-1111-4111-8111-111111111111"
AT = "2026-12-15T04:05:06.111+00:00"
SESSION = "session-for-synthetic-current-report-only"


def fixtures():
    from riskapp.integrations.mcp.client import BUILTIN_TITLES, SERVICE_NAMES
    from riskapp.qa.records.execution import public_row
    from riskapp.agent.catalog import public_skills, public_tools

    snap = {"data_id": "fixture", "as_of": "2026-11-30", "source": "real"}
    tasks, rounds = [], {}
    routes = {
        "/api/market-sync": {"state": "disabled", "needs_check": False},
        "/api/health": {"status": "ok", "service": "option-risk-web", "busy": False},
        "/api/gateway/status": {"checked_at": AT, "services": [
            {"name": name, "status": "online", "enabled": True, "external": False,
             "tools": [{"name": tool, "allowed": True, "available": True, "discovered": True}
                       for tool in BUILTIN_TITLES if tool.startswith(name + "__")]} for name in SERVICE_NAMES]},
        "/api/skills": public_skills(), "/api/gateway/tools": public_tools(set(BUILTIN_TITLES)),
        "/api/desk/catalog": {"portfolios": [], "scenarios": [{"id": "S01", "name": "常态"}]},
        "/api/models": [], "/api/model-admin/overview": {"managed": False, "accounts": []},
        "/api/samples": [snap], "/api/snapshots/fixture": snap | {"rows": []}, "/api/tasks": tasks,
    }
    for trace, title in [(CURRENT, "当前"), (OTHER, "历史"), (FAILED, "失败")]:
        failed = trace == FAILED
        result = {
            "skills": ["surface" if trace == CURRENT else "greeks"],
            "risk": {"workbench": {"base_data_id": "fixture", "portfolio": None}, "alert_level": 0},
            "report": {"narrative": title + "报告原文，仅供隔离验证。"}, "case": {"status": "no_alert"},
            "model_calls": [{"actual_model": "formal-model-v1"}],
        }
        task = {"trace_id": trace, "status": "failed" if failed else "completed", "created_at": AT,
                "report_path": None if failed else "report.json", "tokens": 703, "elapsed_ms": 2100,
                "inputs": snap | {"provider": "kimi", "model": "formal-model", "reasoning_effort": "medium",
                                  "goal": title + "正式任务"},
                "result": {"error": "隔离故障"} if failed else result,
                "plan": [{"tool": "market__get_iv_surface", "run_if": "always"}]}
        tasks.append({k: v for k, v in task.items() if k not in ("plan", "result")})
        routes["/api/tasks/" + trace] = task
        routes["/api/tasks/" + trace + "/timeline"] = [
            {"event_type": "tool", "event_id": 1, "created_at": AT, "tool": "market__get_iv_surface",
             "status": "failed" if failed else "ok", "summary": title + "正式事件", "elapsed_ms": 19}]
        if failed:
            continue
        # 两份报告使用相同请求号和行情日期，必须按任务编号隔离。
        row = {"request_id": SHARED, "question": title + "报告中，如何复核近 30 日的预警与持仓？",
               "answer": title + "问答正文，仅展示可核实的结果。", "quote": result["report"]["narrative"],
               "created_at": AT, "elapsed_ms": 338, "status": "answered", "detail": ""}
        call = {"status": "ok", "model": "qa-model", "actual_model": "qa-model-v1", "reasoning_effort": "high",
                "input_tokens": 33, "output_tokens": 8, "reasoning_tokens": 2, "latency_ms": 120, "total_tokens": 41}
        usage = {"kind": "calculation", "outcome": "fallback",
                 "skills": {"report_qa": "1.0.2", "historical_statistics": "1.0.3"},
                 "calls": [call | {"stage": "plan", "validation": "passed"},
                           call | {"stage": "explain", "validation": "rejected"}],
                 "events": [{"operation": "case__history_stats", "status": "ok", "elapsed_ms": 64},
                            {"operation": "local", "status": "ok", "elapsed_ms": 3}],
                 "steps": [{"label": text, "ms": t} for text, t in [("核对报告与快照", 0),
                           ("原模型确认计算范围", 4), ("正在核算历史统计", 130), ("历史统计已完成", 194),
                           ("正在核算持仓补算", 195), ("持仓补算已完成", 198),
                           ("原模型解读核算结果", 207), ("答复完成", 338)]]}
        rounds[trace] = [public_row(row | {"usage": usage})]
        if trace == CURRENT:
            rounds[trace].extend([
                public_row(row | {"request_id": "second", "question": "请直接修改持仓并保存。", "quote": "",
                                  "answer": "问答只读。", "usage": {"kind": "rule", "outcome": "rule",
                                                                  "calls": [], "events": [], "skills": {}}}),
                public_row(row | {"request_id": "legacy", "question": "早期记录", "quote": "", "usage": None}),
            ])
    return routes, rounds


def run(out):
    if importlib.util.find_spec("playwright") is None:
        # 沿用现有界面验证环境的包，不切换解释器，不联网安装。
        sys.path.append(str(Path(gettempdir()) / "option-risk-qa/Lib/site-packages"))
    from playwright.sync_api import expect, sync_playwright

    routes, rounds = fixtures()
    requests, errors, held, polling = [], [], [], []
    poll_times = []
    pause = None
    facts = {
        "方式": "真实静态文件。合成任务、快照和问答数据，使用后端公开字段投影。所有 HTTP 请求本地拦截。",
        "范围": "直接调用页面函数和设置 DOM 属性，无模拟键鼠操作。清空以只读接口返回空记录复现。",
        "请求": requests, "错误": errors,
        "文件": {f.relative_to(ROOT).as_posix(): hashlib.sha256(f.read_bytes()).hexdigest()
                 for f in [Path(__file__).resolve(), ROOT / "riskapp/qa/records/execution.py", *STATIC.rglob("*.*")] if f.is_file()},
    }

    def route_request(route):
        req = route.request
        if not req.url.startswith(BASE + "/"):
            errors.append("发现非隔离请求，已拒绝")
            return route.abort()
        url = urlsplit(req.url)
        path = url.path
        if path == "/":
            return route.fulfill(path=STATIC / "index.html")
        if path.startswith("/static/"):
            return route.fulfill(path=static_file(STATIC, path))
        requests.append(req.method + " " + path + ("?" + url.query if url.query else ""))
        if path == "/api/gateway/status" and url.query != "builtin=1":
            errors.append("意外请求外部网关状态")
        if path.startswith("/api/report-qa/"):
            task = path.split("/")[3]
            headers = req.headers
            if headers.get("x-report-qa") != "local":
                errors.append("问答缺少本机标记")
            session = headers.get("x-qa-session")
            if session and (task != CURRENT or session != SESSION):
                errors.append("问答凭据跨任务")
            if req.method == "POST" and path == "/api/report-qa/" + CURRENT + "/end":
                return route.fulfill(json={"active": False})
            if req.method == "GET" and task in rounds and path.endswith("/" + task):
                data = {"rows": rounds[task], "active": bool(session), "busy": False, "unsaved": False, "notice": ""}
                if task == OTHER and polling:
                    poll_times.append(monotonic())
                    return route.fulfill(json=data | {"rows": polling.pop(0), "busy": bool(polling)})
                if task == pause:
                    held.append((route, data))
                    return None
                return route.fulfill(json=data)
        if req.method == "GET" and path in routes:
            return route.fulfill(json=routes[path])
        errors.append("意外请求 " + requests[-1])
        return route.abort()

    with sync_playwright() as engine:
        edge = engine.chromium.launch(channel="msedge", headless=True, args=["--disable-background-networking"])
        page = edge.new_page(viewport={"width": 1366, "height": 900}, service_workers="block", reduced_motion="reduce")
        facts["Edge"] = edge.version
        page.set_default_timeout(8000)
        page.context.route("**/*", route_request)
        page.on("pageerror", lambda error: errors.append(str(error)))
        loc = page.locator
        evaluate = page.evaluate
        page.goto(BASE)
        expect(loc("#history .list-row")).to_have_count(3)
        expect(loc("#start-task")).to_be_enabled()
        assert not errors, errors
        assert not [r for r in requests if "report-qa/" in r]
        assert not evaluate("$('records').open")
        evaluate("async ([id,token]) => {reportQA.issued(id,token); await openTask(id,false,desk.draft());}",
                 [CURRENT, SESSION])
        expect(loc("#narrative")).to_contain_text("当前报告原文")
        assert evaluate("reportQA.currentId()") == CURRENT
        assert not errors, errors
        evaluate("() => { $('records').open=true; $('record-qa').open=true; $('execution').open=true; }")
        expect(loc("#record-turns .record-round")).to_have_count(3)

        def formal(title, trace):
            expect(loc("#trace-id")).to_have_text(trace)
            expect(loc("#events")).to_contain_text(title + "正式事件")
            expect(loc("#task-details")).to_contain_text(title + "正式任务")
            expect(loc("#task-metrics")).to_contain_text("703")
            expect(loc("#events")).not_to_contain_text("case__history_stats")
            if trace != FAILED:
                expect(loc("#skills")).to_contain_text("波动率曲面" if trace == CURRENT else "Greeks")
                expect(loc("#skills")).not_to_contain_text("report_qa")
            assert not errors, errors

        def layout(name):
            overflow = {}
            for width in (1366, 768, 390, 320):
                page.set_viewport_size({"width": width, "height": 900})
                deltas = evaluate("""() => Object.fromEntries([['page',document.documentElement.scrollWidth-innerWidth],
                  ...['#records','#record-qa','.record-body','.record-round','.record-round > summary',
                      '.record-source','#history'].map(
                    s => [s, Math.max(0,...Array.from(document.querySelectorAll(s),e=>e.scrollWidth-e.clientWidth))])])""")
                delta = max(deltas.values())
                overflow[width] = delta
                assert delta <= 1, (name, width, deltas)
                if width in (1366, 390):
                    loc("#records").screenshot(path=str(out / f"{name}_{width}.png"))
            page.set_viewport_size({"width": 1366, "height": 900})
            facts[name + "横向溢出像素"] = overflow

        formal("当前", CURRENT)
        current = loc("#record-turns .record-round")
        expect(current.nth(1).locator(":scope > summary")).to_contain_text("模型调用 0 次")
        expect(current.nth(2).locator(":scope > summary")).to_contain_text("模型调用 未记录")
        evaluate("([task,id]) => taskRecords.locate(task,id)", [CURRENT, SHARED])
        expect(current.first.locator(":scope > summary")).to_be_focused()
        for text in ("采用程序结果", "模型调用 2 次", "MCP 请求 1 次", "Tokens 82", "校验未通过",
                     "qa-model-v1", "v1.0.2", "本地持仓补算", "case__history_stats", "累计耗时", "338 ms"):
            expect(current.first).to_contain_text(text)
        facts["当前任务"] = current.first.inner_text()
        layout("当前执行记录")
        evaluate("taskRecords.select(1)")
        expect(loc("#archive")).to_be_visible()
        expect(loc("#record-execution")).to_be_hidden()
        expect(loc("#history [data-replay]")).to_have_count(2)
        layout("历史任务")
        evaluate("taskRecords.select(0)")
        evaluate("id => taskRecords.openAnswer(id)", SHARED)
        expect(loc("#qa-panel")).to_be_visible()
        expect(loc("#qa-turns .qa-turn")).to_have_count(3)
        expect(loc("#qa-composer")).to_be_visible()
        expect(loc("#qa-turns .qa-turn").first).to_contain_text("当前问答正文")
        expect(loc("#qa-turns .qa-turn").first).to_be_focused()
        expect(loc("#qa-turns .qa-round-link button")).to_have_count(3)
        evaluate("([task,id]) => taskRecords.locate(task,id)", [CURRENT, "second"])
        expect(current.nth(1).locator(":scope > summary")).to_be_focused()
        facts["当前问答定位"] = "可写会话中定位第一轮，随后定位第二轮执行记录"
        evaluate("taskRecords.select(1)")
        evaluate("id => taskRecords.inspect(id)", OTHER)
        expect(current).to_have_count(1)
        formal("历史", OTHER)
        expect(loc("#narrative")).to_contain_text("当前报告原文")
        assert evaluate("reportQA.currentId()") == CURRENT
        assert evaluate("active.id") == CURRENT
        assert not any("POST" in req for req in requests), requests
        evaluate("([task,id]) => taskRecords.locate(task,id)", [OTHER, SHARED])
        evaluate("id => taskRecords.openAnswer(id)", SHARED)
        expect(current.first.locator(".record-answer")).to_be_visible()
        expect(current.first.locator(".record-answer")).to_contain_text("历史问答正文")
        expect(loc("#qa-turns")).not_to_contain_text("历史问答正文")
        expect(loc("#narrative")).to_contain_text("当前报告原文")
        facts["跨报告同请求号"] = current.first.locator(".record-answer").inner_text()
        # 同号任务直接切换。旧任务同时打开只读正文与模型详情，新任务必须独立初始化。
        current.first.locator(".record-call").first.evaluate("e => e.open=true")
        previous = current.first.element_handle()
        evaluate("id => taskRecords.inspect(id)", CURRENT)
        expect(current).to_have_count(3)
        formal("当前", CURRENT)
        assert not previous.evaluate("e => e.isConnected")
        assert not current.first.evaluate("e => e.open || e.querySelector('.record-call[open]') !== null")
        expect(current.first.locator(".record-answer")).to_be_hidden()
        expect(current.first).not_to_contain_text("历史问答正文")
        current.first.evaluate("e => {e.open=true; e.querySelector('.record-call').open=true;}")
        facts["同号任务直切"] = "从已展开模型及只读答复的历史记录切回同号当前任务，旧节点已移除，本轮与模型均收起，无旧答复。"

        # 只读任务不走抽屉的会话进度接口。让页面按真实定时器轮询，只替换三次 HTTP 响应。
        waiting = {"question": "只读进度", "request_id": SHARED, "status": "pending"}
        polling.extend([[waiting], [dict(waiting, steps=[{"label": "正在核算持仓补算", "ms": 127}])], rounds[OTHER]])
        evaluate("id => taskRecords.inspect(id)", OTHER)
        expect(current).to_have_count(1)
        expect(current.first).to_contain_text("只读进度")
        assert not current.first.evaluate("e => e.open || e.querySelector('.record-call[open]') !== null")
        current.first.evaluate("e => e.open=true")
        expect(current.first).to_contain_text("+127 ms")
        expect(current.first).to_contain_text("采用程序结果")
        assert len(poll_times) == 3 and not polling and current.first.evaluate("e => e.open")
        intervals = [round(1000 * (b - a)) for a, b in pairwise(poll_times)]
        assert min(intervals) >= 1700, intervals
        facts["只读记录自动轮询"] = {"GET次数": 3, "请求间隔ms": intervals, "状态": "等待→+127 ms→采用程序结果，轮次保持展开"}
        formal("历史", OTHER)
        assert not any("POST" in req for req in requests)
        latest = rounds[CURRENT] + [{"request_id": "progress", "status": "pending", "question": "本次计算中",
                                     "steps": [{"label": "正在核算历史统计", "ms": 126}]}]
        evaluate("([id,rows]) => taskRecords.update(id,rows)", [CURRENT, latest])
        expect(current).to_have_count(1)
        expect(loc("#record-turns")).not_to_contain_text("本次计算中")
        evaluate("taskRecords.current()")
        expect(current).to_have_count(4)
        expect(current.last.locator(":scope > summary")).to_contain_text("进行中")
        expect(current.last).to_contain_text("126 ms")
        latest[-1].update(status="unsaved", execution={"outcome": "partial"})
        evaluate("([id,rows]) => taskRecords.update(id,rows)", [CURRENT, latest])
        expect(current.last.locator(":scope > summary")).to_contain_text("部分完成 · 未保存")
        evaluate("([id,rows]) => taskRecords.update(id,rows)", [CURRENT, rounds[CURRENT]])
        expect(current).to_have_count(3)
        facts["进度与未保存"] = "历史列表不受当前轮次的进度刷新影响，返回当前后显示累计耗时和未保存标识"
        formal("当前", CURRENT)
        expect(loc("#record-turns")).not_to_contain_text("历史问答正文")

        # 旧任务迟到的问答不能覆盖新选中的历史任务或当前报告。
        pause = OTHER
        evaluate("id => taskRecords.inspect(id)", OTHER)
        for _ in range(200):
            if held:
                break
            page.wait_for_timeout(20)
        assert len(held) == 1, requests
        pause = None
        evaluate("id => taskRecords.inspect(id)", FAILED)
        formal("失败", FAILED)
        expect(loc("#record-turns")).to_contain_text("尚无正式报告")
        pending, old = held.pop()
        pending.fulfill(json=old)
        evaluate("() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(() => resolve())))")
        expect(current).to_have_count(0)
        formal("失败", FAILED)
        assert not any("/api/report-qa/" + FAILED in req for req in requests)
        facts["迟到响应"] = "切换至无报告任务，迟到的历史问答没有覆盖当前记录"

        evaluate("taskRecords.current()")
        rounds[CURRENT] = []
        evaluate("reportQA.refresh()")
        expect(loc("#qa-turns .qa-turn")).to_have_count(0)
        expect(current).to_have_count(0)
        expect(loc("#record-turns")).to_contain_text("暂无问答记录")
        formal("当前", CURRENT)
        expect(loc("#narrative")).to_contain_text("当前报告原文")
        facts["清空后刷新"] = "问答抽屉与执行记录同时清空，正式记录与报告保留"

        evaluate("id => window.replayTask(id)", OTHER)
        expect(loc("#narrative")).to_contain_text("历史报告原文")
        evaluate("([task,id]) => taskRecords.locate(task,id)", [OTHER, SHARED])
        expect(current).to_have_count(1)
        evaluate("id => taskRecords.openAnswer(id)", SHARED)
        expect(loc("#qa-panel")).to_be_visible()
        expect(loc("#qa-turns .qa-turn")).to_have_count(1)
        expect(loc("#qa-turns .qa-turn")).to_be_focused()
        expect(loc("#qa-turns")).to_contain_text("历史问答正文")
        expect(loc("#qa-composer")).to_be_hidden()
        formal("历史", OTHER)
        facts["显式历史回放"] = "原会话结束，回放报告中的问答只读且可定位"
        assert not errors, errors
        assert [r for r in requests if r.startswith("POST")] == ["POST /api/report-qa/" + CURRENT + "/end"], requests
        edge.close()
    with (out / "界面.json").open("x", encoding="utf8") as stream:
        json.dump(facts, stream, ensure_ascii=False, indent=2)


if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))
    folder = next(p for n in range(1, 1000) if not (p := ROOT / f"var/checks/m33-ui-v{n}").exists())
    folder.mkdir(parents=True)
    print(folder, flush=True)
    run(folder)
    print("M33 隔离 Edge 任务记录验证通过")
