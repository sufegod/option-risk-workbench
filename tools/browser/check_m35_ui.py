"""M34、M35 首屏及开页同步回归。仅使用合成接口、真实静态文件和页面函数。"""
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

ROOT = Path(__file__).resolve().parents[2]
BASE = "http://127.0.0.1:19995"
SYNC, SAMPLES = "/api/market-sync", "/api/samples"
OLD, GAP, NEW = "2026-12-17", "2026-12-18", "2026-12-21"
BEFORE = [OLD, "2026-12-16"]
AFTER = [NEW, GAP, *BEFORE]


def samples(days):
    return [{"as_of": d, "data_id": d, "source": "real"} for d in days]


def run():
    if importlib.util.find_spec("playwright") is None:
        sys.path.append(str(Path(gettempdir()) / "option-risk-qa/Lib/site-packages"))
    from playwright.sync_api import expect, sync_playwright

    from tools.browser import check_m33_ui as fixture

    routes, _ = fixture.fixtures()
    routes["/api/desk/catalog"]["scenarios"].append({"id": "S02", "name": "异常"})
    errors = []
    facts = {
        "说明": "Edge 载入项目静态文件，拦截全部请求。接口、时钟和故障为合成数据，未连接正式服务。"
                "直接调用页面函数、设置 DOM 属性，无模拟键鼠。非行情写请求一律报错。",
        "文件": {f.relative_to(ROOT).as_posix(): hashlib.sha256(f.read_bytes()).hexdigest()
                 for f in (Path(__file__).resolve(), Path(fixture.__file__).resolve(), *fixture.STATIC.rglob("*.*"))
                 if f.is_file()},
        "错误": errors,
    }

    def intercept(route):
        req = route.request
        if not req.url.startswith(BASE + "/"):
            errors.append("拦截非测试地址")
            return route.abort()
        path = urlsplit(req.url).path
        if path == SYNC:
            calls.append(req.method)
            if req.method == "GET":
                if mode == "目录先失败" and len(calls) == 1:
                    held["查询"] = route
                    return
                if mode == "同步查询断线" and len(calls) == 1:
                    return route.abort("connectionfailed")
                if mode == "重新加载目录" and len(calls) == 1:
                    return route.fulfill(status=503, json={"detail": "暂不可用"})
                return route.fulfill(json=status)
            trigger = req.headers.get("x-sync-trigger")
            result["触发来源"].append(trigger)
            if (req.method != "POST" or req.headers.get("x-workbench-action") != "sync"
                    or req.post_data != "{}" or req.url != BASE + SYNC
                    or trigger not in ("open", "recover", "visible", "retry")):
                errors.append("行情请求不符合接口约定")
                return route.abort()
            status.update(state="checking", needs_check=False, target=None)
            held["同步"] = route
            return
        if req.method != "GET":
            errors.append("意外写入 " + path)
            return route.abort()
        if path == "/":
            return route.fulfill(path=fixture.STATIC / "index.html")
        if path.startswith("/static/"):
            return route.fulfill(path=static_file(fixture.STATIC, path))
        if path == SAMPLES:
            reads.append(status["latest"])
            if len(reads) == 1:
                if mode == "首屏慢目录":
                    held["目录"] = route
                    return
                if mode == "日期目录断线":
                    return route.abort("connectionfailed")
                if mode in ("重新加载目录", "目录先失败"):
                    return route.fulfill(status=503, json={"detail": "交易日目录暂不可用"})
            # 不给日期目录加启用标记，确保同步仅依赖自己的状态接口。
            return route.fulfill(json=samples(AFTER if status["latest"] == NEW else BEFORE))
        if path in routes:
            return route.fulfill(json=routes[path])
        errors.append("未预期的请求 " + path)
        return route.abort()

    def cards():
        data = page.locator("#business-tabs button").evaluate_all("""buttons => buttons.map(b => ({
          label:b.querySelector('strong').textContent, hint:b.querySelector('.tab-sub').textContent,
          height:b.offsetHeight
        }))""")
        assert [i["label"] for i in data] == ["待分析", "未导入持仓", "可浏览"], data
        assert all(i["hint"] and i["height"] > 0 for i in data)
        return data

    def snapshot():
        return page.evaluate("""() => ({
          selected:$('trade-day').value, options:[...$('trade-day').options].map(o=>o.value),
          status:$('sync-status').textContent, desk:$('desk-state').textContent, market:desk.draft().request,
          caseEnd:$('case-end').max, report:$('narrative').textContent
        })""")

    def await_post():
        for _ in range(160):
            if "同步" in held and reads:
                return
            page.wait_for_timeout(50)
        raise AssertionError((mode, result, errors))

    with sync_playwright() as engine:
        edge = engine.chromium.launch(channel="msedge", headless=True, args=["--disable-background-networking"])
        facts["Edge"] = edge.version
        for mode in ("首屏慢目录", "正常轮询", "日期目录断线", "同步查询断线", "回执丢失", "手选日期", "模拟市场",
                     "历史回放", "跨日返回", "服务重启", "上游缺日", "离线演示", "重新加载目录",
                     "目录就绪竞态", "目录先失败", "页面缓存恢复"):
            calls, reads, held = [], [], {}
            print("验证", mode, flush=True)
            result = facts[mode] = {"同步请求": calls, "目录读取": reads, "触发来源": []}
            status = {"state": "idle", "needs_check": True, "through": NEW, "checked_through": None,
                      "target": None, "reason": "", "latest": OLD, "completed": 0, "total": 0,
                      "added": 0, "retry_after": 0, "message": "", "blocked_day": None}
            if mode in ("跨日返回", "服务重启", "页面缓存恢复", "目录就绪竞态"):
                status.update(state="current", needs_check=False, through=OLD, checked_through=OLD, target=OLD)
            if mode == "离线演示":
                status.update(state="disabled", needs_check=False)
            routes["/api/health"]["instance_id"] = "first"
            page = edge.new_page(viewport={"width": 1366, "height": 820}, service_workers="block",
                                 timezone_id="Asia/Shanghai", reduced_motion="reduce")
            page.set_default_timeout(8000)
            page.context.route("**/*", intercept)
            page.on("pageerror", lambda error: errors.append(str(error)))
            loc, evaluate = page.locator, page.evaluate
            # 直接调用应用注册的回调，不发出鼠标或键盘事件。
            if mode in ("重新加载目录", "上游缺日"):
                page.add_init_script("""const register = EventTarget.prototype.addEventListener;
                  window.retryActions = {};
                  EventTarget.prototype.addEventListener = function(type, fn, ...args) {
                    if (type === 'click' && ['sync-retry','retry-snapshot'].includes(this.id))
                      retryActions[this.id] = fn;
                    return register.call(this, type, fn, ...args);
                  };""")
            if mode == "跨日返回":
                page.clock.set_fixed_time("2026-12-18T08:30:00+08:00")
            page.goto(BASE)
            if mode == "目录就绪竞态":
                expect(loc("#trade-day")).to_have_value("17")
                expect(loc("#market-sync")).to_have_attribute("data-state", "current")
                status.update(state="updated", latest=NEW, target=NEW, through=NEW, checked_through=NEW)
                # 控制一个已完成状态响应，让目录 ready 恰好在 await reconcile 和 finally 之间到达。
                evaluate("""async data => {
                    const realApi = api;
                    marketSync.directory("loading");
                    try {
                        api = () => Promise.resolve(data);
                        const job = marketSync.check("visible");
                        await Promise.resolve();
                        marketSync.directory("ready");
                        await job;
                    } finally { api = realApi; }
                }""", status)
                expect(loc("#trade-day")).to_have_value("21")
                result["收尾后"] = snapshot()
                assert calls == ["GET"] and reads == [OLD, NEW], result
                page.close()
                continue
            if mode == "目录先失败":
                expect(loc("#retry-snapshot")).to_be_visible()
                expect(loc("#market-sync")).to_have_attribute("data-state", "unavailable")
                held.pop("查询").fulfill(json=status)
                await_post()
                result["提交中"] = snapshot()
                with page.expect_request_finished(predicate=lambda req: req.method == "POST"):
                    held.pop("同步").fulfill(status=503, json={"detail": "同步服务失败"})
                evaluate("() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))")
                expect(loc("#market-sync")).to_have_attribute("data-state", "unavailable")
                expect(loc("#sync-retry")).to_be_hidden()
                expect(loc("#retry-snapshot")).to_be_enabled()
                result["双失败后"] = snapshot()
                assert result["双失败后"]["status"] == result["提交中"]["status"] == "交易日目录暂不可用"
                evaluate("""() => { $('source-simulated').checked=true;
                  $('source-simulated').dispatchEvent(new Event('change',{bubbles:true})); }""")
                expect(loc("#start-task")).to_be_enabled()
                result["独立模拟可用"] = snapshot()["market"]["market"] == "simulated"
                assert result["独立模拟可用"]
                page.close()
                continue
            if mode == "重新加载目录":
                expect(loc("#retry-snapshot")).to_be_visible()
                expect(loc("#start-task")).to_be_disabled()
                evaluate("() => { retryActions['retry-snapshot']({type:'retry'}) }")
            if mode in ("跨日返回", "服务重启", "离线演示", "页面缓存恢复"):
                expect(loc("#trade-day")).to_have_value("17")
                evaluate("linkState.check()")
                assert calls == ["GET"], calls
                if mode == "离线演示":
                    result["保留本地"] = snapshot()
                    page.close()
                    continue
                status.update(needs_check=True, through=NEW)
                if mode == "跨日返回":
                    page.clock.set_fixed_time("2026-12-22T08:30:00+08:00")
                    evaluate("document.dispatchEvent(new Event('visibilitychange'))")
                elif mode == "页面缓存恢复":
                    evaluate("window.dispatchEvent(new PageTransitionEvent('pageshow',{persisted:true}))")
                else:
                    routes["/api/health"]["instance_id"] = "second"
                    status.update(state="idle", checked_through=None, target=None)
                    evaluate("linkState.check()")

            # 首次日期响应未到时，检查请求也必须能独立发出。
            await_post()
            assert calls[0] == "GET", (mode, result, errors)
            if mode == "首屏慢目录":
                expect(loc("#start-task")).to_be_disabled()
                expect(loc("#tab-cases")).to_be_disabled()
                expect(loc("#trade-day")).to_be_disabled()
                expect(loc("#market-sync")).to_be_visible()
                result["首屏"] = cards()
                result["首次提示"] = snapshot()
            else:
                expect(loc("#start-task")).to_be_enabled()
                expect(loc("#trade-day")).to_have_value("17")
            if mode == "手选日期":
                evaluate("""() => { $('trade-day').value='16';
                  $('trade-day').dispatchEvent(new Event('change',{bubbles:true})); }""")
            elif mode == "模拟市场":
                evaluate("""() => { $('source-simulated').checked=true;
                  $('source-simulated').dispatchEvent(new Event('change',{bubbles:true}));
                  $('sim-scenario').value='S02';
                  $('sim-scenario').dispatchEvent(new Event('change',{bubbles:true})); }""")
            elif mode == "历史回放":
                evaluate("id => replayTask(id)", fixture.CURRENT)
                expect(loc("#narrative")).to_contain_text("当前报告原文")
            result["更新前"] = snapshot()
            if mode == "上游缺日":
                status.update(state="pending", target=NEW, blocked_day=GAP, needs_check=False, retry_after=1,
                              reason="期权行情未齐", message="行情尚未发布完整，稍后可重试。", total=2)
                held.pop("同步").fulfill(json=status)
                expect(loc("#sync-retry")).to_be_visible()
                expect(loc("#sync-retry")).to_be_disabled()
                expect(loc("#sync-retry")).to_be_enabled()
                expect(loc("#trade-day")).to_have_value("17")
                result["提示"] = snapshot()
                assert "12-18" in result["提示"]["status"] and OLD in result["提示"]["status"]
                result["溢出像素"] = {}
                for width in (1366, 768, 390, 320):
                    page.set_viewport_size({"width": width, "height": 820})
                    overflow = evaluate("""Math.max(document.documentElement.scrollWidth-innerWidth,
                        $('market-controls').scrollWidth-$('market-controls').clientWidth)""")
                    result["溢出像素"][width] = overflow
                    assert overflow <= 1, (width, overflow)
                status.update(needs_check=True, retry_after=0)
                evaluate("() => {retryActions['sync-retry']()}")
                await_post()
                status.update(state="updated", latest=NEW, target=NEW, checked_through=NEW, blocked_day=None,
                              needs_check=False, completed=2, added=2, message="", reason="")
                held.pop("同步").fulfill(json=status)
                expect(loc("#trade-day")).to_have_value("21")
                expect(loc("#sync-retry")).to_be_hidden()
                result["重试后"] = snapshot()
            else:
                if mode == "正常轮询":
                    held.pop("同步").fulfill(json=status)
                    status.update(state="syncing", target=NEW, total=2, completed=1)
                    expect(loc("#sync-status")).to_contain_text("1/2")
                    result["进度"] = snapshot()
                status.update(state="updated", latest=NEW, target=NEW, checked_through=NEW,
                              needs_check=False, completed=2, total=2, added=2)
                if mode == "回执丢失":
                    held.pop("同步").abort("connectionclosed")
                elif mode != "正常轮询":
                    held.pop("同步").fulfill(json=status)
                if mode == "首屏慢目录":
                    held.pop("目录").fulfill(json=samples(BEFORE))
                expect(loc("#case-end")).to_have_attribute("max", NEW)
                expect(loc("#start-task")).to_be_enabled(enabled=mode != "历史回放")
                if mode == "首屏慢目录":
                    expect(loc("#tab-cases")).to_be_enabled()
                    result["就绪后"] = cards()
                    assert result["首屏"] == cards()
                after = result["更新后"] = snapshot()
                assert after["options"] == ["16", "17", "18", "21"], after
                if mode in ("手选日期", "模拟市场", "历史回放"):
                    for key in ("market", "selected", "report"):
                        assert after[key] == result["更新前"][key], (mode, key, result)
                else:
                    assert after["selected"] == "21", (mode, result)
            posts = 2 if mode == "上游缺日" else 1
            assert calls.count("POST") == posts and not held and not errors, (mode, result, errors)
            page.close()
        edge.close()
    assert not errors, errors
    return facts


if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))
    evidence = run()
    target = next(p for i in range(1, 1000) if not (p := ROOT / f"var/checks/M34_M35_界面_v{i}.json").exists())
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("x", encoding="utf-8") as stream:
        json.dump(evidence, stream, ensure_ascii=False, indent=2)
    print("M34、M35 隔离界面回归通过", target)
