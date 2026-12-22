"""默认以演示回执核对界面，--captured 使用同一快照下的实际隔离归档。不模拟键鼠。"""
if not __package__:
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from tools.support.assets import static_file
import argparse
import hashlib
import json
import re
import sys
from pathlib import Path
from urllib.parse import urlsplit

from tools.browser.check_m33_ui import AT, BASE, CURRENT, OTHER, ROOT, STATIC, fixtures

sys.path.insert(0, str(ROOT))
from riskapp.qa.records.execution import public_row

BAD_DRAFT = ("此句是受控错误草稿", "关联持仓净 Vega 与全仓同向")
KEPT = "近端和远端波动率若反向变化，合计净额会掩盖各期限的风险。"
CHECKS = ROOT / "var/checks"


def redacted(text):
    """保留业务结论与校验枚举，禁止输出模型草稿、凭据与服务内部配置。"""
    if any(v in text for v in (*BAD_DRAFT, "DO_NOT_SHOW")) or re.search(
            r"(?i)(?:Bearer\s+[\w.=-]{8,}|sk-[\w-]{16,}|AIza[\w-]{16,}|"
            r'"(?:api[_-]?key|prompt|draft|raw_text|authorization|service_key)"\s*:)', text):
        raise AssertionError("校验输出含未经批准的内容，未保存页面证据")


def captured(args, proof):
    """使用输入文件里的真实任务与公开问答，按实际任务编号分组，无合成问答兜底。"""
    routes, _ = fixtures()
    routes["/api/report-qa/" + OTHER] = dict(rows=[], active=False, busy=False, notice="", unsaved=False)
    proof["范围"] = ("M42 使用受控回退的任务、时间线和归档原文。M43 使用同版受控联调落库后回读的公开问答。"
                   "页面其他初始化请求使用隔离路由，实时阶段按当轮事件前缀回放。全程无键鼠操作，未请求模型或生产服务。")
    proof["版本摘要"] = args.snapshot
    sources = proof["来源"] = {}

    def load(path):
        if not path.is_file() and path.name == str(path):
            path = CHECKS / path
        content = path.read_bytes()
        data = json.loads(content)
        assert data["版本摘要"] == args.snapshot, f"{path.name} 版本摘要不符"
        sources[path.name] = hashlib.sha256(content).hexdigest()
        return data

    def add(task, events=None):
        trace = task["trace_id"]
        assert task["status"] in ("completed", "partial") and task["report_path"]
        path = "/api/tasks/" + trace
        if path in routes:
            assert routes[path] == task, "同一编号的任务不一致"
        routes[path] = task
        if events is not None:
            routes[path + "/timeline"] = events
        routes.setdefault("/api/report-qa/" + trace, dict(rows=[], active=False, busy=False, notice="", unsaved=False))
        return trace

    mixed = load(args.mixed)
    task, reading = mixed["task"], mixed["reading"]
    assert reading == task["result"]["report"]["reading"]
    assert reading["generation"] == "mixed" and "portfolio" in reading["model_sections"]
    assert "portfolio" not in reading["fallback_sections"]
    checks = {c["id"]: c for c in reading["portfolio_checks"]}
    assert checks["impact"]["status"] == "local" and checks["impact"]["reason"] == "敏感度方向比较不符"
    assert checks["term"]["status"] == "model"
    assert any(e["event_type"] == "narrative" for e in mixed["timeline"])
    redacted(json.dumps([task, mixed["timeline"]], ensure_ascii=False))
    formal = add(task, mixed["timeline"])
    rows = {}
    for key, name in (("history", "link"), ("rank", "rank"), ("empty", "empty"), ("partial", "partial")):
        # 选用最新一组受控回执。缺项或跨版立即失败，不能回退到旧版或演示数据。
        path = args.partial if key == "partial" else max(
            CHECKS.glob(f"M43_隔离{name}_v*.json"), key=lambda p: int(p.stem.rsplit("_v", 1)[1]))
        source = load(path)
        row = source["ui_row"]
        assert row["timeline"] == source["回看"]
        assert row["answer"] == source["答复"] and row["question"] == source["问题"]
        assert row["status"] == "answered"
        if key == "partial":
            assert row["execution"]["outcome"] == "partial"
            assert source["停止"] == "partial" and source["MCP"][0]["受控失败"]
            proof["故障注入"] = source["MCP"][0]["受控失败"]
        redacted(json.dumps(row, ensure_ascii=False))
        trace = add(source["ui_task"])
        routes["/api/report-qa/" + trace]["rows"].append(row)
        rows[key] = (trace, row)
    return routes, formal, rows


