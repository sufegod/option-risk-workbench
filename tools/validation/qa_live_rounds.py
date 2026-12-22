"""隔离复测原四组报告问答和两组边界问题。仅 --run 发出请求，保留可见答案和诊断计数。"""

import argparse
import asyncio
import json
import os
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient

from riskapp.integrations.models import storage as model_store
from riskapp.integrations.models import client as models
from riskapp.qa import api as qa_api
from riskapp.qa.records import validation as qa_claims
from riskapp.qa import orchestrator as report_qa
from riskapp.reports import archive as risk_archive
from riskapp.qa.records.storage import QAStore
from riskapp.runtime.records.tracing import TraceStore
from tools.validation.qa_retest import (
    FIELDS,
    ROOT,
    SOURCE,
    check,
    check_transaction,
    read_only,
    save,
)

CASES = {
    "A": ("web-793176adf9004f9caa7883ce0f5256d3", "2024-11-01", [0, 1, 2, 3, 4]),
    "B": ("web-e30fa2f2ad924e4aae8841b554e5f17b", "2024-01-23", [1, 2, 3, 4, 5, 6]),
    "C": ("web-d3c5dfde7b0349ad9f9580d7147600cf", "2026-11-30", []),
    "D": ("web-b77694fade0a419db687926d1182c3c0", "2025-11-03", []),
    "E": ("web-117a94a152154a1c904ba8b99585d75f", "2025-11-28", []),
    "F": ("web-d3c5dfde7b0349ad9f9580d7147600cf", "2026-11-30", []),
}
NEW = [
    "今天的预警主要由哪项指标触发？分位怎么来的，为什么没到最高级？分母是500吗？",
    "那这次变化主要是哪一边推动的？请用前后两个交易日的数据解释。",
    "明年1月两笔空头应该都受益了吧？哪一笔能判断，哪一笔不能？",
    "只看认购 10012949，既然有当日 IV，为什么不能直接判断它当天是受益还是承压？请用两句话解释。",
]
PARTIAL = [
    "今天为什么没报警？是因为数据都缺了，还是指标没到预警线？",
    "所以今天 5 项指标全都参加了评级，只是都没过线，对吗？",
    "具体哪一项没能参评，为什么？这会让整份报告都无法评级吗？",
]
COUNTEREXAMPLES = [
    "只看合约 10011433 和 10012949，这两笔今天是不是都因 IV 变化而受益了？",
    "只看合约 10011433 和 10012949，这两笔今天是不是都因 IV 变化而承压了？",
    "明年1月两笔空头是不是都承压了？",
]


def task_row(trace):
    with closing(sqlite3.connect((SOURCE / "tasks.sqlite3").as_uri() + "?mode=ro", uri=True)) as db:
        return db.execute(f"SELECT {FIELDS} FROM tasks WHERE trace_id=?", (trace,)).fetchone()


def timestamp():
    return datetime.now(UTC).isoformat()


