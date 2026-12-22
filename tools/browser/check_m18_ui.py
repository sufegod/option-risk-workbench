"""M18/M19/M21/M25/M26/M27 工作台回归。临时目录和端口，使用真实网页、网关与业务服务，仅模拟模型厂商响应。"""
if not __package__:
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import json
import os
import secrets
import shutil
import subprocess
import sys
import threading
import time
from collections import Counter
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
TASKS = "/api/tasks"
PREVIEW = "/api/desk/preview"


def save(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def verify_report_intro(report, md):
    """按任务的真实输入逐项核对题头，检查独立摘要与两种下载格式的段落边界。"""
    reading = report["reading"]
    heading, summary = reading["heading"], reading["summary"]
    header, body = md.replace("\r\n", "\n").split("## 一、核心风险研判\n\n", 1)
    assert header == f"# 50ETF 期权风险监测报告\n\n{heading}\n\n"
    assert summary == report["narrative"] == body.split("\n\n## 二、", 1)[0]
    assert reading["standalone_summary"] == heading + "\n\n" + summary
    assert summary.startswith("市场风险上，") and not any(c in summary for c in "【】")
    sim = report.get("simulation") or {}
    if report["source"] == "real":
        assert heading.count("【真实市场】") == heading.count(report["as_of"]) == 1
        assert "【模拟市场】" not in heading and report["as_of"] not in summary.replace(report["as_of"] + " 到期", "")
    else:
        assert heading.count("【模拟市场】") == 1 and "【真实市场】" not in heading
        assert all(sim[key] in heading for key in ("scenario", "scenario_name", "strength_label"))
        assert sim["scenario"] not in summary
    book = report["portfolio"]
    if book["positions"]:
        source = "自定义张数" if (sim or report["workbench"])["quantities"] is not None else "预设张数"
        assert heading.count("【模拟持仓】") == 1
        assert all(text in heading and text not in summary for text in (book["id"], book["name"], source))
        assert len(summary.split("\n\n")) == 2 and summary.count("\n\n持仓风险上，") == 1
    else:
        assert "【模拟持仓】" not in heading and "持仓风险上，" not in summary
    assert reading["version"] == "reading-v2"
    assert "【降级数据】" not in heading and "教学预算" not in md and "教学风险预算" not in md
    count = report["valid_indicator_count"]
    if count < 5:
        assert f"【{count}/5 项参评】" in heading and reading["limitations"]["text"]
    assert ("【持仓数据不完整】" in heading) == bool(book.get("degraded"))
    sections = [s["id"] for s in reading["sections"]]
    assert sections == ["market", "portfolio"] + (["watch"] if "watch" in sections else [])
    if not book["positions"]:
        assert reading["sections"][1]["text"] == "未导入模拟持仓。"
    assert set(reading["model_sections"] + reading["fallback_sections"]) <= {"summary", "market", "portfolio"}
    assert "历史案例对照" not in md and "夹具越界" not in md
    todo = next((s["text"].splitlines() for s in reading["sections"] if s["id"] == "watch"), [])
    assert 0 <= len(todo) <= 2 and all(0 < len(item) <= 20 and item in md for item in todo)
    assert ("重点核查事项" in md) == bool(todo)
    if not sim or not book["positions"]:
        assert "模拟情景净损失限额" not in md and "限额占用率" not in md
    return heading, summary


def verify_report_screen(loc, task, report):
    """核对页面、下载中的报告段落与独立历史表，含空核查栏的单列布局。"""
    reading = report["reading"]
    details = [s["text"] for s in reading["sections"] if s["id"] != "watch"]
    assert loc("#highlights p").all_text_contents() == details
    items = next((s["text"].splitlines() for s in reading["sections"] if s["id"] == "watch"), [])
    assert loc("#watch-reading li").all_text_contents() == items
    assert loc("#watch-reading").is_visible() == bool(items)
    if not items:
        assert loc("#archived").evaluate("e => getComputedStyle(e).gridTemplateColumns.split(' ').length === 1")
    source = {"local": "本地解读", "mixed": "部分段落采用本地解读", "model": "模型解读与本地核验"}
    assert source[reading["generation"]] in loc("#result-meta").text_content()
    if report["valid_indicator_count"] < 5:
        assert f"【{report['valid_indicator_count']}/5 项参评】" in loc("#source-badge").text_content()
    matches = (task["result"].get("case") or {}).get("matches") or []
    cells = loc("#cases tbody tr td:last-child").all_text_contents()
    assert cells == ["不足 0.01" if 0 < m["distance"] < .00005 else f"{m['distance'] * 100:.2f}" for m in matches]
    if matches:
        assert "百分点" in loc("#cases thead").text_content()
    return {"核查事项": items, "正文段数": len(details), "独立历史表分位差（百分点）": cells}


def browser(base, out):
    from playwright.sync_api import expect, sync_playwright

    errors, posts, paused = [], [], []
    delayed_previews = []
    delay_preview = False
    snapshots = []
    hold = reject = False

    def route(req):
        addr = req.request.url
        if not addr.startswith(base + "/"):
            errors.append("拦截非本轮测试服务")
            return req.abort()
        path = addr[len(base):].split("?")[0]
        if path.startswith("/api/snapshots/"):
            snapshots.append(path)
        if req.request.method == "POST":
            assert path in {TASKS, PREVIEW}, path
            posts.append((path, req.request.post_data_json))
            if reject:
                return req.fulfill(status=409, json={"detail": "模拟提交冲突"})
            if delay_preview and path == PREVIEW:
                delayed_previews.append(req)
                return
        if hold and path.startswith(TASKS + "/") and path.count("/") == 3:
            paused.append(req)
            return
        return req.continue_()

    with sync_playwright() as pw:
        edge = pw.chromium.launch(channel="msedge", headless=True)
        page = edge.new_page(viewport={"width": 1366, "height": 910}, service_workers="block", reduced_motion="reduce")
        page.set_default_timeout(45000)
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.route("**/*", route)
        loc = page.locator
        facts = {"Edge": edge.version, "错误": errors, "任务": [], "宽度": {}, "结果完整性": []}

        def get(path):
            reply = page.request.get(base + path)
            assert reply.ok, (path, reply.status)
            return reply.json()

        def capture(name):
            page.evaluate("window.scrollTo(0, 0)")
            page.screenshot(path=out / (name + ".png"), animations="disabled")

        def size(name):
            for w in (1366, 768, 390, 320):
                page.set_viewport_size({"width": w, "height": 910})
                width = page.evaluate("document.documentElement.scrollWidth")
                assert width <= w, (name, w, width)
                facts["宽度"].setdefault(name, {})[w] = width
                if w == 390:
                    capture(name + "_手机")
            page.set_viewport_size({"width": 1366, "height": 910})

        def shown():
            return page.evaluate("""() => {
              const ids = ["report-block","result-meta","narrative","features","source-badge","market-answer",
                           "position-answer","sim-preview","sim-lines","cases","chart-caption","desk-state"];
              const state = Object.fromEntries(ids.map(id=>[id,document.getElementById(id).textContent]));
              for (const id of ["report-json","report-md","snapshot-link","result-snapshot"])
                state[id] = document.getElementById(id).getAttribute("href");
              return state;
            }""")

        def unchanged(before, count):
            assert len(posts) == count, posts
            current = shown()
            assert current == before, {k: (v[:140], current[k][:140]) if v and current[k] else (v, current[k])
                                       for k, v in before.items() if current[k] != v}
            expect(loc("#report-block")).to_be_visible()
            expect(loc("#report-md")).to_be_visible()
            facts["结果完整性"].append({"累计提交": count, "结果栏": current["desk-state"],
                                       "报告及指标内容与链接": sha256(json.dumps(current).encode()).hexdigest()})

        def submit(status=202, path=TASKS):
            n = len(posts)
            with page.expect_response(lambda r: r.url == base + path and r.request.method == "POST") as sent:
                loc("#start-task").click()
            assert sent.value.status == status, (sent.value.status, sent.value.json().get("detail"))
            assert len(posts) == n + 1 and posts[-1][0] == path, posts
            return sent.value.json()

        def finish(trace, status="completed", visible=True):
            expect(loc("#trace-id")).to_have_text(trace)
            page.wait_for_function("""() => ['completed','failed','partial'].includes(
              document.querySelector('#task-status').dataset.status)""", timeout=90000)
            expect(loc("#task-status")).to_have_attribute("data-status", status)
            expect(loc("#start-task")).to_be_enabled(timeout=30000)
            path = TASKS + "/" + trace
            row = get(path)
            assert row["status"] == status
            entry = {"状态": status, "上屏": visible, "目标": row["inputs"]["goal"], "样本日": row["inputs"]["as_of"],
                     "来源": row["inputs"]["source"], "型号": row["inputs"]["model"],
                     "档位": row["inputs"]["reasoning_effort"]}
            facts["任务"].append(entry)
            if status == "failed":
                entry["原因"] = row["result"]["error"]
                return
            result = row["result"]
            versions = result["skill_versions"]
            report = get(path + "/report.json")
            assert set(versions) == set(result["skills"])
            assert versions == report["analysis"]["skill_versions"]
            assert all(versions[k] == directory[k]["version"] for k in versions)
            assert report["alert_level"] == result["risk"]["alert_level"]
            md = page.request.get(base + path + "/report.md").body().decode("utf-8")
            heading, summary = verify_report_intro(report, md)
            assert report["source"] == entry["来源"] and report["as_of"] == entry["样本日"]
            entry.update(报告题头=heading, 核心研判=summary, 双格式正文一致=True, 独立摘要含题头=True)
            for name, version in versions.items():
                assert md.count(f"- {name} v{version} · ") == 1
            assert "完整业务分析示例" not in md
            entry["解读"] = report["reading"]["generation"]
            if entry["型号"] == "deepseek-flash":
                assert "market" in report["reading"]["model_sections"] and "两翼报价" in md
            entry.update(等级=report["alert_level"], 技能版本=versions,
                         工具=[s["tool"] for s in row["plan"]], 案例=report["case"]["status"])
            if visible:
                expect(loc("#report-json")).to_have_attribute("href", path + "/report.json", timeout=20000)
                expect(loc("#report-md")).to_have_attribute("href", path + "/report.md")
                expect(loc("#result")).to_have_attribute("data-ready", "true")
                expect(loc("#draft-message")).to_be_hidden()
                expect(loc("#features tr")).to_have_count(5)
                expect(loc("#skills")).to_contain_text(versions["comprehensive"])
                entry.update(结果=loc("#desk-state").text_content(), 报告=loc("#result-meta").text_content())
                assert loc("#narrative").text_content() == summary
                assert entry["报告"].startswith(heading)
                entry.update(verify_report_screen(loc, row, report))
                entry["网页正文与下载一致"] = True
            return entry

        def pending(before, change):
            nonlocal hold
            hold = True
            trace = submit()["trace_id"]
            expect(loc("#trace-id")).to_have_text(trace)
            expect(loc("#start-task")).to_be_disabled()
            count = len(posts)
            unchanged(before, count)
            if change:
                change()
                unchanged(before, count)
            capture("在途修改" if change else "运行中")
            for _ in range(100):
                if paused:
                    break
                page.wait_for_timeout(30)
            assert paused, "未拦截任务读取"
            hold = False
            while paused:
                paused.pop().continue_()
            return trace

        try:
            page.goto(base, wait_until="networkidle")
            expect(loc("#start-task")).to_be_enabled()
            expect(loc("#result")).to_have_attribute("data-ready", "false")
            expect(loc("#report-block")).to_be_hidden()
            expect(loc("#features tr")).to_have_count(0)
            assert not get(TASKS) and not posts
            facts["初始"] = {k: loc("#" + k).text_content() for k in ("desk-state", "market-answer", "position-answer")}
            capture("首次打开")
            size("初始")
            directory = {s["id"]: s for s in get("/api/skills")}
            assert len(directory) == 6
            loc("#directory > summary").click()
            for key, item in directory.items():
                card = loc("#skills-" + key)
                card.locator("summary").click()
                expect(card).to_contain_text("v" + item["version"])
                expect(card).to_contain_text(item["description"])
                for field in ("scenarios", "inputs", "focus", "steps", "outputs", "examples"):
                    for label in item[field]:
                        expect(card).to_contain_text(label)
                for ref in item["tools"] + item["includes"]:
                    expect(card.locator(f'button[title="{ref}"]')).to_have_count(1)
                for ref, condition in item["conditions"].items():
                    expect(card.locator(f'button[title="{ref}"]')).to_contain_text(condition)
                assert "参考附录" not in card.inner_text()
                if key == "surface":
                    card.screenshot(path=out / "曲面技能.png")
                card.locator("summary").click()
            facts["目录"] = {key: item["version"] for key, item in directory.items()}
            facts["公开字段"] = "逐卡核对版本、职责、场景、输入、重点、步骤、输出、例问与工具和子技能链接"
            refs = {}
            expect(loc("#tools [data-scope=analysis] details")).to_have_count(4)
            for tool in get("/api/gateway/tools"):
                key = tool["name"]
                card = loc("#tools-" + key)
                card.locator("summary").click()
                refs[key] = card.locator("button[title]").evaluate_all("rows=>rows.map(r=>r.title)")
                assert refs[key] == tool["skills"] == [k for k, spec in directory.items() if key in spec["tools"]]
                card.locator("summary").click()
            facts["反向关联"] = refs
            loc("#tools-case__search_cases summary").click()
            loc('#tools-case__search_cases button[title="case_review"]').click()
            expect(loc("#skills-case_review")).to_have_attribute("open", "")
            loc("#skills-case_review summary").click()
            loc("#directory > summary").click()

            # 样本只到 2026 年 11 月。跨年后 12 月不存在，重选月份需要重新启用日控件。
            loc("#trade-year").select_option("2025")
            loc("#trade-month").select_option("12")
            loc("#trade-day").select_option("30")
            loc("#trade-year").select_option("2026")
            expect(loc("#trade-month")).to_have_value("")
            expect(loc("#trade-day")).to_have_value("")
            expect(loc("#trade-day")).to_be_disabled()
            expect(loc("#start-task")).to_be_disabled()
            capture("跨年缺月")
            loc("#trade-month").select_option("11")
            expect(loc("#trade-day")).to_be_enabled()
            expect(loc("#trade-day")).to_have_value("")
            expect(loc("#start-task")).to_be_disabled()
            capture("补月待选日期")
            loc("#trade-day").select_option("30")
            expect(loc("#start-task")).to_be_enabled()
            assert not posts and not snapshots
            facts["缺月恢复"] = "2025-12-30 切 2026 年，月日清空、日与运行禁用。重选 11 月，日可选仍为空，手选 30 日才可运行，全程零提交与快照读取"

            loc("#trade-year").select_option("2024")
            loc("#trade-month").select_option("08")
            loc("#trade-day").select_option("06")
            loc("#sim-portfolio").select_option("P02")
            loc("#sim-edit").click()
            expect(loc("#draft-legs input")).to_have_count(6)
            loc("#draft-legs input").nth(4).fill("4500")
            loc("#sim-apply").click()
            expect(loc("#sim-custom")).to_be_visible()
            loc("#sim-edit").click()
            loc("#sim-reset").click()
            loc("#sim-portfolio").select_option("")
            loc("#trade-year").select_option("2026")
            loc("#trade-month").select_option("11")
            loc("#trade-day").select_option("30")
            assert not posts and not snapshots
            facts["首次运行前"] = {"提交": len(posts), "快照读取": len(snapshots)}
            first = submit()["trace_id"]
            real = finish(first)
            assert real["等级"] == 2 and "2026-11-30" in real["报告"]
            before = shown()
            n = len(posts)
            loc("#trade-year").select_option("2025")
            expect(loc("#trade-day")).to_have_value("")
            expect(loc("#start-task")).to_be_disabled()
            expect(loc("#date-message")).to_be_visible()
            facts["无效交易日"] = loc("#date-message").inner_text()
            unchanged(before, n)
            capture("无效交易日")
            loc("#trade-day").select_option("28")
            loc("#settings summary").click()
            loc("#provider").select_option("kimi")
            loc("#provider").select_option("deepseek")
            loc("#model").select_option("deepseek-v4-pro")
            loc("#effort input[value=low]").check(force=True)
            loc("#goal").fill("请重点解读偏斜变化")
            expect(loc("#draft-message")).to_be_visible()
            unchanged(before, n)
            facts["编辑后"] = {"提示": loc("#draft-message").inner_text(),
                                "旧结果": before["desk-state"], "旧报告": before["result-meta"]}
            size("编辑后")
            capture("编辑后")
            reject = True
            submit(409)
            reject = False
            expect(loc("#form-message")).to_contain_text("模拟提交冲突")
            unchanged(before, n + 1)
            loc("#goal").fill("")
            failed = submit()["trace_id"]
            finish(failed, "failed", False)
            unchanged(before, n + 2)
            capture("任务失败后")

            loc("#effort input[value=max]").check(force=True)
            loc("#goal").fill("请重点解读偏斜变化")
            loc("#trade-year").select_option("2026")
            loc("#trade-day").select_option("23")
            stale = pending(before, lambda: loc("#trade-day").select_option("27"))
            stale_result = finish(stale, visible=False)
            assert stale_result["等级"] == 3 and "greeks" in stale_result["技能版本"]
            unchanged(before, n + 3)
            expect(loc("#draft-message")).to_be_visible()
            loc("#trade-year").select_option("2025")
            loc("#trade-day").select_option("28")
            trace = pending(before, None)
            second = finish(trace)
            assert second["等级"] == 0 and "2025-11-28" in second["报告"]
            assert second["目标"] == "请重点解读偏斜变化" and second["档位"] == "max"
            expect(loc("#report-limitations")).to_be_visible()
            loc("#goal").fill("")
            loc("#settings summary").click()
            before = shown()
            n = len(posts)
            loc("#source-simulated").check()
            loc("#sim-scenario").select_option("S02")
            loc("#sim-strength").select_option("light")
            loc("#sim-strength").select_option("strong")
            loc("#sim-portfolio").select_option("P02")
            unchanged(before, n)
            capture("选择模拟场景")
            sim = submit()["trace_id"]
            sample = finish(sim)
            assert "data_id" not in posts[-1][1]
            assert posts[-1][1]["workbench"] == {"market": "simulated", "scenario": "S02", "strength": "strong",
                                                 "portfolio": "P02", "quantities": None}
            assert sample["等级"] == 3 and "S02" in sample["结果"] and "P02" in sample["结果"]
            assert set(directory) == {skill for entry in facts["任务"] for skill in entry.get("技能版本", {})}
            expect(loc("#cases-answer")).to_contain_text("仅主动检索")
            expect(loc("#position-answer")).to_contain_text("已超过限额")
            size("模拟市场")
            capture("模拟分析")
            before = shown()
            n = len(posts)
            loc("#sim-edit").click()
            for box in loc("#draft-legs input").all():
                box.fill("0")
            loc("#sim-apply").click()
            expect(loc("#edit-error")).to_contain_text("非零")
            loc("#sim-cancel").click()
            loc("#sim-edit").click()
            loc("#draft-legs input").nth(4).fill("4500")
            loc("#sim-apply").click()
            unchanged(before, n)
            expect(loc("#draft-message")).to_be_visible()
            loc("#sim-edit").click()
            loc("#sim-reset").click()
            expect(loc("#draft-message")).to_be_hidden()
            unchanged(before, n)
            loc("#archive > summary").click()
            loc(f'#history [data-trace="{first}"]').click()
            expect(loc("#desk-state")).to_contain_text("2026-11-30")
            expect(loc("#report-json")).to_have_attribute("href", before["report-json"].replace(sim, first))
            assert loc("#result-meta").text_content().startswith(real["报告题头"])
            assert loc("#narrative").text_content() == real["核心研判"]
            facts["回放题头及核心研判一致"] = True
            expect(loc("#source-simulated")).to_be_checked()
            loc("#back-desk").click()
            expect(loc("#report-json")).to_have_attribute("href", before["report-json"])
            unchanged(before, n)
            loc("#sim-scenario").select_option("S01")
            loc("#sim-portfolio").select_option("")
            quiet = finish(submit()["trace_id"])
            assert quiet["等级"] == 0 and not quiet["核查事项"]
            assert "限额" not in loc("#position-panel").text_content()
            facts["无核查事项时单列"] = True
            capture("无核查事项")
            before, n = shown(), len(posts)
            loc("#sim-portfolio").select_option("P02")
            loc("#tab-cases").click()
            case = loc("#case-results button").first
            case.wait_for()
            day = case.get_attribute("data-day")
            case.click()
            expect(loc("#source-real")).to_be_checked()
            assert day == "-".join(loc("#trade-" + part).input_value() for part in ("year", "month", "day"))
            unchanged(before, n)
            facts["复盘后待运行"] = day
            loc("#sim-edit").click()
            loc("#draft-legs input").nth(4).fill("4500")
            loc("#sim-apply").click()
            loc("#settings summary").click()
            loc("#provider").select_option("local")
            unchanged(before, n)
            preview = submit(200, PREVIEW)
            expect(loc("#report-block")).to_be_hidden()
            expect(loc("#desk-state")).to_contain_text(day)
            assert preview["snapshot"]["as_of"] == day
            assert posts[-1][1]["quantities"][4] == 4500
            expect(loc("#sim-lines")).to_contain_text("+4,500")
            assert len(get(TASKS)) == len(facts["任务"]) and not errors
            facts["本地试算"] = loc("#desk-state").inner_text()
            # 空目录下也要主动点击，试算失败不能抹掉上一份结果或变成模型调用。
            page.route(base + "/api/models", lambda req: req.fulfill(json=[]))
            count = len(posts)
            page.reload(wait_until="networkidle")
            expect(loc("#provider")).to_have_value("local")
            expect(loc("#result")).to_have_attribute("data-ready", "false")
            loc("#source-simulated").check()
            loc("#sim-scenario").select_option("S03")
            assert len(posts) == count
            submit(200, PREVIEW)
            expect(loc("#desk-state")).to_contain_text("S03")
            before = shown()
            loc("#sim-scenario").select_option("S04")
            # 返回前后各放行一次在途 S04 响应，草稿请求均保持原值，单靠草稿相等无法通过。
            loc("#archive > summary").click()
            delay_preview = True
            facts["回放期间试算响应"] = []
            for status, early_return in [(s, early) for s in (200, 409, 500) for early in (False, True)]:
                with page.expect_request(base + PREVIEW):
                    loc("#start-task").click()
                expect(loc("#start-task")).to_be_disabled()
                expect(loc("#run-label")).to_contain_text("试算中")
                loc(f'#history [data-trace="{first}"]').click()
                expect(loc("#desk-state")).to_contain_text("历史回放")
                expect(loc("#report-json")).to_have_attribute("href", TASKS + "/" + first + "/report.json")
                history = shown()
                title = loc("#replay-state").text_content()
                if early_return:
                    loc("#back-desk").click()
                    assert shown() == before
                assert len(delayed_previews) == 1
                with page.expect_response(base + PREVIEW) as late:
                    pending = delayed_previews.pop()
                    if status == 200:
                        pending.continue_()
                    else:
                        pending.fulfill(status=status, json={"detail": "已失效的试算错误"})
                assert late.value.status == status
                if status == 200:
                    assert late.value.json()["risk"]["simulation"]["scenario"] == "S04"
                page.wait_for_load_state("networkidle")
                expect(loc("#form-message")).to_be_hidden()
                if not early_return:
                    expect(loc("#start-task")).to_be_disabled()
                    assert shown() == history and loc("#replay-state").text_content() == title
                    if status == 200:
                        capture("试算迟到仍在回放")
                    loc("#back-desk").click()
                expect(loc("#start-task")).to_be_enabled()
                expect(loc("#sim-scenario")).to_have_value("S04")
                assert shown() == before
                facts["回放期间试算响应"].append([status, "返回后" if early_return else "回放中", "通过"])
            delay_preview = False
            facts["试算与回放"] = "S03 为旧结果，S04 本地请求在途打开已归档的 2026-11-30，实际响应 S04 在回放中或返回后到达均未覆盖。回放标题、报告和链接一致，返回后仍显示 S03，草稿仍为 S04"
            reject = True
            submit(409, PREVIEW)
            expect(loc("#form-message")).to_contain_text("模拟提交冲突")
            assert shown() == before and len(get(TASKS)) == len(facts["任务"]) and not errors
            facts["无模型"] = "首次不计算，主动试算 S03 成功，S04 试算失败保留 S03，无新增任务"
            facts["显式提交"] = dict(Counter(path for path, _ in posts))
            facts["含模拟冲突"] = {"正式提交": 1, "本地试算": 1}
            save(out / "网页.json", facts)
        except Exception:
            capture("失败定位")
            save(out / "失败记录.json", facts)
            raise
        finally:
            edge.close()


def run():
    import httpx
    import uvicorn
    import yaml

    from riskapp.integrations.models import client as models
    from riskapp.agent import skill_loader as skill_catalog
    from run_stack import LocalStack
    from tools.browser.check_m17_ui import presets
    from tools.regression.check_t03 import free_ports

    qa = os.environ.get("QA_PYTHON") or Path(os.environ["TEMP"]) / "option-risk-qa/Scripts/python.exe"
    out = next(p for n in range(1, 1000) if not (p := ROOT / f"var/checks/m18-ui-v{n}").exists())
    out.mkdir(parents=True)
    print(out, flush=True)
    tracked = [ROOT / "riskapp" / f for f in ("static/index.html", "static/core/style.css", "static/core/app.js",
               "static/analysis/simulation.js", "agent/executor.py", "agent/skill_loader.py", "runtime/workbench/tasks.py", "integrations/mcp/business_tools.py",
               "reports/markdown.py", "reports/archive.py", "integrations/models/client.py", "reports/interpretation.py", "simulation/positions.py", "analysis/portfolio_risk/impact.py")]
    tracked += [Path(__file__).resolve(), *ROOT.glob("skills/*/*/SKILL.md")]

    def hashes():
        return {p.relative_to(ROOT).as_posix(): sha256(p.read_bytes()).hexdigest() for p in tracked}

    version = hashes()
    calls, sections = [], []
    specs = skill_catalog.load_catalog()
    ports = free_ports(6)
    assert not set(ports).intersection({8765, 8770, 8771, 8772, 8773, 8774})
    legacy = {"DEEPSEEK_API_KEY": secrets.token_hex(20), "KIMI_API_KEY": secrets.token_hex(20)}
    original = httpx.AsyncHTTPTransport.handle_async_request

    async def transport(this, request):
        if request.url.host == "127.0.0.1" and request.url.port == ports[4]:
            return await original(this, request)
        assert request.url.host == "api.deepseek.com" and request.method == "POST"
        assert request.headers.get("authorization") == "Bearer " + legacy["DEEPSEEK_API_KEY"]
        raw = json.loads(request.content)
        payload = json.loads(raw["messages"][-1]["content"])
        model, effort = raw["model"], raw["reasoning_effort"]
        assert "参考附录" not in raw["messages"][-1]["content"]
        assert "完整业务分析示例" not in str(raw["messages"])
        if "必要工具" in payload:
            text = payload["技能说明"]
            names = [k for k, s in specs.items() if s.prompt() in text]
            assert names and text.count("### 01 ") == len(names) and "### 05 " not in text
            sections.append(["规划", names])
        elif "专业口径" in payload:
            texts = payload["专业口径"]
            names = [k for k, s in specs.items() if s.explanation() in texts]
            assert names and len(names) == len(texts) and "### 01 " not in str(texts)
            sections.append(["解读", names])
        if "技能索引" in payload:
            phase = "意图"
            answer = {"skills": ["surface"]}
        elif "必要工具" in payload:
            phase = "规划"
            if effort == "low":
                calls.append([model, effort, "模拟 400"])
                return httpx.Response(400, json={"error": {"message": "模拟任务失败"}})
            answer = {"steps": [{"tool": t, "run_if": "on_alert" if t.startswith("case__") else "always",
                                  "arguments": {"mode": "comprehensive"} if t.startswith("risk__") else {}}
                                 for t in payload["必要工具"]]}
        else:
            phase = "解读"
            assert payload["格式"] == "reading-v1"
            assert payload["需要字段"] in (["summary", "market"], ["summary", "market", "portfolio"])
            answer = ({"market": "比较两翼报价时，要区分单侧变化与两翼同步移动。", "watch": "夹具越界核查事项", "cases": "夹具越界历史解读"}
                      if model == "deepseek-flash" else {})
        calls.append([model, effort, phase])
        return httpx.Response(200, json={"id": "fixture", "model": model, "created": 1, "object": "chat.completion",
                              "choices": [{"index": 0, "finish_reason": "stop",
                                           "message": {"role": "assistant", "content": json.dumps(answer)}}]})

    env = {k: v for k, v in os.environ.items()
           if not k.endswith(("_KEY", "_TOKEN", "_PROXY")) and not k.startswith(("RISK", "OPENAI_", "GATEWAY_"))}
    with TemporaryDirectory() as temp:
        work = Path(temp)
        config = yaml.safe_load((ROOT / "config/gateway.yaml").read_bytes())
        for port, service in zip(ports, config["services"].values()):
            service.update(url=f"http://127.0.0.1:{port}/mcp", enabled=True, timeout=40)
        path = work / "gateway.yaml"
        path.write_text(yaml.safe_dump(config), encoding="utf-8")
        save(work / "models.yaml", presets())
        # 只复制已索引的市场基础快照，排除正式工作台冻结的输入与用户持仓。
        (work / "market/index").mkdir(parents=True)
        for index in (ROOT / "var/market/index").glob("mkt-real-*.json"):
            shutil.copyfile(index, work / "market/index" / index.name)
            shutil.copyfile(index.parent.parent / index.name, work / "market" / index.name)
        shutil.copytree(ROOT / "var/study_v5", work / "study_v5")
        env.update(RISKAPP_DATA_DIR=temp, RISK_DB_PATH=str(work / "tasks.sqlite3"), PYTHONDONTWRITEBYTECODE="1",
                   OPENAI_AGENTS_DISABLE_TRACING="1", GATEWAY_API_KEY=secrets.token_urlsafe(32),
                   RISK_SERVICE_KEY=secrets.token_urlsafe(32), GATEWAY_URL=f"http://127.0.0.1:{ports[4]}/mcp")
        with (patch.dict(os.environ, env, clear=True),
              patch.object(models, "ACCESS_FILE", work / "model_access.json"),
              patch.object(models, "CONFIG_FILE", work / "models.yaml"),
              patch.object(models, "dotenv_values", return_value=legacy),
              patch.object(httpx.AsyncHTTPTransport, "handle_async_request", transport),
              (out / "进程.log").open("w", encoding="utf8") as log,
              LocalStack(path, ports[4], None, log=log)):
            from riskapp.integrations.models import storage as model_store
            from riskapp.app import app

            assert model_store.directory() == work / "local"
            model_store.migrate()
            server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=ports[5], log_level="error"))
            thread = threading.Thread(target=server.run, daemon=True)
            thread.start()
            try:
                for _ in range(100):
                    if server.started:
                        break
                    time.sleep(.1)
                assert server.started
                subprocess.run([str(qa), "-B", "-X", "utf8", str(Path(__file__).resolve()), "--browser",
                                f"http://127.0.0.1:{ports[5]}", str(out)], check=True)
                assert [c[-1] for c in calls] == ["规划", "解读", "模拟 400"] + ["意图", "规划", "解读"] * 2 + ["规划", "解读"] * 2
                assert hashes() == version, "验收期间源文件发生了变化，请重新验证。"
                assert set(sections[1][1]) == {"comprehensive", "report", "surface", "case_review"}
                assert set(sections[-3][1]) == {"comprehensive", "report", "surface", "portfolio"}
                assert "portfolio" not in sections[-1][1]
                save(out / "阶段加载.json", sections)
                save(out / "版本.json", version)
                print("通过", calls)
            finally:
                save(out / "模拟请求.json", calls)
                server.should_exit = True
                thread.join(timeout=15)


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("本工具需要启用断言")
    if sys.argv[1:2] == ["--browser"]:
        browser(sys.argv[2], Path(sys.argv[3]))
    else:
        run()