def example(rid, question, actions, calls, *, adjust=False, partial=False, empty=False):
    events, timeline = [], []

    def emit(code, state="ok", **params):
        timeline.append(dict(code=code, state=state, ms=len(timeline) * 100, at=AT, **params))

    emit("verify", "start")
    emit("plan", call_index=0)
    emit("route", "passed", actions=actions, reason="pending" if adjust else None)
    if adjust:
        emit("action", "start", action="read", number=1, scope="linked")
        emit("action", action="read", number=1, scope="linked", hits=4, metrics=["concentration"])
        emit("replan", "start")
        emit("replan", call_index=1)
        emit("adjust", "passed", reason="linked", metrics=["concentration"], hits=4, depends_on=[1])
        emit("action", "start", action="history", number=2, depends_on=[1], metrics=["concentration"])
        emit("gateway", "start", action="history", operation="alerts", count=20, metrics=["concentration"])
        emit("action", "failed" if partial else "ok", action="history", number=2, depends_on=[1],
             operation="alerts", metrics=["concentration"], count=20)
        events.append(dict(operation="case__history_stats", status="failed" if partial else "ok"))
    else:
        emit("action", "start", action="rank", number=1, greek="gamma", top=2, scope="region" if empty else "all")
        emit("action", action="rank", number=1, greek="gamma", top=2, hits=0 if empty else 2,
             scope="region" if empty else "all")
        if not empty:
            emit("action", "start", action="scenario", number=2, reason="ranked", depends_on=[1])
            emit("action", action="scenario", number=2, reason="ranked", depends_on=[1])
            events.append(dict(operation="risk__scenario_compare", status="ok"))
    emit("explain", call_index=len(calls) - 1)
    emit("stop", "done", reason="no_evidence" if empty else "partial" if partial else "enough",
         actions_used=1 if empty else 2, models_used=len(calls))
    emit("finish", "partial" if partial else "answered")
    usage = dict(kind="calculation", outcome="partial" if partial else "answered", events=events, timeline=timeline,
                 skills={"report_qa": "1.0.0"},
                 calls=[dict(stage=s, model="demo", status="ok", validation="passed", total_tokens=15) for s in calls])
    return public_row(dict(request_id=rid, created_at=AT, elapsed_ms=timeline[-1]["ms"], usage=usage,
                           question=question, answer="隔离演示", quote="", detail="", status="answered"))


def prepare():
    routes, _ = fixtures()
    checks = [
        dict(id="impact", title="异常关联与全仓", status="model", reason="引用与持仓证据一致",
             evidence=["关联持仓净 Gamma 为负，全仓净 Gamma 为负。", "合约仅与预警区域重合。"]),
        dict(id="term", title="跨期敞口", status="local", reason="净敏感度方向不符",
             evidence=["40 天持仓净 Vega 为负，96 天持仓净 Vega 为正。"], draft="DO_NOT_SHOW"),
    ]
    task = "/api/tasks/" + CURRENT
    routes[task]["result"]["risk"]["workbench"]["portfolio"] = "P05"
    routes[task]["result"]["risk"]["alert_level"] = 2
    routes[task]["result"]["skills"] = ["portfolio", "report"]
    routes[task]["result"]["report"]["reading"] = dict(version="reading-v2", generation="mixed",
                                                       portfolio_checks=checks)
    for rid in (CURRENT, OTHER):
        routes["/api/tasks/" + rid + "/timeline"].append(
            dict(event_type="narrative", status="fallback", summary="已核验持仓解读。", event_id=2, created_at=AT))
        routes["/api/report-qa/" + rid] = dict(rows=[], active=False, busy=False, notice="", unsaved=False)
    ranked, replanned = ["plan", "explain"], ["plan", "replan", "explain"]
    rows = [
        example("history", "关联更明显的是哪项预警？此前 20 个交易日它预警几天？", ["read"], replanned, adjust=True),
        example("rank", "先将全仓绝对 Gamma 贡献最大的两笔减半，再试算净 Gamma。", ["rank", "scenario"], ranked),
        example("empty", "预警区域内前两笔减半。", ["rank", "scenario"], ranked, empty=True),
        example("partial", "关联预警及历史统计", ["read"], replanned, adjust=True, partial=True),
    ]
    routes["/api/report-qa/" + CURRENT]["rows"] = rows
    return routes, rows


