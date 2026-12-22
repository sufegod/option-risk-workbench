"""用固定的规划及工具响应验证 Agent 的执行轨迹；本项验收不接云端与业务服务。"""

import asyncio
import json
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from riskapp.agent.executor import CASE, MARKET, REPORT, RISK
from riskapp.runtime.records.tracing import TraceStore
from tools.support.agent_fakes import FixedGateway, scenario


async def main():
    with TemporaryDirectory() as tmp:
        store = TraceStore(Path(tmp) / "events.sqlite3")
        results = [
            await scenario(store, "normal", gateway=FixedGateway(0)),
            await scenario(store, "alert"),
            await scenario(store, "missing", gateway=FixedGateway(None)),
            await scenario(store, "no-match", gateway=FixedGateway(case="empty")),
            await scenario(store, "unavailable", gateway=FixedGateway(case="offline")),
            await scenario(store, "single", mode="surface"),
            await scenario(store, "bad-plan", change=lambda s: s.reverse()),
            await scenario(store, "cross-task", gateway=FixedGateway(mismatch={"trace_id":"other-task"})),
            await scenario(store, "deny", gateway=FixedGateway(case="denied")),
        ]
        for item in results:
            print(json.dumps(item, ensure_ascii=False))
        expected = [("completed","no_alert"),("completed","matched"),("partial","unevaluable"),
                    ("completed","no_match"),("partial","unavailable"),("completed","not_requested"),
                    ("failed","not_requested"),("failed","not_requested"),("failed","denied")]
        assert [(r["status"], r["case"]) for r in results] == expected
        assert all(c["trace_id"] == r["trace_id"] for r in results for c in r["calls"])
        assert all(c["data_id"] == "fixed-snapshot-001" for r in results for c in r["calls"])
        assert not results[6]["calls"] and not results[7]["reported"] and not results[8]["reported"]
        assert results[0]["reported"] and results[2]["reported"] and results[4]["reported"]
        assert [c["tool"] for c in results[1]["calls"]] == [MARKET, RISK, CASE, REPORT]
        assert all(CASE not in [c["tool"] for c in results[i]["calls"]] for i in (0, 2, 5))
        assert results[5]["skills"] == ["surface"] and results[1]["skills"] == ["comprehensive","report","case_review"]
        # 每条负例保留原始提案、实际输入与写入 SQLite 后再读出的结果。
        additions = [
            await scenario(store, "portfolio", mode="portfolio", data_id="portfolio-input"),
            await scenario(store, "report", mode="report", data_id="report-input"),
            await scenario(store, "read-lock", data_id=None),
            await scenario(store, "auto-surface", mode="auto", auto_target="surface"),
            await scenario(store, "one", gateway=FixedGateway(1)),
        ]
        assert additions[0]["plan"] == [MARKET,RISK] and additions[0]["calls"][1]["arguments"]["mode"]=="portfolio"
        assert additions[1]["plan"] == [MARKET,RISK,REPORT] and additions[1]["reported"]
        assert additions[2]["calls"][0]["data_id"] is None
        assert all(c["data_id"]=="market-snapshot-t06-read-lock" for c in additions[2]["calls"][1:])
        assert additions[3]["skills"] == ["surface"] and additions[4]["case"] == "matched"
        for name, patch in (("bad-id",{"data_id":"elsewhere"}), ("bad-date",{"as_of":"2026-11-12"}),
                            ("bad-source",{"source":"real"}), ("bad-tool",{"tool":MARKET})):
            item = await scenario(store,name,gateway=FixedGateway(mismatch=patch))
            assert item["status"] == "failed" and not item["reported"]
            additions.append(item)
        for name, mode, change in [
                ("omit-case","comprehensive",lambda s:s.pop(2)),
                ("always-case","comprehensive",lambda s:s[2].update(run_if="always")),
                ("single-case","surface",lambda s:s.append({"tool":CASE,"arguments":{},"run_if":"on_alert"})),
                ("single-report","portfolio",lambda s:s.append({"tool":REPORT,"arguments":{},"run_if":"always"})),
                ("unknown","comprehensive",lambda s:s[0].update(tool="market__bogus")),
                ("inject","comprehensive",lambda s:s[0]["arguments"].update(data_id="alien"))]:
            item=await scenario(store,name,mode=mode,change=change)
            assert item["status"]=="failed" and not item["calls"]
            additions.append(item)
        item=await scenario(store,"risk-conflict",gateway=FixedGateway(risk_override={"alert_level":3}))
        assert item["status"]=="failed" and not item["reported"]
        additions.append(item)
        for field, wrong in {"trace_id":"other", "data_id":"other", "source":"real","as_of":"2025-01-01",
                             "alert_level":0,"triggers":["other"]}.items():
            item=await scenario(store,"archive-"+field,gateway=FixedGateway(report_override={field:wrong}))
            assert item["status"]=="failed" and field in item["error"] and not item["reported"]
            additions.append(item)
        for name, tool, failures, status, count in [
                ("retry-read",MARKET,1,"completed",2),("stop-read",MARKET,3,"failed",2),
                ("stop-write",REPORT,2,"failed",1)]:
            item=await scenario(store,name,gateway=FixedGateway(timeout_tool=tool,timeout_count=failures))
            assert item["status"]==status and sum(c["tool"]==tool for c in item["calls"])==count
            additions.append(item)
        item=await scenario(store,"narrator",narrative="本次正式预警等级为3级。")
        assert item["calls"][-1]["arguments"]["narrative"]=="固定模拟工具响应。"
        assert len(item["narrator_inputs"])==1 and "portfolio" not in item["narrator_inputs"][0]
        additions.append(item)
        for item in additions:
            print(json.dumps(item,ensure_ascii=False))
        print(f"T06 核验通过：{len(results)+len(additions)} 组固定工具路径及失败边界符合预期。")


if __name__ == "__main__":
    asyncio.run(main())
