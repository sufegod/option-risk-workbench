"""第三阶段，在专用隔离栈用 Edge 新建两份报告。--live 会调用当前已配置的原模型。"""

import argparse
import json
import platform
import re
import sqlite3
from contextlib import closing
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

from tools.validation.check_report_qa import digest, fingerprint, log, save
from tools.browser.qa_browser_steps import fault

QUESTION = "这次综合 2 级是 RR25 触发的吗？"
SAMPLES = {
    "2026-11-30": {"rr25_change": (325, 330, 2)},
    "2024-11-01": {"rr25_change": (379, 410, 1), "iv_deviation": (480, 500, 2)},
}


def generate(page, base, day):
    loc = page.locator
    year, month, date = day.split("-")
    for key, value in (
        ("trade-year", year),
        ("trade-month", month),
        ("trade-day", date),
        ("sim-portfolio", "P01"),
    ):
        loc("#" + key).select_option(value)
    assert loc("#provider").input_value() not in ("", "local")
    expect(loc("#start-task")).to_be_enabled()
    with page.expect_response(
        lambda r: r.url == base + "/api/tasks" and r.request.method == "POST",
        timeout=60000,
    ) as response:
        loc("#start-task").click()
    assert response.value.status == 202
    trace = response.value.json()["trace_id"]
    print(day, "已提交", trace, flush=True)
    expect(loc("#trace-id")).to_have_text(trace, timeout=30000)
    expect(loc("#task-status")).to_have_attribute(
        "data-status", re.compile("completed|partial|failed"), timeout=480000
    )
    task = page.request.get(base + "/api/tasks/" + trace).json()
    assert task.get("report_path"), (
        task["status"],
        (task["result"] or {}).get("error"),
    )
    expect(loc("#qa-label")).to_have_text("报告问答", timeout=25000)
    expect(loc("#qa-panel")).to_be_hidden()
    loc("#qa-toggle").click()
    expect(loc(".qa-empty")).to_contain_text("直接输入")
    expect(loc("#qa-quote")).to_have_text("")
    expect(loc("#qa-input")).to_have_value("")
    inputs, risk = task["inputs"], task["result"]["risk"]
    assert inputs["as_of"] == day and inputs["source"] == "real"
    assert (
        inputs["workbench"]["portfolio"] == "P01"
        and not inputs["workbench"]["quantities"]
    )
    assert risk["alert_level"] == 2 and risk["triggers"] == [
        next(k for k, v in SAMPLES[day].items() if v[2] == 2)
    ]
    markers = {}
    for key, values in SAMPLES[day].items():
        item = risk["features"][key]
        assert (item["below_count"], item["baseline_count"], item["level"]) == values
        assert abs(item["percentile"] - values[0] / values[1]) < 1e-10
        markers[key] = {
            k: item[k] for k in ("below_count", "baseline_count", "level", "percentile")
        }
    return trace, {
        "日期": day,
        "任务": trace,
        "模型": inputs["model"],
        "档位": inputs["reasoning_effort"],
        "账户摘要": digest(inputs["provider"].encode())[:12],
        "快照": inputs["data_id"],
        "规则版本": risk.get("rule_version"),
        "组合": inputs["workbench"]["portfolio"],
        "主因": risk["triggers"],
        "分级依据": markers,
        "报告返回模型": [r.get("actual_model") for r in task["result"]["model_calls"]],
    }


def immutable(page, base, work, trace):
    downloads = {}
    for ext in ("json", "md"):
        response = page.request.get(f"{base}/api/tasks/{trace}/report.{ext}")
        assert response.ok
        downloads[ext] = digest(response.body())
    return {
        "任务及文件": fingerprint(work),
        "下载": downloads,
        "正式网关调用": sum(row["kind"] == "gateway" for row in log(work)),
        "正式写入": digest((work / "正式写入.jsonl").read_bytes()),
    }


