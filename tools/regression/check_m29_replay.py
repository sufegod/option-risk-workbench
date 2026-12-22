"""隔离复演开页增量、服务热更新、跨期任务和双格式报告。只读取本机已核验的真实快照。"""
import json
import os
import secrets
import shutil
import subprocess
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

import yaml
from fastapi.testclient import TestClient

from riskapp.agent import executor
from riskapp.market import synchronization as market_sync
from riskapp.integrations.models import storage as model_store
from riskapp.integrations.models import client as models
from riskapp.market import data_source as sync_source
from riskapp.runtime.workbench import tasks as web_tasks
from riskapp.app import app
from riskapp.analysis.cases.index import real_refs
from riskapp.market.coverage import LAST, selected_refs, study_days
from riskapp.agent.executor import CASE, MARKET, REPORT, RISK
from riskapp.market.live_data import live_refs
from riskapp.market.snapshots import load_snapshot
from riskapp.reports.archive import as_markdown
from run_stack import LocalStack
from tools.regression.check_m15_reports import offline_plan
from tools.regression.check_t03 import free_ports

ROOT = Path(__file__).resolve().parents[2]
TOOLS = [MARKET, RISK, CASE, REPORT]


def analyze(client, day):
    print("分析", day, flush=True)
    ref = real_refs()[day]
    choice = {"market": "real", "portfolio": "P02"}
    preview = client.post("/api/desk/preview", json={**choice, "data_id": ref}).raise_for_status().json()
    post = client.post("/api/tasks", json={"provider": "kimi", "data_id": ref, "workbench": choice})
    assert post.status_code == 202, post.text[:200]
    url = "/api/tasks/" + post.json()["trace_id"]
    assert "event: done" in client.get(url + "/events").text
    task = client.get(url).json()
    events = client.get(url + "/timeline").json()
    assert task["status"] == "completed", (task["status"], events[-2:])
    doc = client.get(url + "/report.json").raise_for_status().json()
    md = client.get(url + "/report.md").raise_for_status().content.decode().replace("\r\n", "\n")
    assert doc == task["result"]["report"] and md == as_markdown(doc) and day in md
    grade = doc["alert_level"]
    assert grade == task["result"]["risk"]["alert_level"] == preview["risk"]["alert_level"]
    assert doc["case"]["status"] == preview["case"]["status"]
    frozen = load_snapshot(doc["data_id"])
    assert frozen["as_of"] == day and frozen["workbench"]["base_data_id"] == ref
    assert frozen["workbench"]["portfolio"] == "P02" and doc["workbench"]["portfolio"] == "P02"
    assert "P02" in md
    actual = [e["tool"] for e in events if e["event_type"] == "step" and e["status"] == "ok"]
    assert actual == (TOOLS if grade else [MARKET, RISK, REPORT]), actual
    return url, doc, {"日期": day, "快照": ref, "模拟持仓": "P02", "历史长度": len(frozen["history_ids"]), "等级": grade,
                      "预览与报告一致": True, "双格式与记录一致": True, "工具": actual, "案例": doc["case"]["status"]}


def replay(client, docs):
    before = client.get("/api/samples").raise_for_status()
    assert before.headers["x-market-sync"] == "1"
    assert max(real_refs()) == LAST
    url, old, first = analyze(client, LAST)
    history = [first]
    assert first["等级"] == 2
    post = client.post("/api/market-sync", json={}, headers={"X-Workbench-Action": "sync"})
    assert post.status_code == 200 and post.json()["state"] == "checking"
    for _ in range(200):
        state = client.get("/api/market-sync").json()
        if state["state"] not in {"checking", "syncing", "publishing"}:
            break
        time.sleep(.1)
    assert state["state"] == "updated" and state["added"] == len(docs), state
    assert live_refs() == {day: snap["data_id"] for day, snap in docs.items()}
    research = selected_refs()
    assert len(research) == len(study_days()) == 1188 and max(research) == LAST
    assert set(research) == set(study_days()) and not set(research).intersection(docs)
    assert client.get(url + "/report.json").json() == old
    assert client.get(url + "/report.md").content.decode().replace("\r\n", "\n") == as_markdown(old)
    cases = client.get("/api/desk/cases", params={"start": min(docs)}).raise_for_status().json()
    alerts = [item["as_of"] for item in cases["items"]]
    assert alerts and all(day in docs for day in alerts)
    example = cases["items"][0]
    query = {k: example[k] for k in ("level", "indicator", "direction")}
    query.update(start=example["as_of"], end=example["as_of"])
    matched = client.get("/api/desk/cases", params=query).raise_for_status().json()
    assert matched["total"] == 1 and matched["items"] == [example]
    for day in dict.fromkeys((min(docs), max(docs), alerts[0])):
        history.append(analyze(client, day)[2])
    return {"条件": "临时目录与端口下的真实网关和四项服务。行情重放真实快照，规划和解读为离线受控响应。",
            "发布": state, "新增案例日期": alerts, "旧报告双格式复取一致": True, "任务": history,
            "原研究样本数": len(research), "原研究截止日期": max(research),
            "联合筛选": query, "符合条数": matched["total"]}


