"""启动六个本地进程，实测首演网页和四条业务分支。已写入的任务编号可供续查。"""
import argparse
import hashlib
import importlib.util
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

import httpx
import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from riskapp.market.snapshots import list_snapshots, load_snapshot, save_snapshot
from riskapp.reports.archive import data_root
from riskapp.runtime.records.tracing import TraceStore
from run_stack import LocalStack
from tools.regression.check_t03 import free_ports


def write_json(path, value):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def get(http, path):
    response = http.get(path)
    response.raise_for_status()
    return response


def check_source_text(source, narrative, header):
    if source == "real":
        assert "真实市场" in header and "真实市场" in narrative, (header, narrative)
        # 真实市场报告仍可说明模拟持仓，冲突判据仅针对行情、证据、样本及来源。
        conflict = re.search(
            r"模拟(?:的)?(?:市场|证据|行情|样本|场景)"
            r"|(?:市场来源|数据来源|证据来源|来源标记)(?:\s*[为是：:=]\s*)?模拟"
            r"|simulated\s+(?:market|data|evidence|sample)", narrative, re.I)
        assert conflict is None, narrative
    else:
        assert "模拟市场" in narrative and "模拟场景" in header and "真实市场" not in narrative, (header, narrative)


def read_outcome(http, store, folder, name, trace, ref, expected):
    url = "/api/tasks/" + trace
    end = time.monotonic() + 240
    while time.monotonic() < end:
        task = get(http, url).json()
        if task["status"] in {"completed", "failed", "partial"}:
            break
        time.sleep(1)
    else:
        raise TimeoutError(f"{name} 未到达终态，已保留 {trace}")
    events = get(http, url + "/timeline").json()
    assert task == store.get_task(trace) and events == store.events(trace)
    assert all(e["trace_id"] == trace for e in events)
    assert [e["event_id"] for e in events] == sorted({e["event_id"] for e in events})
    detail_file = name + "_task.json"
    write_json(folder / detail_file, {"task": task, "events": events})
    assert task["status"] == expected[0], (name, task["status"], task["result"].get("error"))
    risk = task["result"]["risk"]
    assert risk["rule_version"] == "50etf-daily-v4"
    assert task["result"]["case"]["status"] == expected[2] and risk["alert_level"] == expected[1]
    assert (task["inputs"]["data_id"], risk["data_id"]) == (ref, ref)
    history = get(http, "/api/tasks?limit=500").json()
    assert any(item["trace_id"] == trace and item["report_path"] == task["report_path"] for item in history)
    snapshot = get(http, "/api/snapshots/" + ref).json()
    assert snapshot == load_snapshot(ref)
    report_json, markdown = [get(http, url + "/report." + kind) for kind in ("json", "md")]
    report = report_json.json()
    assert report == task["result"]["report"]
    assert (report["trace_id"], report["data_id"], report["as_of"], report["source"]) == (
        trace, ref, snapshot["as_of"], snapshot["source"])
    for key in ("alert_level", "features", "triggers", "evidence_ref", "rule_version", "portfolio"):
        assert report[key] == risk[key]
    assert report["case"] == task["result"]["case"] and report["narrative"].strip()
    concentration = risk["features"]["concentration"]
    if name == "real":
        assert risk["triggers"] == ["rr25_change"] and concentration["coverage"]["valid_standard"] > 0
        assert snapshot["quality"]["missing_counts"]["open_interest"] == len(snapshot["rows"])
        assert set(concentration["location"]["peaks"]) == {"gamma", "vega"}
        assert risk["portfolio"]["scenario_pnl"] is None
    json_path = data_root() / task["report_path"]
    assert json_path.read_bytes() == report_json.content and json_path.with_suffix(".md").read_bytes() == markdown.content
    md = markdown.content.decode("utf-8").replace("\r\n", "\n")
    assert all(text in md for text in (trace, ref, report["evidence_ref"], report["model"]))
    header = md.splitlines()[2]
    assert report["narrative"] in md
    check_source_text(report["source"], report["narrative"], header)
    meta=report["analysis"]
    assert meta["provider"] == task["inputs"]["provider"] and meta["requested_model"] == task["inputs"]["model"]
    assert meta["reasoning_effort"]==task["inputs"]["reasoning_effort"] and meta["tokens"] == task["tokens"]
    assert all(c["model"]==meta["requested_model"] and c["reasoning_effort"]==meta["reasoning_effort"]
               for c in meta["model_calls"])
    assert all(item["text"] in md for item in meta["highlights"])
    assert meta["highlights"]==task["result"]["highlights"] and len(risk["features"])==5
    if name=="browser":
        assert not task["inputs"]["goal"]
        if snapshot.get("simulation"):
            assert meta["intent"] == "模拟市场与持仓联动测试" and "portfolio" in meta["skills"]
            assert report["simulation"] == risk["simulation"] and report["simulation"]["check"]["passed"]
        else:
            assert meta["intent"] == "默认综合分析"
    if name=="real":
        assert "RR25" in report["narrative"] and "rr25_change" in risk["triggers"]
    assert ("真实市场" if report["source"] == "real" else "模拟场景") in header
    assert ("不可评估" if risk["alert_level"] is None else str(risk["alert_level"]) + " 级") in header
    assert task["elapsed_ms"] > 0 and task["tokens"] > 0
    tools = [{k:e[k] for k in ("service","tool","status","event_id","data_id","summary")} for e in events if e["event_type"] == "tool"]
    assert [r["service"] for r in tools] == (["market","risk","report"] if not risk["alert_level"] else
                                             ["market","risk","case","report"])
    assert [r["service"] for r in tools if r["status"] != "ok"] == (["case"] if name == "case_down" else [])
    resume = get(http, url + "/events?after=" + str(events[-2]["event_id"])).text
    assert resume.count("event: trace") == 1 and "event: done" in resume
    return {"trace_id": trace, "data_id": ref, "source": report["source"], "as_of": report["as_of"],
            "status": task["status"], "provider": task["model"], "model": report["model"], "elapsed_ms": task["elapsed_ms"],
            "tokens": task["tokens"], "level": risk["alert_level"], "triggers": risk["triggers"],
            "case_status": report["case"]["status"], "case_count": len(report["case"]["matches"]),
            "intent":meta["intent"],"effort":meta["reasoning_effort"],"calls":meta["model_calls"],
            "highlight_keys":[h["skill"] for h in meta["highlights"]],"reasons":meta["skill_reasons"],
            "skills": task["result"]["skills"], "plan_tools": [r["tool"] for r in task["plan"]],
            "rule_version": risk["rule_version"], "quality": risk["quality_flags"], "tools": tools,
            "events_count": len(events), "last_frame": resume, "report_path": task["report_path"],
            "json_sha256": sha(report_json.content), "md_sha256": sha(markdown.content), "markdown_header": header,
            "source_checked_narrative": report["narrative"],
            "snapshot_sha256": ref.rsplit("-", 1)[-1], "snapshot_rows": len(snapshot["rows"]),
            "concentration_coverage": concentration["coverage"], "assessment_ref": risk["evidence_ref"],
            "detail": detail_file}


