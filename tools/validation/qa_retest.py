"""五问隔离复测。默认只检查原任务和本机配置，显式 --run 才向原模型发送五题。"""
import argparse
import asyncio
import json
import os
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from hashlib import sha256
from itertools import count
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient

from riskapp.integrations.models import storage as model_store
from riskapp.integrations.models import client as models
from riskapp.qa import api as qa_api
from riskapp.qa import orchestrator as report_qa
from riskapp.reports import archive as risk_archive
from riskapp.qa.records.storage import QAStore
from riskapp.runtime.records.tracing import TraceStore

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "var"
TRACE = "web-793176adf9004f9caa7883ce0f5256d3"
URL = "/api/report-qa/" + TRACE
QUESTIONS_SHA256 = "f5a8339089c6d2b114b20a76fc5eeef8a9a1caed7eac804627556594801c7b8e"
FIELDS = "trace_id,inputs,model,plan,status,result,report_path,elapsed_ms,tokens,created_at,updated_at"
SUMMARY = ("status", "answer", "detail", "elapsed_ms", "model", "actual_model", "created_at", "finished_at")


def check(ok, message):
    if not ok:
        raise RuntimeError(message)


def original():
    url = (SOURCE / "tasks.sqlite3").as_uri() + "?mode=ro"
    with closing(sqlite3.connect(url, uri=True)) as db:
        task = db.execute(f"SELECT {FIELDS} FROM tasks WHERE trace_id=?", (TRACE,)).fetchone()
        events = db.execute("SELECT * FROM trace_events WHERE trace_id=? ORDER BY event_id", (TRACE,)).fetchall()
    rows = QAStore(SOURCE / "report_qa.sqlite3").rows(TRACE)
    check(task and len(rows) >= 5, "找不到原报告或原五题。")
    pairs = [[r["question"], r["quote"]] for r in rows[:5]]
    digest = sha256(risk_archive.canonical(pairs)).hexdigest()
    check(digest == QUESTIONS_SHA256, "原五题内容、引用或顺序不匹配，已停止。")
    return task, events, rows


def isolate(work, task_row):
    """临时应用只挂载问答路由，不启动正式服务或执行新的分析任务。"""
    app = FastAPI()
    app.include_router(qa_api.router)
    app.state.traces = store = TraceStore(work / "tasks.sqlite3")
    with store.connect() as db:
        db.execute(f"INSERT INTO tasks({FIELDS}) VALUES({','.join('?' for _ in task_row)})", task_row)
    task = store.get_task(TRACE)
    report_qa.validate_task(task)
    inputs = task["inputs"]
    check((inputs["as_of"], inputs["source"], inputs["workbench"]["portfolio"]) ==
          ("2024-11-01", "real", "P01"), "原报告日期、来源或组合不符。")
    # 仅使用通过归档校验的文件名。把原始字节复制到临时目录后再次走正常校验。
    files = [task["report_path"], f"market/{inputs['data_id']}.json",
             f"assessments/{task['result']['risk']['evidence_ref']}.json"]
    for name in files:
        path = work / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes((SOURCE / name).read_bytes())
    app.state.configuration_lock = asyncio.Lock()
    app.state.workers = set()
    app.state.report_qa = qa_api.QARuntime(work / "report_qa.sqlite3")
    return app, task


def read_only(*args, **kwargs):
    raise models.ModelAccessError("复测进程禁止写回本机模型配置。")


def check_transaction(root):
    if (root / model_store.UNDO).exists():
        read_only()


def reserve():
    for version in count(1):
        path = ROOT / "验收" / f"报告问答_五题复测_v{version}.json"
        try:
            path.touch(exist_ok=False)
            return path
        except FileExistsError:
            continue


def save(path, doc):
    tmp = path.with_suffix(".tmp")
    with tmp.open("x", encoding="utf-8") as stream:
        json.dump(doc, stream, indent=2, ensure_ascii=False, allow_nan=False)
    tmp.replace(path)


def summary(row):
    return {k: row[k] for k in SUMMARY}