def verify_round(page, row, saved, key, pictures, width):
    loc = page.locator
    calls, events = row["execution"]["calls"], row["execution"]["events"]
    count = sum(e["operation"] != "local" for e in events)
    assert saved["概览"][:2] == [f"{len(calls)} 次", f"{count} 次"]
    assert row["question"] == loc("#record-summary h3").text_content()
    entries = loc("#record-qa .events > li")
    heads = entries.evaluate_all("""items => items.map(item => ({
        title:item.querySelector('.evt-name').textContent,
        status:item.querySelector('.evt-head > span:last-child').textContent,
        summary:item.querySelector('.evt-detail')?.textContent
    }))""")
    saved["节点与状态"] = heads
    saved["档案状态"] = loc("#record-summary .tag").inner_text()
    answer = loc("#record-qa .record-answer")
    answer.evaluate("e=>e.open=true")
    shown = answer.locator(":scope > p").first.text_content()
    assert shown and shown == row["answer"]
    saved["回读答复"] = shown
    saved["原答复一致"] = True
    saved["模型阶段"] = [c["stage"] for c in calls]
    saved["操作回执"] = events
    redacted(loc("#records").text_content())
    stops = [e for e in row["timeline"] if e["kind"] == "stop"]
    assert len(stops) == 1 and stops[0]["summary"] in saved["计划"]
    saved["停止说明"] = stops[0]["summary"]
    if key == "partial":
        assert saved["档案状态"] == "部分完成"
        assert "重合 4 笔" in shown and "7 天" not in shown
        assert any(e["operation"] == "case__history_stats" and e["status"] == "denied" for e in events)
        assert any(h["title"] == "网关返回" and h["status"] == "未授权" for h in heads)
        assert any(h["title"].startswith("第 ") and h["status"] == "失败" for h in heads)
        # 审查者可独立对照失败回执和已保留的结果，截图不附模型原始草稿或请求。
        failed = next(i for i, h in enumerate(heads) if h["title"].startswith("第 ") and h["status"] == "失败")
        entries.nth(failed).evaluate("""e=>{
          const fold=e.querySelector('details'); if(fold) fold.open=true;
          e.scrollIntoView({block:'center'});
        }""")
        pictures[f"工具失败_{width}.png"] = loc("#records").screenshot()
        answer.evaluate("e=>e.scrollIntoView({block:'start'})")
        pictures[f"保留答复_{width}.png"] = loc("#records").screenshot()


