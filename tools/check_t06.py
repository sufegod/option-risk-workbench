"""用固定的规划及工具响应验证 Agent 的执行轨迹；本项验收不接云端与业务服务。"""

import asyncio
import json
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from riskapp.executor import CASE, MARKET, REPORT, RISK, ExecutionError, execute_task
from riskapp.gateway_types import GatewayError, GatewayResult
from riskapp.tracing import TraceStore


class FixedGateway:
    def __init__(self, level=2, *, case="matched", omit_case=False, mismatch=None,
                 risk_override=None, report_override=None, timeout_tool=None, timeout_count=0):
        self.level, self.case, self.omit_case, self.mismatch = level, case, omit_case, mismatch
        self.risk_override, self.report_override = risk_override or {}, report_override or {}
        self.timeout_tool, self.timeout_count = timeout_tool, timeout_count
        self.calls = []

    async def list_tools(self):
        names = [MARKET, RISK, REPORT] if self.omit_case else [MARKET, RISK, CASE, REPORT]
        return [{"name": name, "description": name} for name in names]

    async def call(self, req):
        self.calls.append(req.model_dump(mode="json"))
        if self.timeout_tool == req.tool and self.timeout_count > 0:
            self.timeout_count -= 1
            raise GatewayError("下游服务不可用（连接超时）")
        missing = self.level is None
        fields = req.model_dump(exclude={"arguments"})
        fields.update(data_id=req.data_id or f"market-snapshot-{req.trace_id}", summary="固定模拟工具响应。")
        payload = {}
        if req.tool == RISK:
            fields.update(alert_level=self.level, quality_flags=["insufficient_history"] if missing else [])
            payload = {"source": req.source, "as_of": req.as_of.isoformat(), "alert_level": self.level,
                       "triggers": ["RR25"] if self.level else [], "features": {"rr25": .02},
                       "portfolio": {"source": "simulated"}}
            payload.update(self.risk_override)
            if self.mismatch:
                fields.update(self.mismatch)
        elif req.tool == CASE:
            if self.case == "offline":
                raise GatewayError("下游服务不可用（ConnectionError）")
            if self.case == "denied":
                raise GatewayError("工具不在白名单")
            payload = {"matches": [{"as_of": "2025-12-10"}] if self.case == "matched" else []}
        elif req.tool == REPORT:
            risk = req.arguments["risk"]
            report = {**risk, "trace_id": req.trace_id, "data_id": req.data_id, "source": req.source,
                      "as_of": req.as_of.isoformat(), "alert_level": risk["alert_level"],
                      "triggers": risk["triggers"], "case": req.arguments["case"],
                      "analysis":req.arguments["analysis"], "narrative":req.arguments["narrative"]}
            report.update(self.report_override)
            payload = {"report": report, "report_path": f"var/reports/{req.trace_id}.json"}
            fields["alert_level"] = risk["alert_level"]
        return GatewayResult(**fields, payload=payload)


def fixed_planner(change=None):
    async def plan(provider, *, goal, catalog, skills, required_tools):
        steps = []
        for item in catalog:
            name = item["name"]
            args = {"mode": item["inputSchema"]["properties"]["mode"]["enum"][0]} if name == RISK else {}
            steps.append({"tool": name, "arguments": args, "run_if": "on_alert" if name == CASE else "always"})
        if change:
            change(steps)
        return SimpleNamespace(text=json.dumps({"steps": steps}), total_tokens=15, model="fixture")
    return plan


async def fixed_narrator(provider, *, evidence):
    return SimpleNamespace(text="根据本次模拟输入整理说明。", total_tokens=5)


async def scenario(store, name, *, gateway=None, mode="comprehensive", change=None,
                   data_id="fixed-snapshot-001", narrative=None, auto_target=None):
    gateway = gateway or FixedGateway()
    tid = "t06-" + name
    raw_plans, narrator_inputs = [], []

    async def record_plan(*args, **kwargs):
        reply = await fixed_planner(change)(*args, **kwargs)
        raw_plans.append(json.loads(reply.text))
        return reply

    async def record_narrator(provider, *, evidence):
        narrator_inputs.append(evidence)
        if narrative is not None:
            return SimpleNamespace(text=narrative, total_tokens=5)
        return await fixed_narrator(provider, evidence=evidence)

    async def select(provider, *, goal, descriptions):
        assert auto_target in descriptions
        return SimpleNamespace(text=json.dumps({"mode":auto_target}), total_tokens=2)
    try:
        await execute_task(trace_id=tid, as_of="2026-11-13", source="simulated", data_id=data_id,
                           provider="fixture", goal="核验模拟任务", mode=mode, gateway=gateway, store=store,
                           planner=record_plan, narrator=record_narrator, selector=select)
    except ExecutionError:
        pass
    task = store.get_task(tid)
    events = store.events(tid)
    result = task["result"]
    return {"trace_id": tid, "status": task["status"], "skills": result["skills"], "input": task["inputs"],
            "plan": [s["tool"] for s in task["plan"] or []],
            "proposed": raw_plans, "calls": gateway.calls, "narrator_inputs": narrator_inputs,
            "level": (result["risk"] or {}).get("alert_level"), "case": result["case"]["status"],
            "reported": result["report"] is not None, "error": result.get("error"),
            "events": [[e["event_type"], e["status"], e["tool"], e["summary"]] for e in events]}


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