def retest(client, app, task, source, run):
    report_qa.validate_task(task)
    i = task["inputs"]
    original_rows = source[2][:5]
    qa = app.state.report_qa
    headers = {"X-QA-Session": qa.open(TRACE)}
    check(client.get(URL, headers=headers).json()["active"] and not qa.store.rows(TRACE), "隔离会话初始化失败。")
    doc = {
        "mode": "live" if run else "dry-run", "started_at": datetime.now(UTC).isoformat(),
        "as_of": i["as_of"], "portfolio": i["workbench"]["portfolio"],
        "questions_sha256": QUESTIONS_SHA256,
        "report_sha256": sha256(risk_archive.canonical(task["result"]["report"])).hexdigest(),
        "account_digest": sha256(i["provider"].encode()).hexdigest()[:12],
        "model": i["model"], "reasoning_effort": i["reasoning_effort"],
        "rows": [], "checks": {},
    }
    print(doc["mode"], i["as_of"], doc["portfolio"], i["model"], i["reasoning_effort"], flush=True)
    complete = models._complete
    calls = []
    pending = None

    async def observed(provider, instructions, payload, *, planning, model, reasoning_effort):
        # 只记录调用次数、档位及供应商回执，不写请求正文、原始草稿、密钥或会话凭据。
        check(pending is not None and not planning and payload.get("问题") == pending["question"]
              and (provider, model, reasoning_effort) == (i["provider"], i["model"], i["reasoning_effort"]),
              "意外的调用或原模型绑定不符。")
        check(not pending["calls"], "同题出现额外调用。")
        receipt = {"model": model, "reasoning_effort": reasoning_effort}
        pending["calls"].append(receipt)
        calls.append(receipt)
        reply = await complete(provider, instructions, payload, planning=planning, model=model,
                               reasoning_effort=reasoning_effort)
        receipt.update(actual_model=reply.actual_model, actual_effort=reply.actual_effort,
                       latency_ms=reply.latency_ms, total_tokens=reply.total_tokens)
        return reply

    out = reserve() if run else None
    if out:
        print(out, flush=True)
        save(out, doc)
    with patch.object(models, "_complete", observed):
        for n, old in enumerate(original_rows if run else [], 1):
            item = {"sequence": n, "question": old["question"], "quote": old["quote"],
                    "original": summary(old), "calls": []}
            doc["rows"].append(item)
            body = {"request_id": str(uuid4()), "question": old["question"], "quote": old["quote"]}
            pending = item
            try:
                response = client.post(URL + "/ask", headers=headers, json=body)
                item["http_status"] = response.status_code
                check(response.status_code == 200, f"第 {n} 题接口返回 HTTP {response.status_code}。")
                rows = qa.store.rows(TRACE)
                check(len(rows) == n and all(rows[-1][k] == v for k, v in body.items()), "本轮保存不一致。")
                item["current"] = summary(rows[-1])
                check(all(rows[-1][k] == v for k, v in response.json()["rows"][-1].items()), "接口与落库内容不符。")
                print(n, rows[-1]["status"], rows[-1]["elapsed_ms"], "ms", rows[-1]["detail"], flush=True)
            finally:
                pending = None
                save(out, doc)

        before = qa.store.rows(TRACE)
        check(client.post(URL + "/end", headers=headers).status_code == 200, "结束会话失败。")
        history = client.get(URL).json()
        denied = client.post(URL + "/ask", headers=headers, json={
            "request_id": str(uuid4()), "question": original_rows[0]["question"]})
        doc["checks"] = {
            "history_read_only": not history["active"] and denied.status_code == 403,
            "history_identical": len(history["rows"]) == len(before) and all(
                all(record[k] == v for k, v in shown.items())
                for record, shown in zip(before, history["rows"])) and qa.store.rows(TRACE) == before,
            "source_unchanged": original() == source,
            "isolated_task_unchanged": app.state.traces.get_task(TRACE) == task,
            "calls_as_expected": len(calls) == len(doc["rows"]) and all(len(x["calls"]) == 1 for x in doc["rows"]),
        }
    doc["finished_at"] = datetime.now(UTC).isoformat()
    if out:
        save(out, doc)
    print("推理次数", len(calls), doc["checks"], flush=True)
    check(all(doc["checks"].values()), "复测一致性核验失败。")
    check(all(x["current"]["status"] == "answered" and x["current"]["answer"].strip() for x in doc["rows"]),
          "部分问题未成功回答，已保留记录。")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--dry-run", action="store_true", help="本地预检，零推理（默认）")
    action.add_argument("--run", action="store_true", help="按顺序向生成原报告的模型实际提问")
    args = parser.parse_args()
    source = original()
    with (
        TemporaryDirectory(prefix="report-qa-") as tmp,
        patch.dict(os.environ, RISKAPP_DATA_DIR=str(SOURCE), RISK_DB_PATH=str(Path(tmp) / "tasks.sqlite3")),
        patch.object(model_store, "_recover", check_transaction),
        patch.object(model_store, "save", read_only),
        patch.object(model_store, "reject_key", read_only),
        patch.object(models, "save_models", read_only),
        patch.object(models, "_invalidate_model", read_only),
    ):
        app, task = isolate(Path(tmp), source[0])
        os.environ["RISKAPP_DATA_DIR"] = tmp
        with TestClient(app, base_url="http://127.0.0.1", headers={"X-Report-QA": "local"}) as client:
            retest(client, app, task, source, args.run)


if __name__ == "__main__":
    main()
