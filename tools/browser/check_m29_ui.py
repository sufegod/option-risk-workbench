"""M29 独立网页回归。Edge 加载项目静态文件，所有接口均拦截并用测试数据应答。"""

if not __package__:
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from tools.support.assets import static_file
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from tempfile import gettempdir
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[2]
STATIC = ROOT / "riskapp/static"
BASE = "http://127.0.0.1:19999"
OLD, NEW = "2026-11-30", "2026-12-01"
ORIGINAL = [OLD, "2025-11-28", "2025-08-06", "2024-08-06"]
ADDED = ["2027-01-04", NEW, *ORIGINAL]


def save(path, obj):
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf8")


def browser(out):
    from playwright.sync_api import expect, sync_playwright

    errors, requests, held = [], [], []
    facts = {"说明": "静态前端实测，接口与样本均为隔离夹具，不连接正式服务。", "错误": errors}
    snapshot = {"source": "real", "as_of": OLD, "data_id": OLD, "rows": []}
    risk = {"alert_level": 0, "features": {}, "workbench": {"base_data_id": OLD, "portfolio": None}}
    task = {"trace_id": "ui-m29", "inputs": snapshot, "result": {"risk": risk}, "status": "completed"}
    endpoints = {
        "/api/desk/catalog": {
            "portfolios": [{"id": "P02", "name": "虚值认沽空头集中", "quantities": [-600],
                            "legs": [{"days": 60, "side": "P", "ratio": 0.92}]}],
            "scenarios": [{"id": "S01", "name": "常态"}, {"id": "S02", "name": "左翼异常抬升", "strengths": ["medium", "strong"]}],
        },
        "/api/desk/cases": {"items": [], "total": 0, "directions": [], "direction_names": {}},
        "/api/models": [],
        "/api/model-admin/overview": {"managed": False, "accounts": []},
        "/api/tasks": [task],
        "/api/tasks/ui-m29": task,
        "/api/tasks/ui-m29/timeline": [],
        "/api/snapshots/" + OLD: snapshot,
        "/api/skills": [],
        "/api/gateway/tools": [],
    }
    days, enabled, state, delay = ORIGINAL, True, "checking", 0
    reject_catalog = False
    manual_preview = False

    def respond(route):
        if state == "hold":
            held.append(route)
            return
        route.fulfill(json={
            "state": state, "latest": days[0], "completed": 1, "total": 2,
            "added": len(days) - len(ORIGINAL), "retry_after": delay,
            "message": "行情尚未发布完整，稍后可重试。" if state == "pending" else "",
        })

    def route_request(route):
        r = route.request
        if not r.url.startswith(BASE + "/"):
            errors.append("阻止非本轮工作台请求")
            return route.abort()
        path = urlsplit(r.url).path
        if path == "/":
            return route.fulfill(path=STATIC / "index.html")
        if path.startswith("/static/"):
            return route.fulfill(path=static_file(STATIC, path))
        requests.append(r.method + " " + path)
        if path == "/api/market-sync":
            if r.method == "POST":
                assert r.headers.get("x-workbench-action") == "sync" and r.post_data == "{}"
            else:
                assert r.method == "GET"
            return respond(route)
        if path == "/api/samples" and r.method == "GET":
            if reject_catalog:
                return route.fulfill(status=503, json={"detail": "测试交易日目录暂不可用"})
            rows = [{"as_of": day, "data_id": day, "source": "real"} for day in days]
            return route.fulfill(json=rows, headers={"X-Market-Sync": "1"} if enabled else {})
        if r.method == "GET" and path in endpoints:
            return route.fulfill(json=endpoints[path])
        if manual_preview and path == "/api/desk/preview" and r.method == "POST":
            assert r.post_data_json["data_id"] == OLD
            return route.fulfill(json={"snapshot": snapshot, "risk": risk})
        errors.append("阻止意外请求 " + r.method + " " + path)
        return route.abort()

    with sync_playwright() as pw:
        edge = pw.chromium.launch(channel="msedge", headless=True)
        facts["Edge"] = edge.version
        page = edge.new_page(viewport={"width": 1366, "height": 820}, service_workers="block", reduced_motion="reduce")
        page.set_default_timeout(6000)
        page.route("**/*", route_request)
        page.on("pageerror", lambda e: errors.append(str(e)))
        loc = page.locator

        def status(expected):
            expect(loc("#market-sync")).to_have_attribute("data-state", expected)

        def open_page(first=False):
            requests.clear()
            if first:
                page.goto(BASE)
            else:
                page.reload()
            expect(loc("#start-task")).to_be_enabled()
            if enabled:
                status("checking" if state == "hold" else state)
            assert requests.count("POST /api/market-sync") == int(enabled)
            assert not errors, errors

        def record(name, expected_date, posts=1, previews=0):
            selected = "-".join(loc("#trade-" + key).input_value() for key in ("year", "month", "day"))
            assert selected == expected_date, (name, selected, expected_date)
            assert requests.count("POST /api/market-sync") == posts
            assert requests.count("POST /api/desk/preview") == previews
            assert "POST /api/tasks" not in requests
            assert not errors, errors
            if loc("#market-sync").get_attribute("data-state") not in {"pending", "failed"}:
                expect(loc("#sync-retry")).to_be_hidden()
            facts[name] = {
                "选中日期": selected,
                "状态": loc("#sync-status").inner_text() if loc("#market-sync").is_visible() else "隐藏",
                "重试": loc("#sync-retry").inner_text() if loc("#sync-retry").is_visible() else "隐藏",
                "结果": loc("#desk-state").text_content(), "模拟市场": loc("#source-simulated").is_checked(),
                "持仓": loc("#sim-portfolio").input_value(),
                "案例截至日": loc("#case-end").input_value(), "案例上限": loc("#case-end").get_attribute("max"),
                "请求": requests.copy(),
            }

        def update():
            nonlocal days, state
            days, state = ADDED, "updated"
            status(state)
            expect(loc("#case-end")).to_have_attribute("max", days[0])
            expect(loc("#trade-year option[value='2027']")).to_have_count(1)

        def reset():
            nonlocal days, state
            days, state = ORIGINAL, "checking"
            open_page()

        def capture(name):
            widths = {}
            for width in (1366, 768, 420, 390, 320):
                page.set_viewport_size({"width": width, "height": 820})
                overflow = page.evaluate("""() => Math.max(
                    document.documentElement.scrollWidth - innerWidth,
                    ...['market-controls','task-form'].map(id => {
                        const el = document.getElementById(id);
                        return el.scrollWidth - el.clientWidth;
                    }))""")
                assert overflow <= 1, (width, overflow)
                widths[width] = overflow
                if width in (1366, 390, 320):
                    page.screenshot(path=out / f"{name}_{width}.png")
            facts[name + "横向溢出像素"] = widths
            page.set_viewport_size({"width": 1366, "height": 820})

        # 故意悬置首次同步请求，确认本地数据和运行入口可先使用。
        state = "hold"
        open_page(first=True)
        assert len(held) == 1
        record("未收到同步应答", OLD)
        state = "syncing"
        respond(held.pop())
        status(state)
        expect(loc("#sync-status")).to_contain_text("1/2")
        record("正在同步", OLD)
        state = "publishing"
        status(state)
        record("正在发布", OLD)
        update()
        record("未操作时选择最新", ADDED[0])
        expect(loc("#case-end")).to_have_value(ADDED[0])
        assert requests.count("GET /api/samples") == 2
        capture("同步完成")
        state = "current"
        open_page()
        page.wait_for_timeout(1700)
        assert "GET /api/market-sync" not in requests and requests.count("GET /api/samples") == 1
        record("刷新且已最新", ADDED[0])

        reset()
        loc("#trade-year").select_option("2024")
        update()
        record("仅选择年份", "2024--")
        expect(loc("#start-task")).to_be_disabled()
        reset()
        loc("#trade-year").select_option("2025")
        update()
        record("待选有效交易日", "2025-11-")
        expect(loc("#start-task")).to_be_disabled()
        loc("#trade-day").select_option("28")
        expect(loc("#start-task")).to_be_enabled()
        days, state = [NEW, *ORIGINAL], "checking"
        open_page()
        loc("#trade-day").focus()
        days, state = ["2026-12-02", *days], "current"
        status(state)
        expect(loc("#trade-day option[value='02']")).to_have_count(1)
        expect(loc("#trade-day")).to_be_focused()
        record("聚焦日期时仅补入同月新增日", NEW)

        reset()
        reject_catalog = True
        days, state = [NEW, *ORIGINAL], "updated"
        status("failed")
        expect(loc("#start-task")).to_be_enabled()
        record("目录重读失败仍可用原交易日", OLD)
        reject_catalog = False
        loc("#sync-retry").click()
        status("updated")
        record("目录恢复后更新", NEW, posts=2)

        reset()
        loc("#sim-portfolio").select_option("P02")
        loc("#sim-edit").click()
        loc("#draft-legs input").fill("-101")
        update()
        expect(loc("#draft-editor")).to_be_visible()
        expect(loc("#draft-legs input")).to_have_value("-101")
        expect(loc("#sim-portfolio")).to_have_value("P02")
        expect(loc("#trade-month option[value='12']")).to_have_count(1)
        record("编辑持仓", OLD)
        reset()
        loc("#market-source label").last.click()
        loc("#sim-scenario").select_option("S02")
        loc("#sim-strength").select_option("medium")
        update()
        expect(loc("#market-sync")).to_be_hidden()
        expect(loc("#sim-scenario")).to_have_value("S02")
        expect(loc("#sim-strength")).to_have_value("medium")
        record("模拟市场不受影响", OLD)

        reset()
        loc("#tab-cases").click()
        loc("#case-end").fill("2025-11-28")
        loc("#case-level").select_option("2")
        update()
        expect(loc("#case-level")).to_have_value("2")
        expect(loc("#case-end")).to_have_value("2025-11-28")
        assert requests.count("GET /api/desk/cases") == 1
        record("原筛选与检索结果保留", OLD)
        loc("#case-search button[type=reset]").click()
        expect(loc("#case-end")).to_have_value(ADDED[0])
        record("筛选重置采用新范围", OLD)

        reset()
        manual_preview = True
        loc("#start-task").click()
        expect(loc("#desk-state")).to_contain_text("本地试算")
        manual_preview = False
        loc("#trade-year").select_option("2024")
        update()
        expect(loc("#desk-state")).to_contain_text(OLD)
        expect(loc("#draft-message")).to_contain_text("保留上次结果")
        record("手动试算后保留结果", "2024--", previews=1)

        reset()
        loc("nav a[href='#archive']").click()
        loc("#history button").first.click()
        expect(loc("#desk-state")).to_contain_text("历史回放")
        update()
        expect(loc("#desk-state")).to_contain_text(OLD)
        expect(loc("#replay")).to_be_visible()
        record("历史任务回放", OLD)

        days, state, delay = ORIGINAL, "failed", 2
        open_page()
        expect(loc("#sync-retry")).to_be_disabled()
        record("失败冷却", OLD)
        capture("同步失败")
        expect(loc("#sync-retry")).to_be_enabled()
        days, state, delay = [NEW, *ORIGINAL], "pending", 0
        loc("#sync-retry").click()
        status(state)
        record("部分发布后等待后续数据", NEW, posts=2)
        state, days = "updated", ADDED
        loc("#sync-retry").click()
        status(state)
        record("重试成功", ADDED[0], posts=3)
        state = "disabled"
        open_page()
        expect(loc("#market-sync")).to_be_hidden()
        record("后端关闭同步", ADDED[0])
        enabled = False
        open_page()
        expect(loc("#market-sync")).to_be_hidden()
        record("离线目录无同步请求", ADDED[0], posts=0)
        edge.close()
    save(out / "界面.json", facts)
    print("M29 网页隔离验证通过", out)


if __name__ == "__main__":
    if sys.argv[1:2] == ["--browser"]:
        browser(Path(sys.argv[2]))
    else:
        qa = os.environ.get("QA_PYTHON") or Path(gettempdir()) / "option-risk-qa/Scripts/python.exe"
        out = next(p for i in range(1, 1000) if not (p := ROOT / f"var/checks/m29-ui-v{i}").exists())
        out.mkdir(parents=True)
        print(out, flush=True)
        save(out / "版本.json", {
            f.relative_to(ROOT).as_posix(): hashlib.sha256(f.read_bytes()).hexdigest()
            for f in [Path(__file__).resolve(), *STATIC.rglob("*.*")] if f.is_file()
        })
        subprocess.run([str(qa), "-B", "-X", "utf8", str(Path(__file__).resolve()), "--browser", str(out)], check=True)
