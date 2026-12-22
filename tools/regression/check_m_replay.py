"""在独立的六进程服务栈上回放两批历史任务。仅读取原库、使用副本，禁止任何任务提交。

在项目根目录执行 .venv\\Scripts\\python.exe tools/regression/check_m_replay.py [新版本任务库]
默认新版本库为 var/checks/m-web-v2/tasks.sqlite3。QA_PYTHON 可指定已装 Playwright 的 Python。
"""
from collections import Counter
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def verify(base, folder):
    from playwright.sync_api import sync_playwright

    errors = []
    requests = Counter()
    receipt = {"说明": "页面和响应来自实际独立的六进程服务栈，使用任务库副本，只有目录刷新使用 POST。"
                       "此次不发起任何分析任务或外部模型调用，不验证任何早期报告在新口径下能否复现等级。",
               "前端哈希": {}, "任务": [], "浏览器错误": errors, "历史转录": []}

    def intercept(route):
        req = route.request
        if req.url.startswith(base + "/"):
            path = req.url[len(base):]
            if req.method == "GET" or (req.method, path) == ("POST", "/api/gateway/refresh"):
                requests["GET" if req.method == "GET" else "POST /api/gateway/refresh"] += 1
                return route.continue_()
        errors.append("已拦截不受支持的浏览器请求")
        return route.abort()

    with sync_playwright() as api:
        browser = api.chromium.launch(channel="msedge", headless=True)
        page = browser.new_page(viewport={"width": 1366, "height": 768}, device_scale_factor=1,
                                reduced_motion="reduce", service_workers="block")
        page.set_default_timeout(18000)
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.route("**/*", intercept)
        loc = page.locator
        receipt["Edge"] = browser.version

        def get(path):
            assert path.startswith("/") and not path.startswith("//")
            r = page.request.get(base + path, max_redirects=0)
            assert r.status == 200, (path, r.status)
            requests["额外 GET 核对"] += 1
            return r

        def text(name):
            return loc("#" + name).inner_text()

        def shot(name, selector=None):
            target = loc(selector) if selector else page
            target.screenshot(path=str(folder / (name + ".png")), animations="disabled")

        def record_values(*names):
            return {name: text(name) for name in names}

        page.goto(base, wait_until="networkidle", timeout=45000)
        for path, name in [("/", "index.html"), ("/static/core/style.css", "core/style.css"), ("/static/core/app.js", "core/app.js"),
                           ("/static/analysis/simulation.js", "analysis/simulation.js")]:
            payload = get(path).body()
            assert payload == (ROOT / "riskapp/static" / name).read_bytes()
            receipt["前端哈希"][name] = sha256(payload).hexdigest()
        loc("#snapshot-link").wait_for()
        loc("#history button").first.wait_for()
        skills = get("/api/skills").json()
        tools = get("/api/gateway/tools").json()
        assert len(skills) == len(tools) == 4
        assert all("inspect_service" not in row["name"] for row in tools)
        for item in skills:
            assert loc("#skills-" + item["id"] + " summary strong").inner_text() == item["name"]
        for item in tools:
            assert loc("#tools-" + item["name"] + " summary strong").inner_text() == item["title"]
        assert loc(".directory details").count() == 8 and not loc(".directory details[open]").count()
        receipt["目录"] = {"Skill": [s["id"] for s in skills], "MCP": [t["name"] for t in tools],
                           "初始": record_values("skill-message", "gateway-message")}
        assert not loc("#mode").count() and loc("#goal").input_value() == ""
        receipt["首屏"] = {**record_values("provider", "effort", "chart-caption"),
                          "厂商选择": loc("#provider").input_value(), "模型": loc("#model").input_value(),
                          "选中档位": loc("#effort input:checked").input_value() if loc("#effort input:checked").count() else None}
        shot("01_首页")
        for name, path in [("refresh-skills", "/api/skills"), ("refresh-tools", "/api/gateway/refresh")]:
            with page.expect_response(base + path) as refreshed:
                page.click("#" + name)
            assert refreshed.value.status == 200
            loc("#" + name + ":enabled").wait_for()
        page.click("#skills-comprehensive summary")
        page.click('#skills-comprehensive button[title="surface"]')
        assert page.evaluate("document.activeElement.parentElement.id") == "skills-surface"
        page.click('#skills-surface button[title="risk__assess_market"]')
        assert page.evaluate("document.activeElement.parentElement.id") == "tools-risk__assess_market"
        page.click('#tools-risk__assess_market button[title="portfolio"]')
        assert page.evaluate("document.activeElement.parentElement.id") == "skills-portfolio"
        assert loc(".directory details[open]").count() == 4
        page.click("#skills-comprehensive summary")
        page.click("#skills-portfolio summary")
        page.evaluate("document.querySelector('#gateway').scrollIntoView()")
        receipt["目录"].update({"跳转": "综合→曲面→Risk→持仓，自动展开且焦点匹配，4 项可同时展开。",
                                "刷新后": record_values("skill-message", "gateway-message"),
                                "对应详情": record_values("skills-surface", "tools-risk__assess_market")})
        shot("02_双向目录")
        items = get("/api/tasks").json()
        assert len(items) == loc("#history button").count() > 0
        first_real = False
        initial = loc("#sample").input_value()
        seen = set()
        for index, item in enumerate(items):
            tid = item["trace_id"]
            title = loc("#history button", has_text=tid)
            title.click()
            page.wait_for_function("tid => document.querySelector('#trace-id').textContent === tid && "
                                   "document.querySelector('#report-json').getAttribute('href') === '/api/tasks/'+tid+'/report.json'"
                                   " && !document.querySelector('#archived').hidden", arg=tid)
            page.wait_for_load_state("networkidle")
            assert loc("#sample").input_value() == initial
            task = get("/api/tasks/" + tid).json()
            result, i = task["result"], task["inputs"]
            risk = result["risk"]
            assert item["inputs"] == i and item["result_model"] == result["model"]
            row = title.inner_text().replace(tid, tid[:12] + "…")
            details = text("task-details")
            timeline = get("/api/tasks/" + tid + "/timeline").json()
            rendered = loc("#events li").all_inner_texts()
            focus = []
            assert len(timeline) == len(rendered)
            for ev, li in zip(timeline, rendered):
                if ev["event_type"] == "focus":
                    assert "重点分析" in li and "focus" not in li and ev["summary"] in li
                    focus.append({"接口": [ev["event_type"], ev["status"], ev["summary"]], "网页": li})
            fields = {k: i[k] for k in ("as_of", "source", "provider", "model", "mode", "reasoning_effort") if k in i}
            transcript = {"GET /api/tasks": dict(trace_id=tid[:12] + "…", inputs=fields, model=item["model"],
                                                 result_model=item["result_model"], status=item["status"]),
                          "#history button": row,
                          "#task-details": details if i.get("reasoning_effort") else details.split("分析目标")[0].strip(),
                          "#calibration": text("calibration"), "#result-meta": text("result-meta")}
            receipt["历史转录"].append(transcript)
            assert loc("#features tr").count() == 5
            assert loc("#features tr.triggered").count() == len(risk["triggers"])
            assert text("risk-level") == ("不可评估" if risk["alert_level"] is None else f'{risk["alert_level"]} 级')
            assert text("trace-id") == tid and i["as_of"] in text("result-meta")
            assert result["model"] in title.inner_text() and result["model"] in text("result-meta")
            if i.get("reasoning_effort"):
                calls = result["model_calls"]
                actual = list(dict.fromkeys(c["actual_model"] for c in calls if c["actual_model"]))
                assert actual and "接口返回模型\n" + "、".join(actual) in details
                provider = {"kimi": "Kimi", "deepseek": "DeepSeek"}[i["provider"]]
                config = " · ".join([provider, i["model"], {"none": "Off"}.get(i["reasoning_effort"],
                                                                               i["reasoning_effort"].title())])
                assert config in row and "模型配置\n" + config in details and config in text("result-meta")
                assert "意图识别\n" + result["intent"] in details
                transcript["model_calls"] = [[c["stage"], c["model"], c["reasoning_effort"], c["actual_model"]]
                                              for c in calls]
                transcript["focus"] = focus
                transcript["事件数"] = len(rendered)
                assert all(reason in text("skills") for reason in result["skill_reasons"].values())
                assert loc("#skills span").count() == len(result["skills"]) == len(set(result["skills"]))
                assert loc("#highlights article").count() == len(result.get("highlights", []))
                for article, h in zip(loc("#highlights article").all(), result.get("highlights", [])):
                    assert h["title"] in details and article.locator("strong").text_content() == h["title"]
                    assert article.locator("p").text_content() == h["text"]
                assert all(n in text("calibration") for n in ("60", "40", "500", "250", "99%", "1%"))
                assert "20 个交易日" not in text("calibration")
                if i["source"] == "real" and any("用户分析目标、单项异常" in s for s in result["skill_reasons"].values()):
                    assert i["goal"] and i["goal"] in details and focus and "分析重点" in details
                    assert "put25" not in text("features") and "vega" not in text("features")
                    receipt["合并触发"] = {**transcript, "goal": i["goal"], "intent": result["intent"],
                        "skill_reasons": result["skill_reasons"], "triggers": risk["triggers"],
                        **record_values("skills", "events", "highlights", "features", "risk-level", "portfolio")}
            else:
                assert "档位未记录" in title.inner_text() and "档位未记录" in text("task-details")
                assert "20 个交易日" in text("calibration") and "500 个交易日" not in text("calibration")
            assert loc("#snapshot-notice").is_visible() == (initial != i["data_id"])
            assert loc("#result-snapshot").get_attribute("href") == "/api/snapshots/" + i["data_id"]
            snap = get(loc("#result-snapshot").get_attribute("href")).json()
            assert snap["data_id"] == i["data_id"] and snap["as_of"] == i["as_of"]
            downloaded = {}
            for key in ("json", "md"):
                link = loc("#report-" + key).get_attribute("href")
                assert link == "/api/tasks/" + tid + "/report." + key
                body = get(link).body()
                source = ROOT / "var" / Path(item["report_path"]).with_suffix("." + key)
                assert source.resolve().is_relative_to((ROOT / "var/reports").resolve())
                assert body == source.read_bytes()
                downloaded[key] = body
            report = json.loads(downloaded["json"])
            md = downloaded["md"].decode("utf-8").replace("\r\n", "\n")
            narrative = loc("#narrative").text_content()
            assert report["trace_id"] == tid and report["data_id"] == i["data_id"]
            assert report["narrative"] == result["report"]["narrative"] and report["narrative"] in md
            correction = narrative != report["narrative"]
            if correction:
                assert narrative.startswith("归档勘误") and not i.get("reasoning_effort")
                transcript["#narrative"] = narrative
                transcript["原文件SHA256"] = {k: sha256(v).hexdigest() for k,v in downloaded.items()}
            receipt["任务"].append(dict(编号=tid[:12], 日期=i["as_of"], 版本=risk["rule_version"],
                                          状态=text("task-status"), 等级=text("risk-level"), 来源=i["source"],
                                          案例=text("case-status"), 专项数=loc("#highlights article").count(),
                                          网页展示勘误=correction, 网页与原文一致=not correction,
                                          归档双格式逐字节一致=True, 快照一致=True, 实际分级行=len(risk["triggers"])))
            if i["source"] == "real" and not first_real and not correction:
                first_real = True
                shot("03_真实任务", "#execution")
                shot("04_真实结果", "#result")
                receipt["真实回放示例"] = {**record_values("skills", "result-meta", "calibration", "features",
                                                         "triggers", "case-status", "highlights", "narrative"),
                                           "双格式摘要": {k: sha256(v).hexdigest() for k,v in downloaded.items()}}
            if risk["alert_level"] is None and "missing" not in seen:
                shot("05_证据不足", "#result")
                seen.add("missing")
            if correction and "correction" not in seen:
                shot("06_勘误", "#result")
                seen.add("correction")
        assert first_real
        if folder.name == "新版":
            assert "合并触发" in receipt
        page.click("#refresh-history")
        page.wait_for_load_state("networkidle")
        assert [item["trace_id"] for item in items] == [item["trace_id"] for item in get("/api/tasks").json()]
        assert requests["POST /api/gateway/refresh"] == 1 and not errors
        receipt["请求"] = dict(requests)
        receipt["任务数"] = len(items)
        receipt["勘误数"] = sum(item["网页展示勘误"] for item in receipt["任务"])
        (folder / "实测.json").write_text(json.dumps(receipt, ensure_ascii=False, indent=2), encoding="utf-8")
        browser.close()


