"""同一模拟快照四个目标，验证不同专业解读下五项指标、持仓与情景损益的一致性。"""
import hashlib
import json
import time
from datetime import datetime
from pathlib import Path

import httpx
import yaml

from riskapp.reports.archive import canonical, data_root
from run_stack import LocalStack
from tools.regression.check_t03 import free_ports


def run():
    folder = data_root() / "checks" / ("m-focus-" + datetime.now().strftime("%Y%m%d-%H%M%S"))
    folder.mkdir(parents=True)
    config = yaml.safe_load(Path("config/gateway.yaml").read_text(encoding="utf8"))
    ports = free_ports(6)
    for item, port in zip(config["services"].values(), ports):
        item["url"] = f"http://127.0.0.1:{port}/mcp"
    cfg = folder / "gateway.yaml"
    cfg.write_text(yaml.safe_dump(config), encoding="utf8")
    ref = json.loads((data_root() / "scenarios_v4.json").read_bytes())["normal"]
    requests = [
        ("   ", "deepseek", "deepseek-flash", "none", []),
        ("请分析今天的波动率曲面，尤其是偏斜与期限结构。", "deepseek", "deepseek-flash", "low", ["surface"]),
        ("请重点解释模拟组合的 Gamma 和 Vega 敞口及情景损益。", "kimi", "kimi-k3.1-pro", "low", ["portfolio"]),
        ("请联合分析波动率曲面和模拟持仓风险。", "deepseek", "deepseek-v4-pro", "high", ["surface", "portfolio"]),
    ]
    report = {"sample":ref, "tasks":{}, "checks":[], "status":"running"}

    def persist():
        (folder / "result.json").write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding="utf8")
    print(folder, flush=True)
    with (folder / "stack.log").open("w", encoding="utf8") as log, LocalStack(
        cfg, ports[4], ports[5], db_path=folder/"tasks.sqlite3", log=log
    ), httpx.Client(base_url=f"http://127.0.0.1:{ports[5]}", trust_env=False, timeout=30) as h:
        report["skills"] = h.get("/api/skills").raise_for_status().json()
        report["tools"] = [r["name"] for r in h.get("/api/gateway/tools").raise_for_status().json()]
        for goal, provider, model, effort, expected in requests:
            task = h.post("/api/tasks", json={"data_id":ref,"goal":goal,"provider":provider,
                                               "model":model,"reasoning_effort":effort}).raise_for_status().json()
            report["tasks"][task["trace_id"]] = [goal,provider,model,effort,expected]
            persist()
        limit = time.monotonic()+570
        for tid, (goal,provider,model,effort,expected) in report["tasks"].items():
            url = "/api/tasks/" + tid
            while True:
                task = h.get(url).raise_for_status().json()
                if task["status"] not in ("queued","running"):
                    break
                if time.monotonic()>limit:
                    raise TimeoutError(tid)
                time.sleep(1)
            result = task["result"]
            assert task["status"]=="completed", (tid, result.get("error"))
            risk = result["risk"]
            events = h.get(url+"/timeline").raise_for_status().json()
            doc = h.get(url+"/report.json").raise_for_status().json()
            md = h.get(url+"/report.md").raise_for_status().content.decode().replace("\r\n","\n")
            observed = [v["skill"] for v in result["highlights"]]
            analysis=doc["analysis"]
            entry={"trace_id":tid,"goal":goal.strip(),"intent":result["intent"],"model":model,"effort":effort,
                   "highlights":observed,"skills":result["skills"],"reasons":result["skill_reasons"],
                   "level":risk["alert_level"], "case":result["case"]["status"],
                   "tools":[e["tool"] for e in events if e["event_type"]=="tool"],
                   "features_hash":hashlib.sha256(canonical(risk["features"])).hexdigest(),
                   "portfolio_hash":hashlib.sha256(canonical(risk["portfolio"])).hexdigest(),
                   "model_calls":analysis["model_calls"],"archived":task["report_path"]}
            report["checks"].append(entry)
            persist()
            print(tid,entry["intent"],observed,entry["features_hash"][:12],entry["portfolio_hash"][:12],flush=True)
            assert observed==expected and len(risk["features"])==5 and risk["alert_level"]==0
            assert [v["stage"] for v in analysis["model_calls"]]==(["意图识别"] if goal.strip() else [])+["规划","报告解读"]
            assert all(v["model"]==model and v["reasoning_effort"]==effort for v in analysis["model_calls"])
            assert doc==result["report"] and doc["data_id"]==ref and doc["features"]==risk["features"]
            assert doc["portfolio"]==risk["portfolio"] and doc["portfolio"]
            assert doc["model"]==analysis["requested_model"]==model
            assert analysis["provider"]==provider and analysis["reasoning_effort"]==effort
            assert all(c["provider"]==provider and c["actual_model"] in md for c in analysis["model_calls"])
            assert all(v["text"] in md for v in result["highlights"]) and effort in md and model in md
            assert entry["tools"]==["market__get_iv_surface","risk__assess_market","report__save_report"]
        assert len({v["features_hash"] for v in report["checks"]})==1
        assert len({v["portfolio_hash"] for v in report["checks"]})==1
    report["status"]="passed"
    persist()


if __name__=="__main__":
    run()
