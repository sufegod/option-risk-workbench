"""M32 连接恢复验证。Edge 使用真实前端和合成响应，所有网络请求在浏览器上下文内拦截。"""
if not __package__:
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from tools.support.assets import static_file
import hashlib
import importlib.util
import json
import sys
from pathlib import Path
from tempfile import gettempdir
from urllib.parse import urlsplit
from uuid import UUID

ROOT = Path(__file__).resolve().parents[2]
BASE = "http://127.0.0.1:19997"


def run(out):
    if importlib.util.find_spec("playwright") is None:
        sys.path.append(str(Path(gettempdir()) / "option-risk-qa/Lib/site-packages"))
    from playwright.sync_api import expect, sync_playwright

    from tools.browser import check_m33_ui as fixture

    routes, rounds = fixture.fixtures()
    primary, submitted = fixture.CURRENT, fixture.OTHER
    other_day = {"data_id": "fixture-earlier", "as_of": "2026-11-27", "source": "real"}
    routes["/api/samples"].append(other_day)
    routes["/api/models"] = [{"provider": "kimi", "name": "隔离测试", "configured": True,
                             "model": "formal-model", "models": [
                                 {"id": "formal-model", "name": "演示模型", "efforts": ["low", "medium"],
                                  "default_effort": "medium"}]}]
    routes["/api/model-admin/overview"] = {
        "managed": True, "accounts": [],
        "selection": {"provider": "kimi", "model": "formal-model", "reasoning_effort": "medium"}}
    instance, gateway, reachable = "first", "healthy", True
    mode, submission, reads = "session", None, 0
    requests, errors, qa_auth, transitions = [], [], [], []
    submitted_path = "/api/tasks/" + submitted
    finished = routes[submitted_path]
    # 只有合成服务接收 POST 后，任务才能出现在列表或查询结果中。
    saved = next(item for item in routes["/api/tasks"] if item["trace_id"] == submitted)
    routes["/api/tasks"].remove(saved)
    facts = {
        "方式": "本机 Edge 加载工作台静态文件。全部网络流量由 Playwright 拦截，未连接实际服务或模型。",
        "限制": "直接调用页面函数及设置 DOM 属性。服务中断、重启、受理后回执丢失均由合成响应复现。",
        "请求": requests, "状态变化": transitions, "错误": errors,
        "文件": {p.relative_to(ROOT).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
                 for p in [Path(__file__).resolve(), Path(fixture.__file__).resolve(),
                           *fixture.STATIC.rglob("*.*")] if p.is_file()},
    }

    def intercept(route):
        nonlocal submission, reads
        req = route.request
        if not req.url.startswith(BASE + "/"):
            errors.append("已阻断非隔离请求")
            return route.abort()
        url = urlsplit(req.url)
        path = url.path
        if path == "/":
            return route.fulfill(path=fixture.STATIC / "index.html")
        if path.startswith("/static/"):
            return route.fulfill(path=static_file(fixture.STATIC, path))
        requests.append(req.method + " " + path + ("?" + url.query if url.query else ""))
        if req.method == "POST" and path == "/api/tasks" and mode == "lost":
            if submission:
                errors.append("重复创建任务")
                return route.abort()
            submission = req.headers.get("x-submission-id")
            if not submission or str(UUID(submission)) != submission or req.headers.get("x-report-qa") != "start":
                errors.append("提交标识或问答请求头不符")
            payload = req.post_data_json
            if any(payload.get(k) != finished["inputs"][k] for k in ("data_id", "provider", "model",
                                                                    "reasoning_effort", "goal")):
                errors.append("提交与界面条件不符")
            routes["/api/tasks"].insert(0, saved)
            return route.abort("connectionclosed")
        if req.method != "GET":
            errors.append("意外写请求 " + path)
            return route.abort()
        if path == "/api/health":
            if not reachable:
                return route.abort("connectionfailed")
            return route.fulfill(json=routes[path] | {"instance_id": instance})
        if path == "/api/gateway/status":
            if url.query != "builtin=1":
                errors.append("不应探测外部 MCP 服务")
            if gateway == "failed":
                return route.fulfill(status=503, json={"detail": "合成网关异常"})
            data = routes[path]
            if gateway == "case":
                data = dict(data, services=[s for s in data["services"] if not any(
                    t["name"] == "case__search_cases" for t in s["tools"])])
            return route.fulfill(json=data)
        if path.startswith("/api/report-qa/"):
            trace = path.split("/")[3]
            token = req.headers.get("x-qa-session")
            if path != "/api/report-qa/" + trace or req.headers.get("x-report-qa") != "local" or trace not in rounds:
                errors.append("意外的问答路径或请求头")
                return route.abort()
            if instance != "first" and "x-qa-session" in req.headers:
                errors.append("网页服务实例变更后仍发送旧问答会话标识")
            if token and (token != fixture.SESSION or trace != primary):
                errors.append("问答凭据与任务不符")
            qa_auth.append(bool(token))
            return route.fulfill(json={"active": instance == "first" and bool(token), "rows": rounds[trace],
                                       "busy": False, "unsaved": False, "notice": ""})
        if submission and path == "/api/submissions/" + submission:
            return route.fulfill(json={"trace_id": submitted})
        if path.startswith(submitted_path):
            if not submission:
                errors.append("未提交就查询新任务")
                return route.abort()
            if path == submitted_path:
                reads += 1
                if reads == 1:
                    return route.fulfill(json=saved | {"status": "running", "report_path": None})
            if path == submitted_path + "/events" and url.query == "after=1":
                # 首次读取运行中任务后，依据原时间线的游标订阅，收到完成通知再读结果。
                return route.fulfill(content_type="text/event-stream", body="event: done\ndata: {}\n\n")
        if path in routes:
            return route.fulfill(json=routes[path])
        errors.append("意外请求 " + path)
        return route.abort()

    with sync_playwright() as engine:
        edge = engine.chromium.launch(channel="msedge", headless=True, args=["--disable-background-networking"])
        facts["Edge"] = edge.version

        def workbench():
            page = edge.new_page(viewport={"width": 1366, "height": 900}, service_workers="block",
                                 reduced_motion="reduce")
            page.set_default_timeout(8000)
            page.context.route("**/*", intercept)
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.goto(BASE)
            expect(page.locator("#start-task")).to_be_enabled()
            expect(page.locator("#history .list-row")).to_have_count(2)
            page.evaluate("linkState.check()")
            assert page.evaluate("selectedModel().id") == "formal-model"
            assert not errors, errors
            return page

        page = workbench()
        loc, evaluate = page.locator, page.evaluate

        def check(expected):
            evaluate("linkState.check()")
            state = evaluate("""() => ({state:$('connection-state').dataset.state, offline:linkState.offline,
                label:$('connection-state').textContent, reason:$('connection-reason').textContent,
                runDisabled:$('start-task').disabled, sendDisabled:$('qa-send').disabled})""")
            transitions.append(state)
            assert state["state"] == expected and state["offline"] == (expected == "offline"), state
            assert not errors, errors
            return state

        evaluate("""async ([id,token,request]) => {
          reportQA.issued(id,token);
          await openTask(id,false,desk.draft());
          reportQA.locate(id,request);
        }""", [primary, fixture.SESSION, fixture.SHARED])
        expect(loc("#narrative")).to_contain_text("当前报告原文")
        expect(loc("#qa-turns .qa-turn")).to_have_count(3)
        expect(loc("#qa-composer")).to_be_visible()
        evaluate("""earlier => {
          selectDate(earlier);
          selectProvider("formal-model", "low");
          $("goal").value = "仅调整草稿中的分析目标";
          $("qa-input").value = "保留未发送的草稿";
          reportQA.connection();
          setSubmitState();
        }""", other_day)
        expect(loc("#qa-send")).to_be_enabled()

        def retained():
            return evaluate("""() => ({draft:desk.draft(), date:$("trade-day").value,
              report:$("narrative").textContent, snapshot:snapshot.data_id, task:active.id,
              answer:$("qa-turns").textContent, qa:reportQA.currentId(), draftQA:$("qa-input").value})""")

        before = retained()
        assert before["draft"]["choice"]["reasoning_effort"] == "low" and before["date"] == "27"
        assert before["draft"]["request"]["data_id"] == other_day["data_id"] and before["snapshot"] == "fixture"
        gateway = "failed"
        assert "网关" in check("degraded")["reason"]
        gateway = "case"
        partial = check("degraded")
        assert "案例" in partial["reason"] and not partial["runDisabled"]
        gateway = "healthy"
        check("ok")
        reachable = False
        assert not check("connecting")["runDisabled"]
        blocked = check("offline")
        assert blocked["runDisabled"] and blocked["sendDisabled"]
        assert evaluate("$('save-gateway').inert && $('sync-models').inert")
        evaluate("submit({preventDefault(){}})")
        assert evaluate("""async () => {
          try { await linkState.request('/api/tasks', {method:'POST'}); return false; }
          catch (error) { return error.message.includes('未提交'); }
        }""")
        assert retained() == before
        loc("#connection-warning").screenshot(path=str(out / "离线提醒.png"))
        reachable = True
        check("ok")
        expect(loc("#qa-send")).to_be_enabled()
        expect(loc("#start-task")).to_be_enabled()
        expect(loc("#connection-warning")).to_be_hidden()
        assert evaluate("!$('save-gateway').inert && !$('sync-models').inert")
        assert retained() == before and qa_auth[-1]
        facts["同实例重连"] = {"保留条件与上次结果": True, "界面日期": before["date"],
                              "报告快照": before["snapshot"], "问答仍可继续": True}
        assert qa_auth and all(qa_auth)
        before_restart = len(qa_auth)
        instance = "second"
        # 先核实实例变更触发的首个自动读取，再独立核实手动刷新。两次都不能发旧令牌。
        with page.expect_response(BASE + "/api/report-qa/" + primary):
            check("ok")
        page.wait_for_function("!$('qa-refresh').disabled")
        assert qa_auth[before_restart:] == [False]
        expect(loc("#qa-input")).to_have_js_property("readOnly", True)
        expect(loc("#qa-input")).to_have_value(before["draftQA"])
        expect(loc("#qa-input")).to_be_visible()
        expect(loc("#qa-send")).to_be_disabled()
        expect(loc("#qa-label")).to_have_text("查看问答")
        expect(loc("#qa-status")).to_contain_text("草稿")
        evaluate("reportQA.refresh()")
        assert retained() == before and qa_auth[before_restart:] == [False, False]
        loc("#qa-panel").screenshot(path=str(out / "重启后问答.png"))
        facts["异实例恢复"] = {"报告和未发送草稿保留": True, "输入只读且不能发送": True,
                              "自动读取和主动刷新携带旧会话标识": qa_auth[before_restart:]}
        assert not any(r.startswith("POST ") for r in requests), requests
        page.close()

        mode = "lost"
        page = workbench()
        loc, evaluate = page.locator, page.evaluate
        evaluate("""async goal => {
          $("goal").value = goal;
          await submit({preventDefault(){}});
          await submit({preventDefault(){}});
        }""", finished["inputs"]["goal"])
        expect(loc("#form-message")).to_contain_text("不会自动重复提交")
        expect(loc("#start-task")).to_be_disabled()
        assert submission and evaluate("pendingSubmission.id") == submission
        page.wait_for_function("id => active?.id === id && !active.running && !submitting", arg=submitted)
        expect(loc("#narrative")).to_contain_text(finished["result"]["report"]["narrative"])
        expect(loc("#history .list-row")).to_have_count(3)
        expect(loc("#trace-id")).to_have_text(submitted)
        expect(loc("#start-task")).to_be_enabled()
        evaluate("checkSubmission()")
        check("ok")
        assert requests.count("GET /api/submissions/" + submission) == 1
        assert "GET " + submitted_path + "/events?after=1" in requests and reads == 2
        assert [req for req in requests if req.startswith("POST ")] == ["POST /api/tasks"], requests
        assert not errors, errors
        facts["受理后回执丢失"] = {"创建请求": 1, "按原提交号查询": 1, "按原任务编号读取": reads,
                                "时间线": "从事件 1 后恢复，收到完成通知并显示原任务报告"}
        edge.close()
    with (out / "界面.json").open("x", encoding="utf-8") as stream:
        json.dump(facts, stream, ensure_ascii=False, indent=2)


if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))
    folder = next(p for n in range(1, 1000) if not (p := ROOT / f"var/checks/m32-ui-v{n}").exists())
    folder.mkdir(parents=True)
    print(folder, flush=True)
    run(folder)
    print("M32 隔离 Edge 连接恢复验证通过")