def run(new_db):
    import yaml
    from run_stack import LocalStack
    from tools.regression.check_t03 import free_ports

    qa = os.environ.get("QA_PYTHON") or Path(os.environ["TEMP"]) / "option-risk-qa/Scripts/python.exe"
    out = next(path for n in range(1, 1000) if not (path := ROOT / f"var/checks/m-ui-replay-v{n}").exists())
    out.mkdir(parents=True)
    print(out, flush=True)
    summary = {}
    for case, source in (("新版", new_db), ("历史", ROOT / "var/tasks.sqlite3")):
        with TemporaryDirectory() as tmp:
            folder = out / case
            folder.mkdir()
            db = Path(tmp) / "tasks.sqlite3"
            assert not Path(str(source) + "-wal").exists(), "原库有活动写入，请在原服务结束后运行"
            before = digest(source)
            shutil.copyfile(source, db)
            assert digest(db) == before
            ports = free_ports(6)
            assert not set(ports).intersection({8765, 8785})
            config = yaml.safe_load((ROOT / "config/gateway.yaml").read_text(encoding="utf-8"))
            for port, service in zip(ports, config["services"].values()):
                service["url"] = f"http://127.0.0.1:{port}/mcp"
            cfg = Path(tmp) / "gateway.yaml"
            cfg.write_text(yaml.safe_dump(config), encoding="utf-8")
            base = f"http://127.0.0.1:{ports[5]}"
            with (folder / "进程.log").open("w", encoding="utf-8") as log, LocalStack(
                    cfg, ports[4], ports[5], db_path=db, log=log) as stack:
                assert set(stack.children) == {"market", "risk", "case", "report", "gateway", "web"}
                subprocess.run([str(qa), str(Path(__file__).resolve()), "--browser", base, str(folder)],
                               check=True, cwd=ROOT)
                assert all(p.poll() is None for p in stack.children.values())
            assert before == digest(source)
            result = json.loads((folder / "实测.json").read_bytes())
            with sqlite3.connect(db) as copy:
                counts = {table: copy.execute("SELECT count(*) FROM " + table).fetchone()[0]
                          for table in ("tasks", "trace_events")}
            copy.close()
            summary[case] = dict(源库=source.relative_to(ROOT).as_posix(), 前后源库SHA256=before,
                                 服务=list(stack.children), 回放数=result["任务数"], 网页勘误数=result["勘误数"],
                                 任务提交数=0, 回放后副本行数=counts, 浏览器脚本错误=result["浏览器错误"])
            print(json.dumps(summary[case], ensure_ascii=False), flush=True)
            (out / "回放汇总.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--browser":
        verify(sys.argv[2], Path(sys.argv[3]))
    else:
        run((ROOT / (sys.argv[1] if len(sys.argv) > 1 else "var/checks/m-web-v2/tasks.sqlite3")).resolve())
