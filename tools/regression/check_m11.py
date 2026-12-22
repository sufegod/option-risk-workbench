"""用隔离任务库验证统一工作台。--live 仅提交缺少记录的用例，默认只回放。"""
import argparse
from contextlib import contextmanager
from hashlib import sha256
import json
from pathlib import Path
import time
from urllib.parse import unquote

import httpx
import yaml

from riskapp.analysis.cases.index import real_refs
from riskapp.market.snapshots import load_snapshot
from riskapp.reports.archive import as_markdown
from run_stack import LocalStack
from tools.regression.check_t03 import free_ports

ROOT = Path(__file__).resolve().parents[2]


def write(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, allow_nan=False, indent=2), encoding="utf-8")


@contextmanager
def isolated(folder):
    folder.mkdir(exist_ok=True, parents=True)
    ports = free_ports(6)
    cfg = yaml.safe_load((ROOT / "config/gateway.yaml").read_bytes())
    for service, port in zip(cfg["services"].values(), ports):
        service["url"] = f"http://127.0.0.1:{port}/mcp"
    gateway = folder / "gateway.yaml"
    gateway.write_text(yaml.safe_dump(cfg), encoding="utf8")
    with (folder / "stack.log").open("a", encoding="utf8") as log, LocalStack(
            gateway, ports[4], ports[5], db_path=folder/"tasks.sqlite3", log=log) as stack, httpx.Client(
            base_url=f"http://127.0.0.1:{ports[5]}", timeout=75, trust_env=False) as http:
        yield http, stack


CASES = {
    "strong": ("2026-11-30", "P02", "S02", "strong", "分析曲面、Greeks 集中、模拟持仓影响和历史案例。", 2),
    "normal": ("2022-06-06", "P02", "S02", "strong", "", 0),
    "missing": ("2026-11-23", "P05", "S04", "medium", "分析期限结构与模拟持仓风险。", None),
    "real": ("2026-11-27", None, None, "standard", "", 3),
}


def validate(folder, http, name, trace, day, selected, grade):
    path = "/api/tasks/" + trace
    end = time.monotonic()+320
    while time.monotonic() < end:
        task = http.get(path).raise_for_status().json()
        if task["status"] not in ("running","queued"):
            break
        time.sleep(1)
    events = http.get(path + "/timeline").raise_for_status().json()
    write(folder / (name+".json"), {"task":task, "events":events})
    result = task["result"]
    print(name, trace, task["status"], result.get("error",""), flush=True)
    assert task["status"] in ("completed","partial") and task["report_path"]
    raw = http.get(path + "/report.json").raise_for_status()
    md = http.get(path + "/report.md").raise_for_status()
    report = raw.json()
    narrative = md.text.replace("\r\n","\n")
    risk = result["risk"]
    stored = task["inputs"]
    frozen = load_snapshot(stored["data_id"])
    choice = frozen["workbench"]
    assert frozen["as_of"] == day and choice == stored["workbench"] == report["workbench"]
    assert all(choice[k] == v for k,v in selected.items())
    assert choice["base_data_id"] == real_refs()[day] != stored["data_id"]
    assert frozen["rows"] == load_snapshot(choice["base_data_id"])["rows"]
    assert result["report"] == report and report["data_id"] == stored["data_id"]
    assert as_markdown(report) == narrative and report["narrative"] in narrative
    assert risk["alert_level"] == grade and len(risk["features"]) == 5
    assert all(risk[k] == report[k] for k in ("features","triggers","quality_flags","alert_level",
                                               "evidence_ref","workbench","scenario","portfolio"))
    tools = [(e["service"],e["status"]) for e in events if e["event_type"]=="tool"]
    expected = ["market","risk"]+(["case"] if grade else [])+["report"]
    assert tools == [(tool,"ok") for tool in expected]
    assert all(r["as_of"]<day and r["data_id"].startswith("mkt-real-") for r in report["case"]["matches"])
    assert report["portfolio"]["scenario_pnl"] is None
    assert report["analysis"]["skills"] == result["skills"]
    assert ("case_review" in result["skills"]) == bool(grade)
    scene = risk.get("scenario")
    assert bool(scene) == bool(selected["scenario"])
    assert bool(report["portfolio"]["positions"]) == bool(selected["portfolio"])
    headers = [unquote(r.headers["content-disposition"]) for r in (raw,md)]
    for test, tag in ((choice["portfolio"],"【模拟持仓】"),(scene,"【模拟叠加】"),(grade is None,"【降级数据】")):
        if test:
            assert tag in narrative and all(tag in h for h in headers)
    if scene:
        assert scene["source"] == "simulated" and scene["branch_id"] in narrative
        assert scene["base_data_id"] == choice["base_data_id"]
    if name=="normal":
        assert scene["alert_level"]>0 and report["case"]["status"]=="no_alert"
    return {"trace": trace, "status": task["status"],"day":day,"base":choice["base_data_id"],
            "input":stored["data_id"],"workbench":choice,"grade":grade,"triggers":risk["triggers"],
            "scenario_grade":scene and scene["alert_level"],"scenario_triggers":scene and scene["triggers"],
            "position":risk["portfolio"]["status"],"skills":result["skill_reasons"],"tools":tools,
            "case":report["case"]["status"],"report_path":task["report_path"],"downloads":headers,
            "provider":stored["provider"],"model":stored["model"],"tokens":task["tokens"],
            "json_sha256":sha256(raw.content).hexdigest(),"md_sha256":sha256(md.content).hexdigest()}


def main(folder, live):
    with isolated(folder) as (http, stack):
        out = folder / "tasks.json"
        tasks = json.loads(out.read_bytes()) if out.exists() else {}
        meta = {"processes":{k:p.pid for k,p in stack.children.items()},"checks":{}}
        specs = {}
        assert http.get("/openapi.json").json()["info"]["version"] == "0.4.0"
        assert len(http.get("/api/gateway/tools").raise_for_status().json()) == 4
        assert len(http.get("/api/skills").raise_for_status().json()) == 6
        for name, (day, pid, sid, strength, goal, grade) in CASES.items():
            selected = {"portfolio":pid,"scenario":sid,"strength":strength,"quantities":None}
            specs[name] = day, selected, grade
            if name not in tasks and live:
                body = {"provider":"kimi" if name=="missing" else "deepseek","goal":goal,
                        "data_id":real_refs()[day], "workbench":selected}
                response = http.post("/api/tasks", json=body).raise_for_status()
                tasks[name] = response.json()["trace_id"]
                write(out,tasks)
        assert tasks.keys() == specs.keys()
        failures = []
        for name,trace in tasks.items():
            try:
                meta["checks"][name] = validate(folder,http,name,trace,*specs[name])
                write(folder / "result.json",meta)
            except Exception as exc:
                import traceback
                traceback.print_exc()
                failures.append((name,type(exc).__name__))
        assert not failures,failures
        meta["passed"] = True
        write(folder / "result.json",meta)


if __name__=="__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder",type=Path)
    parser.add_argument("--live",action="store_true")
    args = parser.parse_args()
    main(args.folder.resolve(),args.live)
