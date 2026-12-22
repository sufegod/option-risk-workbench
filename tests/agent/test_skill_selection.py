"""六项技能的选择、委托与报告。使用可控模型响应和网关，无真实计费。"""
import json
import os
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from riskapp.integrations.mcp.business_tools import search_cases
from riskapp.integrations.mcp.contracts import ToolRequest
from riskapp.agent.executor import CASE, MARKET, REPORT, RISK, ExecutionError, execute_task
from riskapp.reports.archive import similar_cases, store_assessment
from riskapp.agent.skill_loader import NAMES
from riskapp.runtime.records.tracing import TraceStore
from tools.support.agent_fakes import FixedGateway, fixed_planner, fixed_narrator, scenario


def fixture(sid="S02", pid="P02", level=2):
    choice = {"base_data_id": "base", "scenario": sid, "portfolio": pid, "version": "desk-v1",
              "strength": "strong" if sid == "S02" else "standard", "quantities": None}
    features = {key: {"level": 0, "percentile": .4, "value": .01} for key in (
        "iv_deviation", "rr25_change", "term_spread", "curvature", "concentration")}
    features["rr25_change"] = {"level": level, "value": -.02, "direction": "put_wing",
                                "percentile": .96 if level else None if level is None else .34}
    port = {"source": "simulated", "name": "虚值认沽空头集中", "id": pid, "status": "方向不利",
            "delta": 3, "gamma": -8, "vega": -6, "mapped_count": 6, "active_count": 6,
            "reasons": ["模拟持仓存在净负 Vega。"], "limitation": "真实 Vega 单位未确认。"}
    sc = None
    if sid:
        sc = {"name": "冲击", "source": "simulated", "base_data_id": "base", "branch_id": "scenario-fixture",
              "strength": choice["strength"], "id": sid, "features": deepcopy(features), "alert_level": 3,
              "triggers": ["concentration" if sid == "S06" else "rr25_change"]}
        sc["features"][sc["triggers"][0]].update(level=3, percentile=1.)
    return choice, {"features": features, "portfolio": port, "workbench": deepcopy(choice), "scenario": sc,
                    "triggers": ["rr25_change"] if level else []}


class DeskGateway(FixedGateway):
    def __init__(self, risk, level=2, *, tamper=False, **kw):
        super().__init__(level, risk_override=risk, **kw)
        self.tamper = tamper

    async def call(self, req):
        result = await super().call(req)
        if req.tool == CASE and self.case == "matched":
            result.payload["matches"] = [{"as_of": "2026-10-26", "level": 1, "percentile": .93,
                                          "indicator": "rr25_change", "direction": "put_wing"}]
        if req.tool == REPORT:
            doc = result.payload["report"]
            doc.update(deepcopy(req.arguments["risk"]), analysis=deepcopy(req.arguments["analysis"]))
            if self.tamper:
                doc["analysis"]["skills"] = []
        return result


class SkillTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.store = TraceStore(Path(tmp)/"history.sqlite3")

    async def run_case(self, trace, choice, gateway, goal="", targets=()):
        async def reply(_provider, **options):
            return SimpleNamespace(text=json.dumps({"skills": list(targets)})
                                   if "descriptions" in options else "依据当日观测判断。",
                                   model="deepseek-flash", total_tokens=11)

        async def plan(provider, **options):
            options.pop("model")
            options.pop("reasoning_effort")
            return await fixed_planner()(provider, **options)

        return await execute_task(trace_id=trace, goal=goal, workbench=choice, data_id="frozen", source="real",
                                  as_of="2026-11-30", provider="deepseek", model="deepseek-flash",
                                  store=self.store, gateway=gateway, selector=reply, planner=plan, narrator=reply)

    async def test_six_skills_single_plan_and_event_comparison(self):
        choice, risk = fixture()
        gateway = DeskGateway(risk)
        out = await self.run_case("all", choice, gateway, "对照市场敏感度分布与我的组合", ["greeks","portfolio"])
        result = out["result"]
        self.assertEqual(set(result["skills"]), set(NAMES))
        self.assertEqual(len(result["skills"]), 6)
        self.assertIn("已导入", result["skill_reasons"]["portfolio"])
        self.assertIn("用户分析目标", result["skill_reasons"]["portfolio"])
        self.assertIn("正式市场预警", result["skill_reasons"]["case_review"])
        self.assertEqual([c["tool"] for c in gateway.calls], [MARKET, RISK, CASE, REPORT])
        self.assertEqual(gateway.calls[1]["arguments"], {"mode":"comprehensive"})
        self.assertEqual(result["highlights"], result["report"]["analysis"]["highlights"])
        texts = {h["skill"]: h["text"] for h in result["highlights"]}
        self.assertIn("冻结 Greeks", texts["greeks"])
        self.assertIn("净 Delta", texts["portfolio"])
        self.assertIn("【模拟叠加】", texts["surface"])
        self.assertIn("2026-10-26", texts["case_review"])
        self.assertIn("高出 3 个百分点", texts["case_review"])
        self.assertEqual(sum(e["event_type"]=="focus" and e["status"]=="ok"
                             for e in self.store.events("all")), 4)

    async def test_overlay_never_triggers_case(self):
        for level in (0, None):
            choice, risk = fixture("S06", None, level)
            gateway = DeskGateway(risk, level)
            task = await self.run_case("empty-"+str(level), choice, gateway, "和历史案例比较", ["case_review"])
            result = task["result"]
            self.assertEqual(result["risk"]["scenario"]["alert_level"], 3)
            self.assertEqual([c["tool"] for c in gateway.calls], [MARKET,RISK,REPORT])
            self.assertIn("greeks",result["skills"])
            self.assertNotIn("portfolio",result["skills"])
            self.assertIn("跳过自动回溯", str(result["highlights"]))
            self.assertEqual(result["case"]["status"], "no_alert" if level == 0 else "unevaluable")

    async def test_missing_case_service_and_no_match_are_distinct(self):
        choice, risk = fixture(None, None)
        for case, options, expected in (("no_match", {"case":"empty"}, "未发现同指标"),
                                         ("offline", {"case":"offline"}, "服务不可用"),
                                         ("omitted", {"omit_case":True}, "服务不可用")):
            task = await self.run_case(case, choice, DeskGateway(risk, **options))
            self.assertIn(expected, str(task["result"]["highlights"]))
            self.assertEqual(task["result"]["risk"]["alert_level"], 2)

    async def test_configuration_boundaries(self):
        for key, value in (("source", "real"), ("strength","light"), ("base_data_id","alien"),
                           ("id","S03"), ("branch_id","")):
            choice, risk = fixture()
            risk["scenario"][key] = value
            with self.assertRaisesRegex(ExecutionError,"模拟情景"):
                await self.run_case(key, choice, DeskGateway(risk))
        choice, risk = fixture()
        risk["portfolio"]["id"]="P03"
        with self.assertRaisesRegex(ExecutionError, "持仓"):
            await self.run_case("mismatched-book",choice,DeskGateway(risk))
        choice, risk = fixture()
        with self.assertRaisesRegex(ExecutionError, "analysis"):
            await self.run_case("mismatched-report",choice,DeskGateway(risk,tamper=True))
        for wrong in ("alien", "frozen"):
            choice, risk = fixture()
            risk["workbench"]["base_data_id"] = wrong
            if wrong == "frozen":
                choice["base_data_id"] = risk["scenario"]["base_data_id"] = wrong
            with self.assertRaisesRegex(ExecutionError, "基准输入"):
                await self.run_case(wrong, choice, DeskGateway(risk))

    async def test_individual_skills_and_auto(self):
        for name in NAMES:
            row = await scenario(self.store, "auto-"+name, mode="auto", auto_target=name)
            self.assertEqual(row["status"], "completed", row["error"])
            self.assertIn(name, row["skills"])
            self.assertEqual(row["reported"], name in ("comprehensive", "report"))

    async def test_old_simulation_and_report_must_retain_evidence(self):
        sim = dict(scenario="S02", strength="strong", portfolio="P02", custom=False,
                   portfolio_name="模拟持仓", degraded=False, label="模拟测试")
        book = dict(source="simulated", status="normal", reasons=[], positions=[],
                    main_contributors=[], scenario_pnl=0, limitation=None)
        class BadReport(FixedGateway):
            async def call(self, req):
                result = await super().call(req)
                if req.tool == REPORT and key:
                    doc = result.payload["report"]
                    if remove:
                        doc.pop(key)
                    else:
                        doc[key] = None
                return result
        for mode in ("comprehensive", "report"):
            for key in ("", "analysis", "case", "features", "quality_flags"):
                for remove in (True, False) if key else (False,):
                    trace = f"archive-{mode}-{key}-{remove}"
                    old = mode == "comprehensive"
                    call = execute_task(trace_id=trace, as_of="2026-11-30", source="simulated" if old else "real",
                        data_id="frozen", provider="fixture", goal="归档", mode=mode, store=self.store,
                        gateway=BadReport(0, risk_override={"simulation":sim,"portfolio":book} if old else {}),
                        planner=fixed_planner(), narrator=fixed_narrator, simulation=sim if old else None)
                    if not key:
                        self.assertEqual((await call)["status"], "completed")
                    else:
                        with self.assertRaisesRegex(ExecutionError, key):
                            await call
                        self.assertIsNone(self.store.get_task(trace)["result"]["report"])

    def test_case_service_filters_source_and_future(self):
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, {"RISKAPP_DATA_DIR":root}):
            for source in ("real", "simulated"):
                risk = dict(trace_id="test", source=source, as_of="2026-11-30", data_id="base",
                            alert_level=2, triggers=["rr25_change"],
                            features={"rr25_change":dict(value=.01, direction="put_wing", percentile=.95)})
                history = [{**risk, "source":s, "as_of":d, "data_id":s+"-"+d}
                           for s in ("real","simulated") for d in ("2026-11-25","2026-11-30","2026-12-01")]
                history.append({**risk, "as_of":"2026-11-27", "data_id":"unknown"})
                history[-1].pop("source")
                days = sorted(set(e["as_of"] for e in history))
                matches = similar_cases(risk, history, days)
                self.assertEqual([e["data_id"] for e in matches], [source+"-2026-11-25"])
                ref = store_assessment({**risk, "history_events":history, "history_days":days})
                req = ToolRequest(trace_id="test", tool=CASE, source=source, data_id="base",
                                  as_of=risk["as_of"], arguments={"risk":{**risk,"evidence_ref":ref}})
                self.assertEqual(search_cases(req).payload["matches"], matches)
