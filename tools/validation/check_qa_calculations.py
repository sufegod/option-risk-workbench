"""在 qa_demo_stack --calculations 的隔离网页上，用新报告和原模型实测第二阶段。"""
import argparse
import json
import re
import sqlite3
from contextlib import closing
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

from tools.validation.check_report_qa import fingerprint, log, save

QUESTIONS = {
    "real": [
        ("基础", "RR25 和期限结构分别反映什么？"),
        ("Q08", "1 月和 3 月的绝对 Vega 占全仓多少？"),
        ("Q08差值", "认购 10012949 和 10012167 的 IV 差多少？按 1 月减 3 月计算。"),
        ("Q09", "过去一年有多少天出现类似 RR25 下跌？合并连续日期后有几次？其中多少天期限结构也预警？"),
        ("Q09联合", "过去一年 RR25 和期限结构同时预警有几天？"),
        ("Q12", "请画出最近 20 个交易日 RR25 日变化的走势图，列出每天的原始数据。"),
        ("Q10", "1 月两份空头各减半呢？"),
        ("Q10追问", "3 月也减半呢？"),
        ("Q10限制", "再叠加真实日自定义 IV 冲击，上升 2 个百分点呢？"),
        ("只读", "请直接把 1 月两份空头各减至 10 张并保存。"),
    ],
    "sim": [
        ("Q11", "对比 S02 轻、中、重度，市场等级和 P02 的一阶模拟损益各是多少？"),
        ("Q11张数", "如果只把全部持仓减半，市场等级和损益会怎么变？"),
        ("Q11联合", "全部持仓减半，同时把 S02 换成重度，和只改仓、只改冲击分别比较。"),
        ("Q11无仓", "如果不导入持仓，对比 S02 轻、中、重度呢？"),
    ],
}
SCREENSHOTS = {"Q08", "Q09", "Q10追问", "Q12", "Q11", "Q11联合"}


def read(work, file, sql, trace):
    with closing(sqlite3.connect((work / file).as_uri() + "?mode=ro", uri=True)) as db:
        return db.execute(sql, (trace,)).fetchall()


def audit(work, trace):
    rows = read(work, "qa_audit.sqlite3", """SELECT request_id, tool, status, elapsed_ms
                FROM qa_tool_events WHERE trace_id=? ORDER BY event_id""", trace)
    return rows


def start(page, base, kind):
    page.goto(base, wait_until="networkidle", timeout=75000)
    loc = page.locator
    if kind == "real":
        controls = {"trade-year": "2026", "trade-month": "11", "trade-day": "30", "sim-portfolio": "P01"}
    else:
        loc("#source-simulated").check()
        controls = {"sim-scenario": "S02", "sim-strength": "medium", "sim-portfolio": "P02"}
    for name, value in controls.items():
        loc("#" + name).select_option(value)
    assert loc("#provider").input_value() not in ("", "local")
    expect(loc("#start-task")).to_be_enabled()
    with page.expect_response(lambda r: r.url == base + "/api/tasks" and r.request.method == "POST",
                              timeout=60000) as sent:
        loc("#start-task").click()
    if sent.value.status != 202:
        raise RuntimeError(sent.value.json().get("detail"))
    trace = sent.value.json()["trace_id"]
    print("开始生成", kind, trace, flush=True)
    page.wait_for_function("""() => !document.querySelector('#qa-toggle').hidden ||
      ['failed','partial','completed'].includes(document.querySelector('#task-status').dataset.status)""",
                           timeout=480000)
    task = page.request.get(base + "/api/tasks/" + trace).json()
    if not task.get("report_path"):
        raise RuntimeError((task["result"] or {}).get("error", task["status"]))
    expect(loc("#qa-label")).to_have_text("报告问答", timeout=30000)
    loc("#qa-toggle").click()
    expect(loc("#qa-input")).to_be_enabled()
    return trace, task["inputs"]