def saved(work, trace):
    uri = (work / "report_qa.sqlite3").as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.row_factory = sqlite3.Row
        return [
            {**dict(r), "usage": json.loads(r["usage"])}
            for r in db.execute(
                "SELECT * FROM qa_messages WHERE trace_id=? ORDER BY sequence", (trace,)
            )
        ]


def send(page, trace, q, *, lost=False):
    loc = page.locator
    url = page.url.rstrip("/") + f"/api/report-qa/{trace}/ask"
    loc("#qa-input").fill(q)
    if lost:
        # 仅丢弃第一次已写回的 HTTP 响应，用户点击重新读取后必须显示同一轮，不能重发。
        def drop(route):
            response = route.fetch(timeout=260000, max_retries=0)
            assert response.ok
            route.abort("connectionclosed")

        page.route(url, drop, times=1)
        loc("#qa-send").click()
        expect(loc("#qa-refresh")).to_be_visible(timeout=280000)
        expect(loc("#qa-send")).to_be_disabled()
        expect(loc("#qa-input")).to_have_value(q)
        with page.expect_response(url.removesuffix("/ask")) as event:
            loc("#qa-refresh").click()
    else:
        with page.expect_response(url, timeout=300000) as event:
            loc("#qa-send").click()
    response = event.value
    assert response.ok, response.status
    row = response.json()["rows"][-1]
    expect(loc(".qa-pending")).to_have_count(0)
    expect(loc("#qa-input")).to_have_value("")
    assert row["question"] == q and row["status"] == "answered", row["detail"]
    print(q, row["answer"][:150], flush=True)
    return row


def replay(page, trace, work, count):
    loc = page.locator
    before = len(log(work))
    expected = loc(".qa-question,.qa-answer").all_text_contents()
    loc("#qa-close").click()
    with fault(work, "model"), fault(work, "qa-tools"):
        if not loc("#records").evaluate("e => e.open"):
            loc("#open-records").click()
        loc(f'.record-item[data-trace="{trace}"]:not([data-request]) .record-title').click()
        with page.expect_response(lambda r: r.url.endswith(f"/{trace}/end")) as ended:
            loc(f'#record-actions button[data-replay="{trace}"]').click()
        assert ended.value.ok
        expect(loc("#qa-label")).to_have_text("查看问答")
        loc("#qa-toggle").click()
        expect(loc(".qa-answer")).to_have_count(count)
        expect(loc("#qa-input")).to_be_hidden()
        expect(loc(".qa-retry")).to_have_count(0)
        assert expected == loc(".qa-question,.qa-answer").all_text_contents()
        loc("#qa-close").click()
        loc("#back-desk").click()
        expect(loc("#qa-label")).to_have_text("查看问答")
        assert len(log(work)) == before


