"""M01、M03、M05、M06 浏览器回归。使用真实前端、本地行情与目录，隔离所有网络及任务写入。

从项目根目录运行 .venv\\Scripts\\python.exe tools/browser/check_m_ui.py。
QA_PYTHON 可指向独立安装了 Playwright 的解释器。测试终端任务由浏览器拦截器提供，
不访问模型账号，不修改任务库。真实联网模型调用和网关端到端测试需另行验证。
"""
if not __package__:
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from datetime import date
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
STATIC = ROOT / "riskapp/static"
BASE = "http://127.0.0.1:9876"
sys.path.insert(0, str(ROOT))


def resources():
    from riskapp.agent.intent import highlights
    from riskapp.integrations.mcp.business_tools import history_for
    from riskapp.simulation.snapshot import SimulationInput, make_snapshot
    from riskapp.simulation.api import preview, simulation_catalog
    from riskapp.integrations.models.client import provider_catalog
    from riskapp.analysis.market_risk.assessment import assess
    from riskapp.integrations.mcp.plugins import BUSINESS_TOOLS
    from riskapp.agent.skill_loader import load_catalog, tool_directory
    from riskapp.runtime.workbench.tasks import samples

    with patch("riskapp.integrations.models.client._key", return_value="test"):
        providers = provider_catalog()
    skills = load_catalog()
    discover = [{"name": service + "__" + name, "description": item[0]}
                for service, tools in BUSINESS_TOOLS.items() for name, item in tools.items()]
    options = samples()
    body = SimulationInput(scenario="S02", strength="strong", portfolio="P02")
    doc = make_snapshot(body)
    selected = dict(source=doc["source"], as_of=doc["as_of"], simulation=doc["simulation"],
                    data_id="mock-simulation-S02-P02")
    doc["data_id"] = selected["data_id"]
    risk = assess(doc, history_for(doc))
    risk.pop("_history_events", None)
    assert risk["calibration"]["window"] == 500
    return dict(providers=providers, skills=[skill.public() for skill in skills.values()],
                tools=tool_directory(discover), risk=risk, samples=options, selected=selected,
                simulation=dict(catalog=simulation_catalog(), preview=preview(body), choice=body.model_dump()),
                highlights=highlights(skills, ["surface", "portfolio"], risk))


