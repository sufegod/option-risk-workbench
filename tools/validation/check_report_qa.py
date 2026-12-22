"""首演真实网页自测。须指定 --live，会调用本机已配置的报告模型。仅用于 qa_demo_stack 的隔离目录。"""
import argparse
import hashlib
import json
import platform
import re
import sqlite3
from contextlib import closing
from pathlib import Path

from playwright.sync_api import expect, sync_playwright


def digest(data):
    return hashlib.sha256(data).hexdigest()


def save(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def fingerprint(work):
    with closing(sqlite3.connect((work / "tasks.sqlite3").as_uri() + "?mode=ro", uri=True)) as db:
        tasks = db.execute("select * from tasks order by trace_id").fetchall()
        events = db.execute("select * from trace_events order by event_id").fetchall()
    info = {"任务数": len(tasks), "事件数": len(events), "任务与事件": digest(repr((tasks, events)).encode())}
    for directory in ["market", "assessments", "reports", "study_v5"]:
        items = sorted((work / directory).rglob("*.*"))
        h = hashlib.sha256()
        for p in items:
            h.update(p.relative_to(work).as_posix().encode())
            h.update(str(p.stat().st_mtime_ns).encode())
            h.update(p.read_bytes())
        info[directory] = [len(items), h.hexdigest()]
    return info


def log(work):
    file = work / "调用.jsonl"
    return [json.loads(x) for x in file.read_text(encoding="utf-8").splitlines()] if file.exists() else []


def run(page, base, work, out):
    loc = page.locator
    page.set_default_timeout(20000)
    page.goto(base, wait_until="networkidle", timeout=75000)
    expect(loc("#qa-toggle")).to_be_hidden()
    for name, value in zip(["trade-year", "trade-month", "trade-day", "sim-portfolio"],
                           ["2026", "11", "30", "P01"], strict=True):
        loc("#" + name).select_option(value)
    assert loc("#provider").input_value() not in ("local", "")
    expect(loc("#start-task")).to_be_enabled()
    with page.expect_response(lambda r: r.url == base + "/api/tasks" and r.request.method == "POST",
                              timeout=60000) as sent:
        loc("#start-task").click()
    if sent.value.status != 202:
        raise RuntimeError(sent.value.json().get("detail"))
    trace = sent.value.json()["trace_id"]
    print("已启动", trace, flush=True)
    page.wait_for_function("""() => !document.querySelector('#qa-toggle').hidden ||
      ['failed','partial','completed'].includes(document.querySelector('#task-status').dataset.status)""",
                           timeout=480000)
    task = page.request.get(base + "/api/tasks/" + trace).json()
    if not task.get("report_path"):
        raise RuntimeError((task["result"] or {}).get("error", task["status"]))
    expect(loc("#qa-label")).to_have_text("报告问答", timeout=30000)
    expect(loc("#qa-toggle")).to_be_visible()
    expect(loc("#qa-panel")).to_be_hidden()
    i, risk = task["inputs"], task["result"]["risk"]
    assert i["as_of"] == "2026-11-30" and i["workbench"]["portfolio"] == "P01" and i["source"] == "real"
    report = {"任务": trace, "状态": task["status"], "快照": i["data_id"], "日期": i["as_of"],
              "组合": i["workbench"], "原账户摘要": digest(i["provider"].encode())[:12],
              "型号": i["model"], "档位": i["reasoning_effort"], "规则": risk.get("calibration"),
              "RR25": risk["features"]["rr25_change"],
              "返回型号": [x.get("actual_model") for x in task["result"]["model_calls"]],
              "运行环境": [platform.platform(), page.context.browser.version],
              "正式分析调用": log(work), "摘要": loc("#narrative").inner_text()}
    save(out / "报告.json", report)
    print("报告就绪", report["状态"], report["摘要"], flush=True)
    save(out / "问答前.json", fingerprint(work))
    from tools.browser.qa_browser_steps import exercise
    exercise(page, work, out, report)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", required=True)
    parser.add_argument("work", type=Path)
    parser.add_argument("base")
    args = parser.parse_args()
    work = args.work.resolve()
    assert (work.parent == Path("var/checks").resolve() and re.fullmatch("qa_run_v[0-9]+", work.name)
            and (work / "gateway.yaml").exists() and re.fullmatch(r"http://127\.0\.0\.1:\d+", args.base))
    out = work / "演示"
    out.mkdir()
    files = [*Path("riskapp").rglob("*.py"), *Path("riskapp/static").rglob("*.*"), *Path("skills").glob("*/*/SKILL.md")]
    save(out / "版本.json", {p.as_posix(): digest(p.read_bytes()) for p in files})
    errors = []
    with sync_playwright() as pw:
        edge = pw.chromium.launch(channel="msedge", headless=True)
        page = edge.new_page(viewport={"width": 1440, "height": 920}, reduced_motion="reduce",
                             service_workers="block", locale="zh-CN")
        page.on("pageerror", lambda e: errors.append(str(e)))
        try:
            run(page, args.base, work, out)
        except Exception:
            page.screenshot(path=out / "诊断.png")
            raise
        finally:
            save(out / "网页错误.json", errors)
            edge.close()


if __name__ == "__main__":
    main()
