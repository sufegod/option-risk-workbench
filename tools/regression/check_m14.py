"""在独立任务库联调报告与下载。默认只回放，显式 --live 才提交未记录的用例。"""

import argparse
from hashlib import sha256
import json
from pathlib import Path
import time

from tools.regression.check_m11 import isolated, write
from riskapp.reports.archive import as_markdown
from riskapp.analysis.cases.index import real_refs

GOAL = "请解释偏斜变化来自哪一侧、对模拟持仓有什么影响，并对比历史案例。"
CASES = {
    "deepseek": ("2026-11-30", "P02", "deepseek", GOAL, 2),
    "kimi": ("2026-11-30", "P02", "kimi", GOAL, 2),
    "strong": ("S02", "P02", "deepseek", "", 3),
    "missing": ("2026-11-23", "P05", "kimi", "", 3),
    "real": ("2026-11-27", None, "deepseek", "", 3),
    "normal": ("2022-06-06", None, "deepseek", "", 0),
    "control": ("S01", None, "deepseek", "", 0),
}


def body_for(name):
    day, pid, provider, goal, level = CASES[name]
    body = {"provider": provider, "goal": goal}
    wb = body["workbench"] = {"portfolio": pid, "quantities": None}
    if day.startswith("S"):
        wb.update(market="simulated", scenario=day, strength="strong" if day == "S02" else "standard")
    else:
        body["data_id"] = real_refs()[day]
        wb.update(market="real")
    return body


def validate(folder, http, name, trace):
    path = "/api/tasks/" + trace
    deadline = time.monotonic() + 460
    while time.monotonic() < deadline:
        t = http.get(path).raise_for_status().json()
        if t["status"] not in ("running", "queued"):
            break
        time.sleep(1)
    events = http.get(path + "/timeline").raise_for_status().json()
    write(folder / (name + ".json"), dict(task=t, events=events))
    res = t.get("result") or {}
    print(name, t["status"], str(res.get("error", ""))[:100], flush=True)
    assert t["status"] in ("completed", "partial") and t["report_path"]
    raw = http.get(path + "/report.json").raise_for_status()
    md = http.get(path + "/report.md").raise_for_status()
    doc = raw.json()
    text = md.text.replace("\r\n", "\n")
    day, pid, provider, goal, level = CASES[name]
    legacy = doc["rule_version"] == "50etf-daily-v4"
    if legacy and name == "missing":
        level = None
    sim = day.startswith("S")
    assert res["report"] == doc and res["risk"]["alert_level"] == doc["alert_level"] == level
    assert all(
        doc[k] == res["risk"][k]
        for k in ("features", "source", "data_id", "evidence_ref", "triggers", "portfolio", "quality_flags")
    )
    assert len(doc["features"]) == 5 and doc["analysis"]["skills"] == res["skills"]
    assert bool(doc.get("simulation")) == sim and doc["source"] == ("simulated" if sim else "real")
    assert doc["simulation"]["scenario"] == day if sim else doc["as_of"] == day
    assert bool(doc["portfolio"]["positions"]) == bool(pid)
    reading = doc["reading"]
    assert reading["summary"] == doc["narrative"] and doc["narrative"] in text
    assert text == as_markdown(doc) and text.count("\n## ") == 7 + bool(doc.get("missing_indicators"))
    tools = [e["service"] for e in events if e["event_type"] == "tool" and e["status"] == "ok"]
    assert tools == ["market", "risk"] + (["case"] if level and not sim else []) + ["report"]
    assert all(not sim and x["as_of"] < day for x in doc["case"]["matches"])
    assert ("【模拟市场】" in text) == sim and ("【模拟持仓】" in text) == bool(pid)
    if name in ("deepseek", "kimi"):
        assert all(s in text for s in ("3.67", "0.16", "3.83", "98.48%", "18.10%", "18.00%", "2026-11-13"))
    if name == "strong":
        assert "285,583.50" in text and doc["portfolio"]["status"] == "breach"
    if name == "missing":
        assert "3 级" in text and "降级数据" in text
        if legacy:
            assert "不可评估" in text
        else:
            assert "综合预警为 3 级" in reading["summary"] and doc["valid_indicator_count"] == 4
            assert "上一交易日" in reading["limitations"]["text"]
            assert text.rstrip().endswith(reading["limitations"]["text"].replace("\n", "\n\n"))
    print(name, reading["generation"], reading["model_sections"], t["tokens"], flush=True)
    return dict(
        trace=trace,
        day=day,
        status=t["status"],
        level=level,
        triggers=doc["triggers"],
        case=doc["case"]["status"],
        provider=provider,
        model=t["inputs"]["model"],
        tokens=t["tokens"],
        skills=res["skills"],
        tools=tools,
        report_path=t["report_path"],
        generation=reading["generation"],
        sections=reading["model_sections"],
        json_sha256=sha256(raw.content).hexdigest(),
        md_sha256=sha256(md.content).hexdigest(),
    )


def main(folder, live, names):
    with isolated(folder) as (http, _):
        out = folder / "tasks.json"
        tasks = json.loads(out.read_bytes()) if out.exists() else {}
        from riskapp.app import app
        assert http.get("/openapi.json").json()["info"]["version"] == app.version
        for name in names:
            if name not in tasks and live:
                r = http.post("/api/tasks", json=body_for(name))
                if not r.is_success:
                    print(name, r.status_code, r.text[:190], flush=True)
                tasks[name] = r.raise_for_status().json()["trace_id"]
                write(out, tasks)
        checks = {}
        for name in names:
            checks[name] = validate(folder, http, name, tasks[name])
            write(folder / "result.json", checks)
        if {"deepseek", "kimi"} <= checks.keys():
            a, b = [
                json.loads((folder / (k + ".json")).read_bytes())["task"]["result"]["risk"]
                for k in ("deepseek", "kimi")
            ]
            assert all(a[k] == b[k] for k in ("data_id", "features", "triggers", "alert_level", "portfolio"))


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("folder", type=Path)
    ap.add_argument("--live", action="store_true")
    ap.add_argument("--cases", nargs="+", choices=list(CASES))
    args = ap.parse_args()
    main(args.folder, args.live, args.cases or list(CASES))
