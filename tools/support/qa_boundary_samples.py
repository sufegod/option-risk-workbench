"""在隔离进程中核对构造的分级边界。仅 --run 调用 D 组原报告所选模型，绝不写入工作台。"""

import argparse
import asyncio
import os
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from unittest.mock import patch

from riskapp.integrations.models import storage as model_store
from riskapp.integrations.models import client as models
from riskapp.qa import orchestrator as report_qa
from riskapp.reports import archive as risk_archive
from riskapp.runtime.records.tracing import TraceStore
from tools.support.report_samples import METRICS, report
from tools.validation.qa_live_rounds import CASES, task_row, timestamp
from tools.validation.qa_retest import (
    FIELDS,
    ROOT,
    SOURCE,
    check,
    check_transaction,
    read_only,
    save,
)


def samples():
    # 纯构造输入与真实报告隔离，名称和假设在记录中标明。
    yield "G1", "全部无法评级", report(METRICS), "今天没有预警，就说明所有指标都没过线、综合为 0 级，对吗？"
    incomplete = report()
    for key in ("alert_level", "valid_indicator_count", "features", "calibration", "missing_indicators"):
        del incomplete[key]
    yield "G2", "归档评级明细缺失", incomplete, "没有看到预警，能确定是全部指标都没达到预警线吗？"
    edge = report()
    edge["features"]["iv_deviation"].update(level=1, percentile=0.90, below_count=450)
    edge.update(alert_level=1, triggers=["iv_deviation"])
    yield "G3", "恰好达到预警起点", edge, "IV 历史偏离刚好到 90% 分位，所以应该仍是 0 级吧？请说明依据。"


async def run(root, live, only):
    trace = CASES["D"][0]
    original = task_row(trace)
    db = TraceStore(root / "tasks.sqlite3")
    with db.connect() as conn:
        conn.execute(f"INSERT INTO tasks({FIELDS}) VALUES({','.join('?' for _ in original)})", original)
    task = db.get_task(trace)
    sel, actual = report_qa._binding(task, report_qa._report(task))
    skill = report_qa._skill("report_qa")
    batch = [s for s in samples() if not only or s[0] == only]
    doc = {
        "case": "G",
        "source": "构造数据，独立提问，直接测试取证、模型与显示校验",
        "version": skill.version,
        "model": sel["model"],
        "reasoning_effort": sel["reasoning_effort"],
        "started": timestamp(),
        "rows": [],
    }
    if live:
        for version in range(1, 1000):
            out = ROOT / "验收" / f"问答实测_构造边界_v{version}.json"
            try:
                out.touch(exist_ok=False)
                break
            except FileExistsError:
                continue
        else:
            raise RuntimeError("无法分配版本号")
        print(out.name, flush=True)
    for code, title, data, question in batch:
        t0 = monotonic()
        payload, facts = report_qa._evidence(data, question, "", [])
        print(code, title, skill.version, list(payload["证据卡"]), flush=True)
        if not live:
            continue
        row = {
            "id": code,
            "title": title,
            "question": question,
            "quote": "",
            "calls": 1,
            "sample_sha256": sha256(risk_archive.canonical(data)).hexdigest(),
        }
        doc["rows"].append(row)
        try:
            reply = await models._complete(
                sel["provider"],
                skill.planning + "\n" + skill.interpretation,
                payload,
                planning=False,
                model=sel["model"],
                reasoning_effort=sel["reasoning_effort"],
            )
            check(
                all(getattr(reply, k) == v for k, v in sel.items())
                and reply.actual_model == (actual or sel["model"])
                and reply.actual_effort in (None, sel["reasoning_effort"]),
                "调用模型或档位不符",
            )
            stats = {}
            answer = report_qa._compose(
                reply.text, facts, payload["证据卡"], payload["答题类型"], stats=stats
            )
            row.update(
                status="answered",
                answer=answer,
                actual_model=reply.actual_model,
                usage={"qa": stats, "total_tokens": reply.total_tokens},
            )
        except models.ModelAccessError as exc:
            row.update(status="failed", error_type=type(exc).__name__)
        row["elapsed_ms"] = round((monotonic() - t0) * 1000)
        print(code, row["status"], row["elapsed_ms"], flush=True)
        save(out, doc)
    if live:
        doc.update(finished=timestamp(), checks={"original_task_unchanged": task_row(trace) == original})
        save(out, doc)
        check(all(doc["checks"].values()), "原任务发生变化")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run", action="store_true")
    parser.add_argument("--only", choices=["G1", "G2", "G3"])
    args = parser.parse_args()
    with (
        TemporaryDirectory(prefix="qa-sample-") as tmp,
        patch.dict(os.environ, RISKAPP_DATA_DIR=str(SOURCE), RISK_DB_PATH=str(Path(tmp) / "tasks.sqlite3")),
        patch.object(model_store, "_recover", check_transaction),
        patch.object(model_store, "save", read_only),
        patch.object(model_store, "reject_key", read_only),
        patch.object(models, "save_models", read_only),
        patch.object(models, "_invalidate_model", read_only),
    ):
        asyncio.run(run(Path(tmp), args.run, args.only))
