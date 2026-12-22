"""复跑当前版本的 Kimi 规划、技能选择与解释；业务工具在此项仍为固定响应。"""

import asyncio
import hashlib
import json
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from riskapp.agent.executor import CASE, MARKET, execute_task
from riskapp.integrations.mcp.types import GatewayError
from riskapp.integrations.models.client import generate_plan, generate_report_text, select_mode
from riskapp.runtime.records.tracing import TraceStore
from tools.support.agent_fakes import FixedGateway, scenario


class BrokenResult(FixedGateway):
    def __init__(self, tool, invalid_ref=None):
        super().__init__()
        self.tool, self.invalid_ref = tool, invalid_ref

    async def call(self, req):
        if req.tool == self.tool:
            if self.tool == CASE:
                self.calls.append(req.model_dump(mode="json"))
                raise GatewayError("案例计算返回内部业务错误")
            reply = await super().call(req)
            return {**reply.model_dump(mode="json"), "data_id": self.invalid_ref}
        return await super().call(req)


async def main():
    with TemporaryDirectory() as folder:
        store = TraceStore(Path(folder) / "trace.sqlite3")
        for tool, invalid, name in [(CASE,None,"case-failed"), (MARKET,None,"market-null"),
                                    (MARKET,"   ","market-blank")]:
            run = await scenario(store, name, gateway=BrokenResult(tool, invalid), data_id=None)
            assert run["status"] == "failed" and not run["reported"]
            if tool == CASE:
                assert run["case"] == "failed" and run["calls"][-1]["tool"] == CASE
            else:
                assert run["calls"][0]["data_id"] is None and len(run["calls"]) == 1
                assert "data_id" in run["error"]
            print(json.dumps(run, ensure_ascii=False))

        gw = FixedGateway()
        recorded = {}

        async def record_selector(p, **params):
            reply = await select_mode(p, **params)
            recorded["selected"] = reply.model_dump()
            return reply

        async def record_planner(p, **params):
            reply = await generate_plan(p, **params)
            recorded["planner"] = reply.model_dump()
            return reply

        async def record_narrator(p, **params):
            recorded["narrator_input"] = params["evidence"]
            reply = await generate_report_text(p, **params)
            recorded["narrator"] = reply.model_dump()
            return reply

        trace_id = "t06-v3-kimi-current"
        row = await execute_task(trace_id=trace_id, as_of="2026-11-13", source="simulated",
                                 data_id="fixed-snapshot-001", provider="kimi",
                                 goal="请综合分析50ETF期权的市场风险、持仓模拟和历史案例并生成中文报告。",
                                 mode="auto", gateway=gw, store=store, selector=record_selector,
                                 planner=record_planner, narrator=record_narrator)
        assert row["status"] == "completed" and row["result"]["mode"] == "comprehensive"
        assert [s["tool"] for s in row["plan"]] == [c["tool"] for c in gw.calls]
        assert row["result"]["report"]["alert_level"] == 2 and row["result"]["case"]["status"] == "matched"
        hashes = {p.relative_to(ROOT).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
                  for p in [ROOT/"riskapp/agent/executor.py", *sorted((ROOT/"skills").glob("*/*/SKILL.md"))]}
        print(json.dumps({"baseline_sha256":hashes,"cloud":recorded,"task":row,
                          "events":store.events(trace_id),"calls":gw.calls}, ensure_ascii=False))


if __name__ == "__main__":
    asyncio.run(main())