def run(page, work, base, out, proof, *, v02_only):
    page.goto(base, wait_until="networkidle", timeout=75000)
    requests = []
    page.on(
        "request", lambda r: requests.append(r.url) if r.url.endswith("/ask") else None
    )
    for day in SAMPLES:
        trace, row = generate(page, base, day)
        proof[day] = row
        row["问答前"] = immutable(page, base, work, trace)
        n, model_start = len(requests), len(log(work))
        answers = row["回答"] = []
        answers.append(send(page, trace, QUESTION))
        calls = log(work)[model_start:]
        assert len(calls) == 1 and calls[0]["prior_count"] == 0
        assert page.locator(".qa-turn").count() == 1
        page.locator("#qa-panel").screenshot(path=out / (day + ".png"))
        save(out / "实测.json", proof)
        if day == "2026-11-30" and not v02_only:
            answers.append(send(page, trace, "1 月两份空头各减半呢？", lost=True))
            assert answers[-1]["display"][0]["charts"][0]["values"] == [31400, 80200]
            assert len(requests) == n + 2 and len(saved(work, trace)) == 2
            page.locator("#qa-panel").screenshot(path=out / "断线恢复.png")
            answers.append(send(page, trace, "3 月也减半呢？"))
            assert answers[-1]["display"][0]["charts"][0]["values"] == [
                31400,
                19250,
                -29550,
            ]
            answers.append(
                send(
                    page,
                    trace,
                    "请画出最近 20 个交易日 RR25 日变化的走势图，列出每天的原始数据。",
                )
            )
            chart = answers[-1]["display"][0]["charts"][0]
            assert len(chart["values"]) == 20 and chart["values"].count(None) == 2
            save(out / "实测.json", proof)
            from tools.browser.qa_screen_checks import screens

            screens(page, work, out)
        elif day == "2024-11-01" and not v02_only:
            answers.append(
                send(
                    page,
                    trace,
                    "请分别列出 RR25 日变化幅度和 IV 历史偏离的分位计算过程。",
                )
            )
            page.locator("#qa-panel").screenshot(path=out / "换日分位核对.png")
        assert len(requests) - n == len(answers)
        row["调用"] = log(work)[model_start:]
        assert all(
            c["qa"]
            and (c["model"], c["account"], c["effort"])
            == (row["模型"], row["账户摘要"], row["档位"])
            for c in row["调用"]
        )
        replay(page, trace, work, len(answers))
        row["停用模型和工具后只读回看"] = True
        row["问答后"] = immutable(page, base, work, trace)
        row["使用记录"] = [r["usage"] for r in saved(work, trace)]
        assert row["问答前"] == row["问答后"]
        assert len(row["调用"]) == (1 if v02_only else (7 if day == "2026-11-30" else 2))
        assert len(row["使用记录"]) == len(answers)
        save(out / "实测.json", proof)
    assert len({proof[day]["任务"] for day in SAMPLES}) == 2
    if v02_only:
        return
    with closing(
        sqlite3.connect((work / "qa_audit.sqlite3").as_uri() + "?mode=ro", uri=True)
    ) as db:
        proof["问答工具"] = db.execute(
            "SELECT trace_id,tool,status FROM qa_tool_events WHERE trace_id IN (?,?) ORDER BY event_id",
            tuple(proof[day]["任务"] for day in SAMPLES)
        ).fetchall()
    assert [r[1:] for r in proof["问答工具"]] == [
        ("risk__scenario_compare", "ok")
    ] * 2 + [("case__history_stats", "ok")]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", required=True)
    parser.add_argument("--v02-only", action="store_true", help="只新建两份报告并分别问一次，不追加试算")
    parser.add_argument("work", type=Path)
    parser.add_argument("base")
    args = parser.parse_args()
    work, base = args.work.resolve(), args.base
    assert work.parent == Path("var/checks").resolve() and re.fullmatch(
        "qa_run_v[0-9]+", work.name
    )
    assert (
        re.fullmatch(r"http://127\.0\.0\.1:\d+", base)
        and "case__history_stats" in (work / "gateway.yaml").read_text()
    )
    out = next(
        work / f"第三阶段_v{i}"
        for i in range(1, 100)
        if not (work / f"第三阶段_v{i}").exists()
    )
    out.mkdir()
    files = [
        *Path("riskapp").rglob("*.py"),
        *Path("riskapp/static").rglob("*.*"),
        *Path("skills").glob("*/*/SKILL.md"),
    ]
    save(out / "代码版本.json", {p.as_posix(): digest(p.read_bytes()) for p in files})
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="msedge", headless=True)
        page = browser.new_page(
            viewport={"width": 1536, "height": 960},
            reduced_motion="reduce",
            locale="zh-CN",
        )
        page.set_default_timeout(30000)
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        proof = {"运行环境": [platform.platform(), browser.version], "网页错误": errors}
        try:
            run(page, work, base, out, proof, v02_only=args.v02_only)
            assert not errors, errors
            proof["完成"] = True
        except Exception:
            page.screenshot(path=out / "诊断.png")
            raise
        finally:
            save(out / "实测.json", proof)
            browser.close()


if __name__ == "__main__":
    main()