def run(case, root, live, retry_version=None, resume_version=None):
    trace, date, indexes = CASES[case]
    original = task_row(trace)
    source = QAStore(SOURCE / "report_qa.sqlite3")
    before = source.rows(trace)
    if case == "D":
        # v2 仅是 D1 的换卡试验，按原始五问及原顺序重放。
        baseline = json.loads((ROOT / "验收/问答实测_20251103_v1.json").read_text(encoding="utf8"))
        questions = [(r["question"], r["quote"]) for r in baseline["rows"]]
    elif indexes:
        questions = [(before[n]["question"], before[n]["quote"]) for n in indexes]
    else:
        selected = {"C": NEW, "E": PARTIAL, "F": COUNTEREXAMPLES}[case]
        questions = [(q, "") for q in selected]
    app = FastAPI()
    app.include_router(qa_api.router)
    app.state.traces = store = TraceStore(root / "tasks.sqlite3")
    with store.connect() as db:
        db.execute(f"INSERT INTO tasks({FIELDS}) VALUES({','.join('?' for _ in original)})", original)
    task = store.get_task(trace)
    report_qa.validate_task(task)
    sel = task["inputs"]
    portfolio = sel["workbench"].get("portfolio")
    check(
        (sel["as_of"], sel["source"], portfolio) == (date, "real", None if case == "E" else "P01"),
        "报告不匹配",
    )
    report = task["result"]["report"]
    if case == "E":
        check(
            report["alert_level"] == 0
            and report["valid_indicator_count"] == 4
            and len(report["features"]) == 5
            and report["features"]["rr25_change"]["level"] is None,
            "部分参评场景不匹配",
        )
    files = [
        task["report_path"],
        f"market/{sel['data_id']}.json",
        f"assessments/{task['result']['risk']['evidence_ref']}.json",
    ]
    for name in files:
        dest = root / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes((SOURCE / name).read_bytes())
    os.environ["RISKAPP_DATA_DIR"] = str(root)
    report_qa.validate_task(task)
    app.state.configuration_lock = asyncio.Lock()
    app.state.workers = set()
    app.state.report_qa = qa = qa_api.QARuntime(root / "report_qa.sqlite3")
    path = "/api/report-qa/" + trace
    headers = {"X-QA-Session": qa.open(trace), "X-Report-QA": "local"}
    doc = {
        "case": case,
        "date": date,
        "portfolio": portfolio,
        "model": sel["model"],
        "reasoning_effort": sel["reasoning_effort"],
        "version": report_qa._skill("report_qa").version,
        "report_sha256": sha256(risk_archive.canonical(report)).hexdigest(),
        "questions_sha256": sha256(risk_archive.canonical(questions)).hexdigest(),
        "started": timestamp(),
        "rows": [],
    }
    identity = ("report_sha256", "questions_sha256", "case", "model", "reasoning_effort", "portfolio")
    if case == "D":
        check(len(questions) == 5 and all(doc[k] == baseline[k] for k in identity), "D 组与原始实测不一致")
    print(case, date, doc["model"], doc["reasoning_effort"], len(questions), flush=True)
    prefix = []
    stem = "问答实测_" + date.replace("-", "") + ("_F" if case == "F" else "")
    if retry_version or resume_version:
        prior_file = ROOT / "验收" / f"{stem}_v{retry_version or resume_version}.json"
        prior = json.loads(prior_file.read_text(encoding="utf8"))
        check(all(doc[k] == prior[k] for k in (*identity, "version")), "补测来源与当前问题或报告不一致")
        prefix = prior["rows"]
        if resume_version:
            first_failed = next((i for i, r in enumerate(prefix) if r["status"] == "failed"), None)
            check(
                first_failed is not None
                and [(r["question"], r["quote"]) for r in prefix] == questions[: len(prefix)]
                and all(r["status"] == "answered" for r in prefix[:first_failed]),
                "续测记录不完整或顺序不符",
            )
            # 在临时会话中只还原已成功的前文。新版结果包含完整序列，注明复用的条数。
            prefix = prefix[:first_failed]
            doc.update(resume_of=prior_file.name, reused=len(prefix), rows=prefix.copy())
            questions = questions[len(prefix) :]
        else:
            check(prefix and prefix[-1]["status"] == "failed", "只补测末题未成功的会话")
            doc["retry_of"] = prior_file.name
            questions = [(prefix[-1]["question"], prefix[-1]["quote"])]
    if not live:
        return
    for version in range(1, 1000):
        out = ROOT / "验收" / f"{stem}_v{version}.json"
        try:
            out.touch(exist_ok=False)
            break
        except FileExistsError:
            continue
    else:
        raise RuntimeError("无法分配版本号")
    print(out.name, flush=True)
    complete = models._complete

    async def observed(provider, instructions, payload, *, planning, model, reasoning_effort):
        check(
            not item["calls"]
            and not planning
            and payload["问题"] == item["question"]
            and (provider, model, reasoning_effort)
            == (sel["provider"], sel["model"], sel["reasoning_effort"]),
            "模型、档位或调用次数异常",
        )
        item["calls"] += 1
        try:
            reply = await complete(
                provider,
                instructions,
                payload,
                planning=planning,
                model=model,
                reasoning_effort=reasoning_effort,
            )
        except Exception as exc:
            item["error_type"] = type(exc).__name__
            item["provider_status"] = getattr(exc, "status_code", None)
            item["error_class"] = next(
                (
                    s
                    for s in (
                        "请求超时",
                        "连接中断",
                        "空内容",
                        "被截断",
                        "无法按对话接口解析",
                        "用量格式不兼容",
                        "实际型号已发生变化",
                        "包含敏感内容",
                    )
                    if s in str(exc)
                ),
                "其他服务异常",
            )
            raise
        item["actual_model"] = reply.actual_model
        item["latency_ms"] = reply.latency_ms
        # 只记录哪些证据被使用及核对结果，不落盘模型草稿。
        cards = payload["证据卡"]
        notes = []
        for block in qa_claims._items(reply.text):
            if not isinstance(block, dict) or not isinstance(block.get("t"), str):
                notes.append("格式不明")
                continue
            key = block.get("id")
            if key == "说明":
                notes.append("说明含数值" if list(qa_claims._amounts(block["t"])) else "说明")
            elif isinstance(key, str) and key in cards:
                notes.append(key if not qa_claims._mismatch(block, cards[key]) else key + "核对不符")
            else:
                notes.append("未知编号")
        item["segments"] = notes
        return reply

    with (
        TestClient(app, base_url="http://127.0.0.1", headers=headers) as client,
        patch.object(models, "_complete", observed),
    ):
        check(client.get(path).json()["active"] and not qa.store.rows(trace), "隔离会话初始化失败")
        for prior_row in prefix:
            request_id = str(uuid4())
            check(
                qa.store.begin(trace, request_id, prior_row["question"], prior_row["quote"]), "复制问题失败"
            )
            check(
                qa.store.finish(trace, request_id, answer=prior_row["answer"], detail=prior_row["detail"]),
                "复制前文失败",
            )
        save(out, doc)
        for n, (question, quote) in enumerate(questions, 1 + len(doc["rows"])):
            item = {
                "id": prefix[-1]["id"] if retry_version else case + str(n),
                "question": question,
                "quote": quote,
                "calls": 0,
            }
            doc["rows"].append(item)
            response = client.post(
                path + "/ask", json={"request_id": str(uuid4()), "question": question, "quote": quote}
            )
            item["http"] = response.status_code
            if response.status_code != 200:
                item.update(status="failed", detail=response.json().get("detail", "接口不可用"))
                save(out, doc)
                break
            row = qa.store.rows(trace)[-1]
            check(
                row["question"] == question and row["answer"] == response.json()["rows"][-1]["answer"],
                "返回和落库不一致",
            )
            item.update({k: row[k] for k in ("answer", "status", "detail", "elapsed_ms", "usage")})
            save(out, doc)
            print(
                item["id"],
                row["status"],
                row["elapsed_ms"],
                (row["usage"] or {}).get("qa"),
                row["detail"],
                flush=True,
            )
        check(client.post(path + "/end").status_code == 200, "无法结束隔离会话")
        visible = client.get(path).json()
        doc["checks"] = {
            "history_read_only": not visible["active"],
            "original_qa_unchanged": before == source.rows(trace),
            "original_task_unchanged": task_row(trace) == original,
            "files_equal": all((SOURCE / name).read_bytes() == (root / name).read_bytes() for name in files),
            "answers_equal": [x["answer"] for x in visible["rows"]]
            == [x.get("answer", "") for x in (prefix if retry_version else []) + doc["rows"]],
        }
        doc["finished"] = timestamp()
        save(out, doc)
        print(doc["checks"], flush=True)
        check(all(doc["checks"].values()), "请检查实测一致性")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("case", choices=CASES)
    parser.add_argument("--run", action="store_true")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--retry-version", type=int, help="补测指定记录的最后一个失败问题")
    mode.add_argument("--resume-version", type=int, help="重放成功前文，从失败题继续到组末")
    args = parser.parse_args()
    with (
        TemporaryDirectory(prefix="qa-live-") as tmp,
        patch.dict(os.environ, RISKAPP_DATA_DIR=str(SOURCE), RISK_DB_PATH=str(Path(tmp) / "tasks.sqlite3")),
        patch.object(model_store, "_recover", check_transaction),
        patch.object(model_store, "save", read_only),
        patch.object(model_store, "reject_key", read_only),
        patch.object(models, "save_models", read_only),
        patch.object(models, "_invalidate_model", read_only),
    ):
        run(args.case, Path(tmp), args.run, args.retry_version, args.resume_version)