def verify(args):
    from playwright.sync_api import sync_playwright
    proof = {"范围": "合成事件经公开投影后在隔离 Edge 渲染，无键鼠操作，未调用真实模型、MCP 或正式工作台。"}
    if args.captured:
        routes, formal, rows = captured(args, proof)
    else:
        routes, sample_rows = prepare()
        formal = CURRENT
        rows = {row["request_id"]: (CURRENT, row) for row in sample_rows}
    task = routes["/api/tasks/" + formal]
    reading = task["result"]["report"]["reading"]
    errors, pictures = [], {}

    def intercept(route):
        path = urlsplit(route.request.url).path
        if route.request.method == "GET" and route.request.url.startswith(BASE + "/"):
            if path == "/":
                return route.fulfill(path=STATIC / "index.html")
            if path.startswith("/static/"):
                return route.fulfill(path=static_file(STATIC, path))
            if path in routes:
                return route.fulfill(json=routes[path])
        errors.append(path)
        route.abort()

    with sync_playwright() as engine:
        browser = engine.chromium.launch(channel="msedge", headless=True, args=["--disable-background-networking"])
        proof["Edge"] = browser.version
        for width in (1366, 390):
            page = browser.new_page(viewport={"width": width, "height": 900},
                                    service_workers="block", reduced_motion="reduce")
            page.set_default_timeout(4500)
            page.context.route("**/*", intercept)
            page.on("pageerror", lambda err: errors.append(str(err)))
            page.goto(BASE)
            page.wait_for_function("!$('start-task').disabled")
            ev, loc = page.evaluate, page.locator
            saved = proof[str(width)] = {}
            if args.captured:
                ev("task=>{renderResult(task); $('focus').open=true}", task)
                portfolio = next(s for s in reading["sections"] if s["id"] == "portfolio")
                paragraph = loc("#highlights article").filter(has_text=KEPT)
                assert paragraph.is_visible() and paragraph.locator("p").text_content() == portfolio["text"]
                redacted(loc("#report-block").text_content())
                saved["正文与归档逐字一致"] = True
                saved["保留的模型解读"] = KEPT
                pictures[f"持仓正文_{width}.png"] = paragraph.screenshot()
            ev("id=>taskRecords.inspect(id)", formal)
            detail = loc(".portfolio-checks")
            assert detail.is_visible(), errors
            assert detail.locator("dl").count() == 2 and not detail.locator("dl").first.is_visible()
            detail.evaluate("el=>el.open=true")
            saved["持仓核验"] = detail.inner_text()
            for i, block in enumerate(reading["portfolio_checks"]):
                facts = detail.locator("dl").nth(i)
                expected = "采用模型解读" if block["status"] == "model" else "采用本地解读"
                assert facts.locator("dt").all_text_contents() == [block["title"], "核验说明", "核对依据"]
                assert facts.locator("dd").all_text_contents() == [expected, block["reason"], "\n".join(block["evidence"])]
            redacted(loc("#records").text_content())
            saved["校验字段与归档逐项一致"] = True
            detail.evaluate("el=>el.scrollIntoView({block:'center'})")
            pictures[f"持仓核验_{width}.png"] = loc("#records").screenshot()
            ev("id=>taskRecords.inspect(id)", OTHER)
            assert not detail.count()

            def show(key):
                trace, row = rows[key]
                ev("([id,k])=>taskRecords.locate(id,k)", [trace, row["request_id"]])
                assert loc("#record-qa").is_visible(), (key, errors, loc("#history-error").text_content())
                item = loc(".evidence-plan").inner_text()
                dims = loc("#record-scroll").evaluate("el=>[el.clientWidth,el.scrollWidth]")
                assert 0 < dims[0] and dims[0] + 1 >= dims[1], dims
                saved[key] = dict(计划=item, 宽度=dims, 概览=loc("#record-summary .record-metrics strong").all_inner_texts())
                labels = loc("#record-qa .events .evt-name").all_inner_texts()
                saved[key]["时间线"] = labels
                assert len([s for s in labels if s.startswith("第 ")]) == (1 if key == "empty" else 2), labels
                assert loc("#record-qa .plan li").count() == 2
                loc(".evidence-plan").evaluate("el=>el.scrollIntoView({block:'center'})")
                pictures[f"{key}_{width}.png"] = loc("#records").screenshot()
                if args.captured:
                    verify_round(page, row, saved[key], key, pictures, width)
                return item

            text = show("history")
            assert all(k in text for k in ["调整取证计划", "截面集中度", "第 1 步", "20 个交易日", "3 / 3"])
            assert saved["history"]["概览"][:2] == ["3 次", "1 次"]
            update = "([id,row])=>taskRecords.update(id,[row])"
            trace, original = rows["history"]
            live = original["timeline"]
            split = next(i + 1 for i, e in enumerate(live) if e.get("number") == 1 and e["status"] == "进行中")
            ev(update, [trace, dict(request_id=original["request_id"], status="pending", timeline=live[:split])])
            assert "进行中" in loc("#record-qa .events").inner_text()
            assert "停止原因" not in loc("#record-qa").inner_text()
            ev(update, [trace, original])
            assert loc(".evidence-plan").inner_text() == text
            saved["实时回放一致"] = True
            assert "沿用排序选出的持仓" in show("rank")
            assert saved["rank"]["概览"][:2] == ["2 次", "1 次"]
            assert "未执行" in show("empty") and saved["empty"]["概览"][1] == "0 次"
            assert "保留已核实" in show("partial")
            page.close()
        browser.close()
    assert not errors, errors
    proof["浏览器异常"] = errors
    proof["摘要"] = {s: hashlib.sha256((STATIC / s).read_bytes()).hexdigest()
                   for s in ("core/app.js", "records/records.js", "records/records.css", "qa/report_qa.js", "qa/display.js", "index.html")}
    proof["截图摘要"] = {name: hashlib.sha256(data).hexdigest() for name, data in pictures.items()}
    proof["脱敏检查"] = "档案展示与公开回读均未出现受控错误草稿、原始请求字段或凭据标识"
    redacted(json.dumps(proof, ensure_ascii=False))
    folder = next(p for i in range(1, 1000) if not (p := ROOT / f"var/checks/M42_M43_展示_v{i}").exists())
    folder.mkdir()
    for name, data in pictures.items():
        (folder / name).write_bytes(data)
    (folder / "结果.json").write_text(json.dumps(proof, ensure_ascii=False, indent=2), encoding="utf-8")
    print(folder.name)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--captured", action="store_true", help="使用同一版受控样例的真实归档与公开问答")
    parser.add_argument("--mixed", type=Path, help="M42 受控混合归档回执路径")
    parser.add_argument("--partial", type=Path, help="M43 受控工具失败回执路径")
    parser.add_argument("--snapshot", help="统一源码快照摘要")
    args = parser.parse_args()
    inputs = (args.mixed, args.partial, args.snapshot)
    if (args.captured and not all(inputs)) or (not args.captured and any(inputs)):
        parser.error("受控复演须同时指定 --captured --mixed --partial --snapshot")
    verify(args)