def run(out, data):
    from playwright.sync_api import sync_playwright

    slots = {s["data_id"]: s for s in data["samples"]}
    left = data["selected"]
    providers = data["providers"]
    # 覆盖有配置、有未配置项、全部未配置三个分支，不读本机密钥。
    providers[-1]["configured"] = False
    assert providers[-1]["provider"] == "gpt"
    state = {"models": providers, "tools": data["tools"], "skills": data["skills"], "404": False}
    records = []
    calls = []
    errors = []
    held = []
    assets = {"/": ("index.html", "text/html")}
    for file in STATIC.rglob("*"):
        if file.suffix in {".js", ".css"}:
            relative = file.relative_to(STATIC).as_posix()
            assets["/static/" + relative] = (relative, "text/javascript" if file.suffix == ".js" else "text/css")
    evidence = {"说明": "网页静态文件、行情列表、快照、Skill、模型清单、业务工具元数据、左翼抬升 v4 计算结果来自项目。"
                       "浏览器完全拦截网络，模型配置状态、任务历史、提交结果、故障和刷新变更均用受控响应。测试未调用模型或网关。",
                "SHA256": {name: hashlib.sha256((STATIC / name).read_bytes()).hexdigest()
                           for name, _ in assets.values()},
                "浏览器错误": errors, "受控提交": calls}

    def route_handler(route):
        req = route.request
        if not req.url.startswith(BASE + "/"):
            errors.append("外部 URL 已拦截")
            return route.abort()
        path = urlsplit(req.url).path
        if path in assets:
            name, mime = assets[path]
            return route.fulfill(body=(STATIC / name).read_bytes(), content_type=mime + "; charset=utf-8")
        if path == "/api/models":
            return route.fulfill(json=state["models"])
        if path == "/api/skills":
            if state["skills"] is None:
                return route.fulfill(status=503, json={"detail": "技能目录离线（受控）"})
            return route.fulfill(json=state["skills"])
        if path == "/api/gateway/refresh":
            assert req.method == "POST"
            return route.fulfill(json={})
        if path == "/api/gateway/tools":
            if state["tools"] is None:
                return route.fulfill(status=503, json={"detail": "网关离线（受控）"})
            return route.fulfill(json=state["tools"])
        if path == "/api/samples":
            return route.fulfill(json=state.get("samples", data["samples"]))
        if path == "/api/simulation/catalog":
            return route.fulfill(json=data["simulation"]["catalog"])
        if path in {"/api/simulation/preview", "/api/simulation/snapshot"}:
            assert req.post_data_json == data["simulation"]["choice"]
            if path.endswith("/preview"):
                return route.fulfill(json=data["simulation"]["preview"])
            return route.fulfill(json={"data_id": left["data_id"]})
        if path.startswith("/api/snapshots/"):
            key = path.split("/")[-1]
            if key == state.get("delay"):
                held.append(route)
                return
            if state["404"] or key not in slots:
                return route.fulfill(status=404, json={"detail": "找不到对应的数据快照"})
            source = ROOT / "var/market" / (key + ".json")
            return route.fulfill(json={"data_id": key, **json.loads(source.read_bytes())})
        if path == "/api/tasks" and req.method == "POST":
            body = req.post_data_json
            calls.append(body)
            key = "test-" + str(len(calls))
            assert body["data_id"] == left["data_id"]
            goals = {"comprehensive": "默认流程", "report": "生成报告", "surface": "预警触发"}
            if body["goal"]:
                goals["portfolio"] = "用户主动要求"
            highlights = [item for item in data["highlights"] if item["skill"] in goals]
            result = dict(intent="模拟持仓" if body["goal"] else "默认综合分析", skills=list(goals),
                          model_calls=[{"actual_model": None}],
                          highlights=highlights, skill_reasons=goals, risk=data["risk"],
                          report={"narrative": "页面回归测试的受控响应。"},
                          case={"status": "no_match", "reason": "本测试未查找真实案例。"})
            inputs = {**body, "mode": "comprehensive", **left}
            records.insert(0, dict(trace_id=key, model=body["provider"], inputs=inputs, status="completed",
                                  report_path="test", result=result, created_at="2026-12-14T00:00:00Z",
                                  plan=[{"tool": item["name"]} for item in data["tools"]]))
            return route.fulfill(status=202, json={"trace_id": key})
        if path == "/api/tasks":
            return route.fulfill(json=records)
        if path.endswith("/timeline"):
            return route.fulfill(json=[{"event_id": 1, "event_type": "skill", "status": "loaded",
                                        "summary": "comprehensive"}])
        if path.startswith("/api/tasks/"):
            return route.fulfill(json=next(t for t in records if t["trace_id"] == path.split("/")[-1]))
        if path != "/favicon.ico":
            errors.append("未声明请求 " + path)
        return route.abort()

    with sync_playwright() as api:
        browser = api.chromium.launch(channel="msedge", headless=True)
        evidence["Edge"] = browser.version
        page = browser.new_page(viewport={"width": 1366, "height": 768}, device_scale_factor=1,
                                reduced_motion="reduce", service_workers="block")
        page.set_default_timeout(9000)
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.route("**/*", route_handler)
        loc = page.locator

        def shot(name, selector=None):
            target = loc(selector) if selector else page
            target.screenshot(path=str(out / (name + ".png")), animations="disabled")

        def val(name):
            return loc("#" + name).input_value()

        def txt(name):
            return loc("#" + name).inner_text()

        def options(name):
            return loc(f"#{name} option").evaluate_all("items => items.map(e => e.value)")

        def go():
            page.goto(BASE, wait_until="load")
            loc("#snapshot-link").wait_for()
            loc("#skill-list details").first.wait_for()
            loc("#tools details").first.wait_for()

        def ready():
            loc("#start-task:enabled").wait_for()

        def capture_chart(expected, nearest=True):
            ready()
            doc = json.loads((ROOT / "var/market" / (val("sample") + ".json")).read_bytes())
            assert doc["as_of"] == expected and expected in txt("chart-caption")
            expires = sorted({row["expiry"] for row in doc["rows"]})
            assert options("expiry") == expires
            if nearest:
                distance = lambda exp: abs((date.fromisoformat(exp) - date.fromisoformat(expected)).days - 30)
                assert val("expiry") == min(expires, key=distance)
            aria = loc("#iv-chart").get_attribute("aria-label")
            assert expected in aria and val("expiry") in aria and "%" in aria
            assert loc("#chart-message").is_hidden() and loc("#chart-message").text_content() == ""
            pixels = loc("#iv-chart").evaluate("""canvas => {
              const px = canvas.getContext("2d").getImageData(0,0,canvas.width,canvas.height).data;
              let c=0,p=0;
              for(let i=0;i<px.length;i+=4) {
                if(px[i+3]!==255) continue;
                if(px[i]===168 && px[i+1]===231 && px[i+2]===192) c++;
                if(px[i]===242 && px[i+1]===191 && px[i+2]===108) p++;
              }
              return {C:c, P:p};
            }""")
            assert min(pixels.values()) > 0
            evidence.setdefault("曲线", []).append(dict(标题=txt("chart-caption"), 来源=txt("source-badge"),
                到期选项=expires, 到期选中=val("expiry"), 最近30天默认=nearest, aria=aria,
                消息=loc("#chart-message").text_content(), 已隐藏=True, 两色实心像素=pixels))

        def submit(goal):
            ready()
            page.fill("#goal", goal)
            n = len(calls) + 1
            page.click("#start-task")
            page.wait_for_function("id => document.querySelector('#trace-id').textContent===id && "
                                   "document.querySelector('#task-status').textContent==='已完成' && "
                                   "document.querySelector('#history').innerText.includes(id)", arg=f"test-{n}")
            assert calls[-1] == {"data_id": left["data_id"], "provider": val("provider"), "model": val("model"),
                                 "reasoning_effort": loc("#effort input:checked").input_value(), "goal": goal.strip()}
            assert loc("#features tr").count() == 5
            assert calls[-1]["model"] in txt("result-meta")
            row = loc("#history button", has_text=f"test-{n}").first.inner_text()
            assert val("model") in row and loc("#effort input:checked + span").inner_text() in row
            assert "接口返回模型" in txt("task-details") and "未提供" in txt("task-details")
            assert "综合预警" not in txt("result-meta")
            assert not loc("#snapshot-notice").is_visible()
            assert "500" in txt("calibration") and "250" in txt("calibration")

        def measure(width):
            page.set_viewport_size({"width": width, "height": 768 if width >= 650 else 844})
            page.evaluate("window.scrollTo(0,0)")
            layout = page.evaluate("""() => Object.fromEntries(['html','.setup','.chart-panel','#model',
                '#trade-year','#trade-month','#trade-day','#effort','#archive','#gateway','#skill-directory'].map(s => {
                  const e=document.querySelector(s), b=e.getBoundingClientRect();
                  return [s, [Math.round(b.width),Math.round(b.height),e.scrollWidth-e.clientWidth]]
                }))""")
            assert layout["html"][2] == 0 and layout[".setup"][2] == 0, layout
            if width > 650:
                assert layout[".setup"][1] == layout[".chart-panel"][1]
            return layout

        go()
        ready()
        assert not loc("#mode").count() and not val("goal") and loc("#goal").get_attribute("required") is None
        assert (val("trade-year"), val("trade-month"), val("trade-day")) == ("2026", "11", "30")
        assert options("provider") == ["deepseek", "kimi"]
        assert val("model") == "deepseek-flash" and loc("#effort input:checked").input_value() == "high"
        assert "GPT" not in txt("provider") and "未配置" not in txt("provider")
        assert loc("#effort label").all_text_contents() == ["Off", "Low", "High", "Max"]
        shot("01_默认首屏")
        capture_chart("2026-11-30")
        evidence["默认"] = [val("provider"), val("model"), txt("effort"), val("goal"), txt("chart-caption")]
        evidence["设置项"] = dict(控件=txt("task-form"), 厂商=options("provider"), 目标必填=loc("#goal").evaluate("n=>n.required"),
                                   默认档位=loc("#effort input:checked").input_value(), 模式选择数=loc("#mode").count())
        dates = sorted({item["as_of"] for item in slots.values()})
        assert len(dates) == 1188
        observed = []
        for year in options("trade-year"):
            page.select_option("#trade-year", year)
            for month in options("trade-month"):
                page.select_option("#trade-month", month)
                observed.extend(f"{year}-{month}-{d}" for d in options("trade-day"))
        assert sorted(observed) == dates
        page.select_option("#trade-year", "2022")
        page.select_option("#trade-month", "06")
        page.select_option("#trade-day", "06")
        ready()
        assert "2022-06-06" in txt("chart-caption") and "真实市场" in txt("source-badge")
        shot("02_真实交易日")
        capture_chart("2022-06-06")
        prev = val("sample")
        page.select_option("#expiry", next(e for e in options("expiry") if e != val("expiry")))
        capture_chart("2022-06-06", nearest=False)
        assert val("sample") == prev
        evidence["日期联动"] = dict(日期共=len(observed), 月份与日完整匹配=True, 首日=dates[0], 末日=dates[-1],
                                     选中=txt("chart-caption"))
        page.select_option("#trade-day", "13")
        page.select_option("#trade-month", "05")
        assert val("trade-day") == "13"
        page.select_option("#trade-day", "31")
        page.select_option("#trade-month", "06")
        assert val("trade-day") == "30" and "2022-06-30" in txt("date-message")
        evidence["日期联动"].update(有效保留="06-13 → 05-13", 就近匹配="05-31 → 06-30")
        ready()
        state["404"] = True
        page.select_option("#trade-day", "01")
        loc("#retry-snapshot").wait_for()
        assert loc("#start-task").is_disabled() and not loc("#snapshot-link").is_visible()
        state["404"] = False
        page.click("#retry-snapshot")
        ready()
        assert "2022-06-01" in txt("chart-caption")
        evidence["日期联动"]["快照404"] = "禁用运行，重试成功"
        state["delay"] = next(k for k, row in slots.items() if row["as_of"] == "2022-06-06")
        with page.expect_request(lambda req: req.url.endswith(state["delay"])):
            page.select_option("#trade-day", "06")
        assert loc("#start-task").is_disabled()
        page.select_option("#trade-day", "07")
        ready()
        assert len(held) == 1
        with page.expect_response(lambda resp: resp.url.endswith(state["delay"])):
            held[0].fulfill(status=404, json={"detail": "迟到的错误"})
        del state["delay"]
        page.wait_for_load_state("networkidle")
        assert loc("#start-task").is_enabled() and not loc("#retry-snapshot").is_visible()
        assert "2022-06-07" in txt("chart-caption") and "迟到" not in txt("chart-message")
        evidence["日期联动"]["过期请求"] = "切至 6/7 后 6/6 的迟到 404 没有污染当前快照"
        def switch_year(start, year, end):
            for part, value in zip(["year", "month", "day"], start.split("-")):
                page.select_option("#trade-" + part, value)
            ready()
            assert start in txt("chart-caption")
            page.select_option("#trade-year", year)
            ready()
            assert end in txt("chart-caption") and end in txt("date-message")
            assert "-".join(val("trade-" + k) for k in ("year", "month", "day")) == end
            return [start, year, txt("date-message")]

        evidence["日期联动"]["年末缺月"] = switch_year("2025-12-31", "2026", "2026-11-30")
        evidence["日期联动"]["闰日"] = switch_year("2024-02-29", "2025", "2025-02-28")
        state["samples"] = [s for s in data["samples"] if not s["as_of"].startswith("2025-02")]
        go()
        evidence["日期联动"]["模拟缺2月"] = switch_year("2024-02-29", "2025", "2025-03-03")
        del state["samples"]
        go()
        ready()
        assert options("sample") and all(slots[k]["source"] == "real" for k in options("sample"))
        assert txt("source-badge") == "真实市场"
        assert loc(".directory details").count() == 8 and not loc(".directory details[open]").count()
        evidence["双目录内容"] = [loc(selector).evaluate("item=>item.textContent") for selector in (
            "#skills-comprehensive", "#skills-surface", "#tools-risk__assess_market")]
        assert "正式等级大于 0" in evidence["双目录内容"][0]
        assert "500" in evidence["双目录内容"][2]
        page.click('a[href="#gateway"]')
        assert page.url.endswith("#gateway")
        page.wait_for_function("document.querySelector('#gateway').getBoundingClientRect().top < innerHeight")
        page.click('a[href="#skill-directory"]')
        page.click("#skills-comprehensive summary")
        page.click("#skills-surface summary")
        page.click('#skills-surface button[title="risk__assess_market"]')
        assert page.evaluate("document.activeElement.parentElement.id") == "tools-risk__assess_market"
        assert loc(".directory details[open]").count() == 3
        page.click('#tools-risk__assess_market button[title="portfolio"]')
        assert page.evaluate("document.activeElement.parentElement.id") == "skills-portfolio"
        assert loc(".directory details[open]").count() == 4
        page.click("#skills-comprehensive summary")
        page.click("#skills-portfolio summary")
        page.evaluate("document.querySelector('#gateway').scrollIntoView()")
        shot("03_双向跳转")
        old = state["skills"]
        state["skills"] = [dict(row, name="曲面技能（更新测试）") if row["id"] == "surface" else row for row in old]
        page.click("#refresh-skills")
        loc("#skills-surface summary", has_text="更新测试").wait_for()
        assert "更新测试" in txt("tools-risk__assess_market")
        state["skills"] = old
        state["tools"] = [row for row in data["tools"] if not row["name"].startswith("case__")]
        page.click("#refresh-tools")
        loc("#gateway-message", has_text="3 项").wait_for()
        assert loc('#skills-comprehensive button[title="case__search_cases"]').is_disabled()
        state["tools"] = None
        page.click("#refresh-tools")
        loc("#gateway-message", has_text="网关离线").wait_for()
        assert not loc("#tools details").count()
        assert not calls
        state["tools"] = data["tools"]
        go()
        ready()
        state["skills"] = None
        page.click("#refresh-skills")
        loc("#skill-message", has_text="技能目录离线").wait_for()
        assert not loc("#skill-list details").count()
        unavailable = loc("#tools .references button:disabled").count()
        assert unavailable > 0 and not loc("#tools .references button:enabled").count()
        evidence["目录失效"] = dict(顶部锚点="#gateway 可见", 提示=txt("skill-message"),
                                    剩余技能=0, 已禁用反向关联=unavailable, 分析提交=len(calls))
        state["skills"] = old
        page.click("#refresh-skills")
        loc("#skill-message", has_text="4 项").wait_for()
        assert loc("#tools .references button:enabled").count() == unavailable and not calls
        evidence["目录"] = [txt("skill-message"), txt("gateway-message"), "默认全部收起，4项同时展开，焦点双向到达",
                            "刷新后正反向名称同步。缺 Case 显示 3 项，离线时清空旧目录。全程无分析 POST。"]
        loc("#effort input:checked").press("ArrowLeft")
        assert loc("#effort input:checked").input_value() == "low"
        page.select_option("#model", "deepseek-v4-pro")
        assert loc("#effort input:checked").input_value() == "low"
        page.select_option("#provider", "kimi")
        assert val("model") == "kimi-k3.1-pro" and loc("#effort input:checked").input_value() == "max"
        assert loc("#effort label").all_text_contents() == ["Low", "High", "Max"]
        evidence["Kimi切换"] = [val("model"), txt("effort"), loc("#effort input:checked").input_value()]
        evidence["同厂商切换"] = "默认 High 键盘左移至 Low，切换至 V4 Pro 后仍为 Low"
        page.select_option("#model", "kimi-k3.1-pro-highspeed")
        evidence["布局"] = {w: measure(w) for w in [1366, 1280, 960, 768, 390, 320]}
        measure(390)
        shot("04_窄屏设置")
        measure(1366)
        market = val("sample")
        page.click("#sim-link")
        loc("#sim-preview .sim-status").wait_for()
        ready()
        assert txt("source-badge") == "模拟数据" and val("sim-scenario") == "S02"
        for provider in providers[:2]:
            page.select_option("#provider", provider["provider"])
            for model in provider["models"]:
                page.select_option("#model", model["id"])
                assert loc("#effort input").evaluate_all("r=>r.map(i=>i.value)") == model["efforts"]
                for effort in model["efforts"]:
                    page.locator(f'#effort input[value="{effort}"]').check()
                    submit("" if not calls else ("  \n  " if len(calls) == 1 else "请重点分析模拟持仓"))
                    if len(calls) <= 2:
                        assert "默认综合分析" in txt("task-details") and not calls[-1]["goal"]
        assert len(set((c["provider"], c["model"], c["reasoning_effort"]) for c in calls)) == 17
        assert len(calls) == 17 and "模拟持仓" in txt("highlights") and "用户主动要求" in txt("skills")
        assert "kimi-k3" in txt("history") and "预警触发" in txt("skills")
        shot("05_执行记录", "#execution")
        shot("06_风险评估", "#result")
        shot("07_历史任务", "#archive")
        evidence["结果布局"] = {w: measure(w) for w in [390, 320]}
        measure(390)
        shot("08_窄屏结果", "#result")
        measure(1366)
        n = len(calls)
        page.click("#refresh-skills")
        page.click("#refresh-tools")
        loc("#gateway-message", has_text="4 项").wait_for()
        assert n == len(calls) and val("goal") == "请重点分析模拟持仓"
        assert txt("trace-id") == "test-17" and "用户主动要求" in txt("skills")
        evidence["刷新保留"] = [txt("trace-id"), val("goal"), txt("risk-level"), txt("task-status"), len(calls)]
        evidence["详情"] = {key: txt(key) for key in ("task-details", "skills", "result-meta", "features",
                                                     "calibration", "highlights")}
        records.insert(0, dict(trace_id="test-legacy", model="deepseek", status="completed",
                               inputs=dict(as_of="2022-06-06", data_id="legacy", source="real", mode="surface"),
                               result_model="deepseek-flash", result={"model": "deepseek-flash"}))
        page.click("#refresh-history")
        legacy = loc("#history button", has_text="test-legacy")
        legacy.wait_for()
        assert "档位未记录" in legacy.inner_text() and "波动率曲面" in legacy.inner_text()
        legacy.click()
        loc("#snapshot-notice").wait_for()
        assert val("sample") == market and val("sim-scenario") == "S02" and "档位未记录" in txt("task-details")
        assert not loc("#report-json").is_visible() and not loc("#highlights").is_visible()
        evidence["旧版任务"] = txt("task-details")
        records.insert(0, dict(trace_id="test-v3", model="kimi", status="partial",
                               inputs=dict(as_of="2022-06-06", data_id="legacy", source="real", mode="comprehensive"),
                               result_model="kimi-k3.1-pro", result={"model": "kimi-k3.1-pro", "risk": {
                                   "rule_version": "50etf-daily-v3", "calibration": {"window": 20, "min_observations": 10},
                                   "quality_flags": ["missing_concentration"], "alert_level": None,
                                   "features": {"term_spread": {"value": .00031, "change": .00723,
                                                "level": 3, "ranking_basis": "change", "percentile": 1}}
                               }}))
        page.click("#refresh-history")
        loc("#history button", has_text="test-v3").click()
        loc("#quality").wait_for()
        assert "20 个交易日" in txt("calibration") and "500" not in txt("calibration")
        assert "0.723 个 IV 百分点" in txt("features") and "不可评估" in txt("risk-level")
        assert not loc("#features .triggered").count()
        evidence["旧版口径"] = [txt(key) for key in ("calibration", "quality", "risk-level", "triggers", "features")]
        state["models"] = []
        go()
        loc("#model-message").wait_for()
        assert loc("#start-task").is_disabled() and "尚未配置" in txt("model-message")
        evidence["无厂商"] = txt("model-message")
        providers[-1]["configured"] = True
        state["models"] = providers
        go()
        assert "gpt" in options("provider")
        page.select_option("#provider", "gpt")
        ready()
        assert val("model") == "gpt-4.1-mini" and loc("#effort input:checked").input_value() == "default"
        assert txt("effort") == "默认" and len(calls) == 17
        evidence["GPT已配置"] = [options("provider"), val("provider"), val("model"), txt("effort"), "可提交，未提交"]
        evidence["组合总数"] = len(calls)
        assert not errors, errors
        browser.close()
    (out / "浏览器回归.json").write_text(json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8")


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--browser":
        run(Path(sys.argv[2]), json.load(sys.stdin.buffer))
    else:
        qa = os.environ.get("QA_PYTHON") or Path(os.environ["TEMP"]) / "option-risk-qa/Scripts/python.exe"
        result_dir = next(path for v in range(1, 1000) if not (path := ROOT / f"var/checks/m-ui-v{v}").exists())
        payload = json.dumps(resources()).encode("utf-8")
        result_dir.mkdir(parents=True)
        print(result_dir, flush=True)
        subprocess.run([str(qa), str(Path(__file__).resolve()), "--browser", str(result_dir)],
                       input=payload, cwd=ROOT, check=True)
        print("通过 · 交易日联动、目录双向跳转、17 组模拟提交、目标留空、执行记录及新旧任务回放。")
