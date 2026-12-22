"""用内存网关、固定规划和解读响应复演 Agent 执行流程，校对实际调用和任务记录。"""
import json
from types import SimpleNamespace

from riskapp.agent.executor import CASE, MARKET, REPORT, RISK, ExecutionError, execute_task
from riskapp.integrations.mcp.types import GatewayError, GatewayResult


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