def main():
    out = next(p for n in range(1, 10000) if not (p := ROOT / f"var/checks/M29_隔离复演_v{n}.json").exists())
    docs = {day: load_snapshot(ref) for day, ref in live_refs().items()}
    assert docs, "请先在工作台完成一次增量同步"
    days = list(docs)

    async def planned(provider, *, model, reasoning_effort, **kw):
        assert list(kw["required_tools"]) == [t["name"] for t in kw["catalog"]]
        return await offline_plan(provider, **kw)

    async def narrate(*args, **kwargs):
        return SimpleNamespace(text="{}", total_tokens=0, latency_ms=0, model="离线受控输出")

    def document(day, spot):
        assert spot == docs[day]["spot"]
        return {k: v for k, v in docs[day].items() if k != "data_id"}

    env = {k: v for k, v in os.environ.items() if not k.endswith(("_KEY", "_TOKEN", "_PROXY"))
           and not k.startswith(("RISK", "OPENAI_", "GATEWAY_"))}
    ports = free_ports(5)
    assert not set(ports).intersection({8765, 8770, 8771, 8772, 8773, 8774})
    choice = {"model": "fixture", "reasoning_effort": "default"}
    names = {"provider_name": "离线", "model_name": "受控"}
    with TemporaryDirectory() as tmp:
        work = Path(tmp)
        cfg = {"services": {t.split("__")[0]: {"url": f"http://127.0.0.1:{port}/mcp", "timeout": 60}
                            for t, port in zip(TOOLS, ports)}, "allowlist": TOOLS}
        path = work / "gateway.yaml"
        path.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf8")
        (work / "market/index").mkdir(parents=True)
        for index in (ROOT / "var/market/index").glob("mkt-real-*.json"):
            shutil.copyfile(index, work / "market/index" / index.name)
            shutil.copyfile(index.parent.parent / index.name, work / "market" / index.name)
        shutil.copytree(ROOT / "var/study_v5", work / "study_v5")
        env.update(RISKAPP_DATA_DIR=tmp, RISK_DB_PATH=str(work / "tasks.sqlite3"), PYTHONDONTWRITEBYTECODE="1",
                   RISKAPP_MARKET_SYNC="1", OPENAI_AGENTS_DISABLE_TRACING="1", GATEWAY_API_KEY=secrets.token_urlsafe(32),
                   RISK_SERVICE_KEY=secrets.token_urlsafe(32), GATEWAY_URL=f"http://127.0.0.1:{ports[4]}/mcp")
        with (patch.dict(os.environ, env, clear=True),
              patch.object(web_tasks, "provider_status", return_value={"configured": True}),
              patch.object(web_tasks, "resolve_selection", return_value=choice),
              patch.object(models, "resolve_selection", return_value=choice),
              patch.object(models, "selection_names", return_value=names),
              patch.object(model_store, "remember"),
              patch.object(executor, "generate_plan", planned),
              patch.object(executor, "generate_report_text", narrate),
              patch.object(market_sync, "closed_through", return_value=market_sync.date.fromisoformat(days[-1])),
              patch.object(sync_source, "trading_days", return_value=days),
              patch.object(sync_source, "close_prices", return_value={day: docs[day]["spot"] for day in days}),
              patch.object(sync_source, "market_document", side_effect=document),
              LocalStack(path, ports[4], None, log=subprocess.DEVNULL),
              TestClient(app, base_url="http://127.0.0.1") as client):
            result = replay(client, docs)
    with out.open("x", encoding="utf8") as fp:
        json.dump(result, fp, ensure_ascii=False, indent=2)
    print("M29 业务复演通过", out)


if __name__ == "__main__":
    main()
