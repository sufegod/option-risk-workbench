"""问答工具仅能读取正在处理的提问所绑定的正式快照。"""
import json
import os
import sqlite3
from contextlib import closing
from datetime import date
from pathlib import Path
from types import SimpleNamespace

from riskapp.market import snapshots as market
from riskapp.reports import archive as risk_archive

_EVIDENCE_ERROR = "当前报告与原任务、快照或量化证据无法核对，已暂停提问。"


def _report(task):
    """使用由任务编号推导的归档路径，拒绝调用方指定的其他文件。"""
    try:
        inputs, result = task["inputs"], task["result"]
        report, risk = result["report"], result["risk"]
        path = risk_archive.report_directory(task["trace_id"]) / "report.json"
        if (task["status"] not in ("completed", "partial") or not task["trace_id"]
                or task["report_path"] != path.relative_to(risk_archive.data_root()).as_posix()
                or path.read_bytes() != risk_archive.canonical(report)
                or not inputs["data_id"] or inputs["data_id"] != result["data_id"]
                or inputs["source"] not in ("real", "simulated") or result["case"] != report["case"]):
            raise ValueError
        snapshot = market.load_snapshot(inputs["data_id"])
        if (any(snapshot.get(k) != inputs.get(k) for k in ("data_id", "as_of", "source", "workbench", "simulation"))
                or report.get("workbench") != inputs.get("workbench")):
            raise ValueError
        sim = inputs.get("simulation") or {}
        if any((report.get("simulation") or {}).get(k) != sim.get(k)
               for k in ("version", "scenario", "strength", "portfolio", "quantities")):
            raise ValueError
        request = SimpleNamespace(trace_id=task["trace_id"], data_id=inputs["data_id"],
                                  source=inputs["source"], as_of=date.fromisoformat(inputs["as_of"]))
        record = risk_archive.assessment_for(request, risk)
        for key in ("history_days", "history_events", "history_ids"):
            record.pop(key, None)
        record["evidence_ref"] = risk["evidence_ref"]
        if (risk_archive.canonical(risk) != risk_archive.canonical(record)
                or any(report[k] != value for k, value in record.items())):
            raise ValueError
        return report
    except Exception:  # noqa: BLE001 隔离上游错误，避免把内部路径或凭据显示给用户
        raise ValueError(_EVIDENCE_ERROR) from None


def load_qa_report(trace_id: str, request_id: str, data_id: str) -> dict:
    db = Path(os.getenv("RISK_DB_PATH", "var/tasks.sqlite3")).resolve()
    try:
        with closing(sqlite3.connect(db.with_name("report_qa.sqlite3").as_uri() + "?mode=ro", uri=True)) as qa:
            if not qa.execute("""SELECT 1 FROM qa_messages WHERE trace_id=? AND request_id=?
                                 AND status='pending'""", (trace_id, request_id)).fetchone():
                raise ValueError
        with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as tasks:
            tasks.row_factory = sqlite3.Row
            task = dict(tasks.execute("""SELECT trace_id,inputs,status,result,report_path,model
                                         FROM tasks WHERE trace_id=?""", (trace_id,)).fetchone())
        for field in ("inputs", "result"):
            task[field] = json.loads(task[field])
            if task[field]["data_id"] != data_id:
                raise ValueError
        return _report(task)
    except (OSError, sqlite3.Error, ValueError, KeyError, TypeError):
        raise ValueError("问答请求与原任务或快照无法核对。") from None