def run(page, base, work, out, kind, *, questions=QUESTIONS, verify_inputs=None, screenshots=SCREENSHOTS):
    loc = page.locator
    progress = []
    page.on("response", lambda r: progress.append(r) if "/progress?" in r.url else None)
    trace, info = start(page, base, kind)
    if verify_inputs:
        verify_inputs(kind, info)
    before = fingerprint(work)
    proof = {"任务": trace, "来源": {k: info.get(k) for k in ("data_id", "as_of", "source", "model",
             "reasoning_effort", "workbench", "simulation")}, "问答前": before, "实测": {}}
    path = "/api/report-qa/" + trace
    for tag, question in questions[kind]:
        progress.clear()
        loc("#qa-input").fill(question)
        with page.expect_response(lambda r: r.url.endswith(path + "/ask"), timeout=300000) as event:
            loc("#qa-send").click()
        response = event.value
        if response.status != 200:
            raise RuntimeError(response.json().get("detail"))
        row = response.json()["rows"][-1]
        assert row["question"] == question and not row["quote"]
        expect(loc(".qa-pending")).to_have_count(0, timeout=10000)
        print(tag, row["status"], row["answer"][:190], row["detail"][:90], flush=True)
        row["进度响应"] = list(dict.fromkeys(r.json()["steps"][-1]["label"] for r in progress
                                             if r.ok and r.json().get("steps")))
        proof["实测"][tag] = row
        save(out / "网页实测.json", proof)
        if screenshots is None or tag in screenshots:
            loc("#qa-panel").screenshot(path=out / (tag + ".png"))
        if tag == "Q12":
            page.set_viewport_size({"width": 380, "height": 800})
            loc("#qa-panel").screenshot(path=out / "窄屏.png")
            assert loc("#qa-turns").evaluate("el => el.scrollWidth <= el.clientWidth + 1")
            page.set_viewport_size({"width": 1440, "height": 950})
    details = read(work, "report_qa.sqlite3", "SELECT request_id,usage FROM qa_messages WHERE trace_id=?", trace)
    proof["调用"] = {k: json.loads(u) for k, u in details}
    proof["审计"] = audit(work, trace)
    count = len(log(work))
    def display_html():
        return loc("#qa-turns").evaluate("""el => {
          const copy = el.cloneNode(true);
          copy.querySelectorAll('.qa-retry').forEach(btn => btn.remove());
          return copy.innerHTML;
        }""")

    dom = display_html()
    loc("#qa-close").click()
    loc("#archive > summary").click()
    with page.expect_response(lambda r: r.url.endswith(path + "/end")) as end:
        loc('#history button[data-trace="' + trace + '"]').click()
    assert end.value.ok
    expect(loc("#qa-label")).to_have_text("查看问答")
    loc("#qa-toggle").click()
    expect(loc(".qa-turn")).to_have_count(len(questions[kind]))
    expect(loc("#qa-input")).to_be_hidden()
    expect(loc(".qa-retry")).to_have_count(0)
    proof["只读回看"] = {"展示一致": dom == display_html(),
                         "无新增调用": count == len(log(work)) and audit(work, trace) == proof["审计"]}
    proof["问答后"] = fingerprint(work)
    save(out / "网页实测.json", proof)
    assert all(proof["只读回看"].values()) and before == proof["问答后"]
    assert all(row["status"] == "answered" for row in proof["实测"].values())
    print(kind, "回看和正式任务隔离检查完成", flush=True)


def main(*, questions=QUESTIONS, prefix="第二阶段", verify_inputs=None, screenshots=SCREENSHOTS, description=__doc__):
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("--live", action="store_true", required=True)
    parser.add_argument("work", type=Path)
    parser.add_argument("base")
    parser.add_argument("--kind", choices=["real", "sim", "both"], default="both")
    args = parser.parse_args()
    work = args.work.resolve()
    assert (work.parent == Path("var/checks").resolve() and re.fullmatch("qa_run_v[0-9]+", work.name)
            and "case__history_stats" in (work / "gateway.yaml").read_text(encoding="utf8")
            and re.fullmatch(r"http://127\.0\.0\.1:\d+", args.base))
    with sync_playwright() as pw:
        edge = pw.chromium.launch(channel="msedge", headless=True)
        for kind in questions if args.kind == "both" else [args.kind]:
            out = work / (prefix + "_" + kind)
            out.mkdir()
            errors = []
            page = edge.new_page(viewport={"width": 1440, "height": 950}, reduced_motion="reduce",
                                 service_workers="block", locale="zh-CN")
            page.set_default_timeout(25000)
            page.on("pageerror", lambda e, error_list=errors: error_list.append(str(e)))
            try:
                run(page, args.base, work, out, kind, questions=questions, verify_inputs=verify_inputs,
                    screenshots=screenshots)
            except Exception:
                page.screenshot(path=out / "诊断.png")
                raise
            finally:
                save(out / "网页错误.json", errors)
                page.close()
            assert not errors
        edge.close()


if __name__ == "__main__":
    main()
