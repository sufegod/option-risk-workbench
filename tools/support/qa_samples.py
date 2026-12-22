"""只读归档进行问答核查。指定 --live 才调用原模型，历史复算直接走隔离的 Case 计算函数。"""
import argparse
import asyncio
import json
import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from riskapp.qa.calculations import history as qa_history
from riskapp.qa import orchestrator as report_qa
from riskapp.integrations.mcp.qa_tools import HISTORY
from riskapp.qa.api import QARuntime, Question
from riskapp.reports.archive import data_root

QUESTIONS = [
    "我发现12月18日前后几天都没能计算出RR25 偏斜变化这个指标，这是为什么",
    "为什么这次只有4项指标参评？",
    "我手里那几笔有没有碰上？上回类似的是哪天？",
    "请画出过去10个交易日 RR25 日变化的走势图，并列出哪些交易日的数据缺失。",
    "过去三个交易日的RR25数据是否可用？",
    "这次RR25为什么算不出来？过去一个月出现过多少次类似情况？",
]


def archived():
    path = data_root() / "tasks.sqlite3"
    with sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True) as db:
        db.row_factory = sqlite3.Row
        row = db.execute("""SELECT * FROM tasks WHERE status='completed'
                         AND created_at LIKE '2026-12-22T02:23:19%' LIMIT 1""").fetchone()
        if not row:
            raise ValueError("本机未找到所需的演示报告。")
        task = dict(row)
    for k in ("inputs", "plan", "result"):
        if task[k]:
            task[k] = json.loads(task[k])
    r = task["result"]["report"]
    if (r["as_of"], r["model"], r["source"], r["workbench"]["portfolio"]) != (
            "2026-12-18", "gemini-4-neon", "real", "P05"):
        raise ValueError("演示报告与指定范围不一致。")
    report_qa.validate_task(task)
    return task


async def run(task, question):
    async def compute(tool, *, params, **kwargs):
        assert tool == HISTORY and kwargs["trace_id"] == task["trace_id"]
        return await asyncio.to_thread(qa_history.history_stats, task["result"]["report"], params)

    with TemporaryDirectory() as path, patch("riskapp.integrations.mcp.client.GatewayClient.call_qa", side_effect=compute):
        runtime = QARuntime(Path(path)/"test.sqlite3")
        trace = task["trace_id"]
        body = Question(question=question, request_id=uuid4())
        key = str(body.request_id)
        runtime.store.begin(trace, key, question)
        runtime.running[trace] = key
        await runtime.run(task, body, [])
        row = (await runtime.view(trace, SimpleNamespace(headers={})))["rows"][0]
        return {k: row.get(k) for k in ("question", "status", "answer", "execution", "timeline", "detail")}


async def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--live", action="store_true", required=True)
    parser.add_argument("--samples", type=int, nargs="+", choices=range(1, len(QUESTIONS)+1), required=True)
    parser.add_argument("--version", type=int, required=True)
    opts = parser.parse_args()
    task = archived()
    for idx in opts.samples:
        path = data_root() / "checks" / f"M37_样例{idx}_v{opts.version}.json"
        if path.exists():
            raise FileExistsError(path)
        row = await run(task, QUESTIONS[idx-1])
        with path.open("x", encoding="utf-8") as stream:
            json.dump({"模式": "原报告绑定模型，Case 计算函数直接复算，无生产网关请求", **row},
                      stream, ensure_ascii=False, indent=2)
        e = row["execution"]
        print(idx, e["outcome"], len(e["calls"]), len(e["events"]), row["answer"][:300], row.get("detail"), flush=True)


if __name__ == "__main__":
    asyncio.run(main())