def run(folder):
    folder.mkdir(exist_ok=True, parents=True)
    result_path = folder / "result.json"
    result = json.loads(result_path.read_bytes()) if result_path.exists() else {"tasks": {}, "outcomes": {}}
    qa = os.getenv("QA_PYTHON") or (sys.executable if importlib.util.find_spec("playwright") else
                                   str(Path(os.environ.get("TEMP", ".")) / "option-risk-qa/Scripts/python.exe"))
    browser_script = ROOT / "tools/browser/check_t07_browser.py"
    if not Path(qa).is_file():
        raise SystemExit("请用 QA_PYTHON 指定已安装 Playwright 的 Python 解释器。")
    if result.get("samples") and not load_snapshot(result["samples"]["browser"]).get("simulation"):
        # 保留旧版已提交证据的只读回放入口。
        refs = json.loads((data_root() / "scenarios_v4.json").read_bytes())
    else:
        from riskapp.simulation.snapshot import SimulationInput, make_snapshot
        refs = {k: save_snapshot(make_snapshot(SimulationInput(**spec))) for k, spec in {
            "left": dict(scenario="S02", strength="strong", portfolio="P02"),
            "concentrated": dict(scenario="S06", portfolio="P06"),
            "missing": dict(scenario="S09", portfolio="P01"),
        }.items()}
    samples = {"browser": refs["left"], "no_match": refs["concentrated"], "missing": refs["missing"],
               "real": list_snapshots(as_of="2026-11-27", source="real")[-1]["data_id"], "case_down": refs["left"]}
    expected = {"browser": ("completed", 3, "matched"), "no_match": ("completed", 3, "no_match"),
                "missing": ("partial", None, "unevaluable"), "real": ("completed", 3, "matched"),
                "case_down": ("partial", 3, "unavailable")}
    if "samples" in result:
        assert result["samples"] == samples, "输入快照已变化，请另选新证据目录"
    result.update(samples=samples, db=str(folder / "tasks.sqlite3"), run_status="running")
    config = yaml.safe_load((ROOT / "config/gateway.yaml").read_text(encoding="utf-8"))
    ports = free_ports(6)
    for service, port in zip(config["services"].values(), ports):
        service["url"] = f"http://127.0.0.1:{port}/mcp"
    cfg = folder / "gateway.yaml"
    cfg.write_text(yaml.safe_dump(config), encoding="utf-8")
    store = TraceStore(result["db"])
    browser_file = folder / "browser.json"
    base = f"http://127.0.0.1:{ports[5]}"
    with (folder / "stack.log").open("a", encoding="utf-8") as log, LocalStack(
            cfg, ports[4], ports[5], db_path=store.path, log=log) as stack, httpx.Client(
            base_url=base, timeout=40, trust_env=False) as http:
        launches = result.setdefault("launches", [])
        if not launches and "processes" in result:
            launches.append({"processes": result["processes"], "submitted": [*result["tasks"], "browser"]})
        result["processes"] = {k:v.pid for k,v in stack.children.items()}
        launches.append({"processes": result["processes"], "submitted": []})
        assert set(result["processes"]) == {"market","risk","case","report","gateway","web"}
        assert len(set(result["processes"].values())) == 6
        result["online"] = http.post("/api/gateway/refresh").raise_for_status().json()
        assert all(s["status"] == "online" for s in result["online"]["services"].values())
        result["models"] = get(http, "/api/models").json()
        write_json(result_path, result)

        def submit(name):
            if name in result["tasks"]:
                return
            provider = "kimi" if name == "missing" else "deepseek"
            goals = {"missing":"请重点分析模拟持仓的风险。","real":"请分析波动率曲面及模拟持仓的风险。"}
            body = {"data_id": samples[name], "provider": provider,"goal": goals.get(name,"")}
            response = http.post("/api/tasks", json=body).raise_for_status()
            assert response.status_code == 202
            result["tasks"][name] = response.json()["trace_id"]
            launches[-1]["submitted"].append(name)
            write_json(result_path, result)
            print(name, result["tasks"][name], flush=True)

        def collect(name):
            result["outcomes"][name] = read_outcome(http, store, folder, name, result["tasks"][name],
                                                   samples[name], expected[name])
            write_json(result_path, result)
            print(name, "verified", result["outcomes"][name]["status"], flush=True)

        browser = None
        with (folder / "browser_driver.log").open("a", encoding="utf-8") as browser_log:
            if not browser_file.is_file():
                browser = subprocess.Popen([qa, str(browser_script), "submit", base, samples["browser"], str(folder)],
                                           stdout=browser_log, stderr=subprocess.STDOUT, cwd=ROOT)
                launches[-1]["submitted"].append("browser")
            try:
                for name in ("no_match", "missing", "real"):
                    submit(name)
                for name in ("no_match", "missing", "real"):
                    collect(name)
                if browser:
                    result["browser_exit"] = browser.wait(timeout=250)
                proof = json.loads(browser_file.read_bytes())
                result["tasks"]["browser"] = proof["trace_id"]
                write_json(result_path, result)
                collect("browser")
                assert proof["post_status"] == 202 and proof["history_lookup"]["data_id"] == samples["browser"]
                assert {f["type"] for f in proof["frames"]} >= {"done", "trace"} and not proof["page_errors"]
                if browser:
                    assert result["browser_exit"] == 0
                inspect = subprocess.run([qa, str(browser_script), "inspect-real", base, result["tasks"]["real"],
                                          str(folder)], stdout=browser_log, stderr=subprocess.STDOUT, timeout=65)
                assert inspect.returncode == 0, "核对真实报告页面失败，见 browser_driver.log"
                result["real_browser"] = json.loads((folder / "real_browser.json").read_bytes())
                assert result["real_browser"]["narrative"] == result["outcomes"]["real"]["source_checked_narrative"]
            finally:
                if browser and browser.poll() is None:
                    browser.wait(timeout=250)
        case = stack.children["case"]
        case.terminate()
        case.wait(timeout=15)
        result["case_stop"] = {"pid": case.pid, "returncode": case.returncode,
                               "others_alive": [n for n,p in stack.children.items() if p.poll() is None]}
        assert set(result["case_stop"]["others_alive"]) == {"market","risk","report","gateway","web"}
        submit("case_down")
        collect("case_down")
        assert result["outcomes"]["case_down"]["triggers"] == result["outcomes"]["browser"]["triggers"]
    result["all_children_stopped"] = all(p.poll() is not None for p in stack.children.values())
    assert result["all_children_stopped"]
    result["run_status"] = "passed"
    write_json(result_path, result)
    print(result_path, flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=data_root() / "checks" / ("t07-" + datetime.now().strftime("%Y%m%d-%H%M%S")))
    run(parser.parse_args().output.resolve())
