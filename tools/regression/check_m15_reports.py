"""使用本地真实快照回放 M15 归档。计划和模型响应受控，四个业务工具执行真实计算。"""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import patch

from riskapp.integrations.mcp import business_tools as tools
from riskapp.analysis.cases.index import real_refs
from riskapp.runtime.workbench.inputs import Selection, freeze
from riskapp.agent.executor import CASE, MARKET, REPORT, RISK, execute_task
from riskapp.market.snapshots import load_snapshot
from riskapp.reports.archive import as_markdown, data_root
from riskapp.runtime.records.tracing import TraceStore
from tools.support.agent_fakes import fixed_planner


class LocalBusiness:
    def __init__(self):
        self.handlers = {
            MARKET: tools.get_iv_surface,
            RISK: tools.assess_market,
            CASE: tools.search_cases,
            REPORT: tools.save_report,
        }
        self.calls = []

    async def list_tools(self):
        return [{"name": name} for name in self.handlers]

    async def call(self, req):
        self.calls.append(req.tool)
        return self.handlers[req.tool](req)


async def offline_plan(provider, **kwargs):
    reply = await fixed_planner()(provider, **kwargs)
    return SimpleNamespace(text=reply.text, total_tokens=0, latency_ms=0, model="离线固定计划")


async def offline_reading(provider, *, evidence):
    assert evidence["格式"] == "reading-v1"
    # 故意提供错误全称结论，验证本地校验能拒绝，且不影响定级或文末说明。
    note = {"summary": "五项指标全部正常。"} if evidence.get("不参与评级") else {}
    return SimpleNamespace(text=json.dumps(note), total_tokens=0, latency_ms=0, model="离线受控输出")


async def replay(folder, day, count, level):
    base = load_snapshot(real_refs()[day])
    # 工作台冻结输入只写到本轮核查目录，原始市场库始终只读。
    with patch("riskapp.market.snapshots._storage", return_value=folder / "market"):
        ref, choice = freeze(base, Selection())
        frozen = load_snapshot(ref)
    gateway = LocalBusiness()
    with (
        patch(
            "riskapp.integrations.mcp.business_tools.load_snapshot", lambda key: frozen if key == ref else load_snapshot(key)
        ),
        patch("riskapp.reports.archive.data_root", return_value=folder),
    ):
        task = await execute_task(
            trace_id="m15-report-" + day,
            as_of=day,
            data_id=ref,
            workbench=choice,
            source="real",
            provider="离线验证",
            gateway=gateway,
            store=TraceStore(folder / "tasks.sqlite3"),
            planner=offline_plan,
            narrator=offline_reading,
        )
    path = folder / task["report_path"]
    doc = json.loads(path.read_bytes())
    text = path.with_suffix(".md").read_text(encoding="utf-8")
    assert task["status"] == "completed" and doc == task["result"]["report"]
    assert (doc["valid_indicator_count"], doc["alert_level"]) == (count, level)
    assert doc["missing_indicators"] == task["result"]["risk"]["missing_indicators"]
    assert gateway.calls == [MARKET, RISK] + ([CASE] if level else []) + [REPORT]
    assert text == as_markdown(doc) and "五项指标全部正常" not in text
    assert text.count("## 八、数据完整性与分析局限") == int(count < 5)
    if count < 5:
        note = doc["reading"]["limitations"]["text"]
        assert text.rstrip().endswith(note.replace("\n", "\n\n"))
        assert all(m["reason"] in note for m in doc["missing_indicators"])
    if day == "2025-11-28":
        assert "0.375" in note and "0.369" in note and "有效指标均未达到关注线" in text
    if day == "2026-11-23":
        assert "上一交易日" in note and "当日 RR25 水平可计算" in note
        assert "综合预警为 3 级" in text and "截面集中度" in text
    return {
        "day": day,
        "valid": count,
        "level": level,
        "case": doc["case"]["status"],
        "tools": gateway.calls,
        "path": task["report_path"],
    }


async def main():
    root = data_root() / "checks"
    folder = next(
        root / f"m15-reports-v{i}" for i in range(1, 1000) if not (root / f"m15-reports-v{i}").exists()
    )
    folder.mkdir(parents=True)
    print(folder, flush=True)
    rows = []
    for sample in [("2025-11-28", 4, 0), ("2026-11-23", 4, 3), ("2024-09-30", 3, 3), ("2026-11-30", 5, 2)]:
        rows.append(await replay(folder, *sample))
        print(rows[-1], flush=True)
    (folder / "result.json").write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")


if __name__ == "__main__":
    asyncio.run(main())
