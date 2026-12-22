"""仅用模拟数据、临时任务库与本地报告工具，核对 Skill 版本追溯。"""
import json
import os
import re
import shutil
import unittest
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from riskapp.integrations.mcp.business_tools import save_report, search_cases
from riskapp.integrations.mcp.contracts import ToolRequest
from riskapp.runtime.workbench.inputs import Selection
from riskapp.simulation.workspace import preview_simulation
from riskapp.agent.executor import CASE, REPORT, RISK, ExecutionError, execute_task
from riskapp.integrations.mcp.types import GatewayError
from riskapp.reports.archive import as_markdown, report_directory, store_assessment
from riskapp.agent.skill_loader import ROOT, load_catalog
from riskapp.runtime.records.tracing import TraceStore
from tools.support.agent_fakes import FixedGateway, fixed_narrator, fixed_planner


class ArchiveGateway(FixedGateway):
    """量化证据使用受控样本，Case 与 Report 走项目实际归档链路。"""

    async def call(self, req):
        if req.tool == CASE:
            return search_cases(req)
        if req.tool == REPORT:
            return save_report(req)
        result = await super().call(req)
        if req.tool == RISK:
            risk = result.payload
            risk.update(trace_id=req.trace_id, data_id=req.data_id, summary=result.summary,
                        provider="【模拟数据】归档验证样本")
            risk["evidence_ref"] = store_assessment(dict(risk, history_days=[], history_events=[]))
        return result


class SkillVersions(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {"RISKAPP_DATA_DIR": str(self.root)}))
        self.store = TraceStore(self.root / "tasks.sqlite3")
        self.skills = self.root / "skills"
        shutil.copytree(ROOT, self.skills)
        self.enterContext(patch("riskapp.agent.executor.SKILLS", self.skills))

    def set_version(self, name, version):
        path = self.skills / "analysis" / name / "SKILL.md"
        data = re.sub(r"(?m)^version:.*$", f'version: "{version}"', path.read_text(encoding="utf-8"), count=1)
        path.write_text(data, encoding="utf-8")

    async def run_sample(self, trace, *, simulated=False, planner=None):
        risk = preview_simulation(Selection(market="simulated", scenario="S02", strength="strong",
                                            portfolio="P02" if simulated else None))["risk"]
        if not simulated:
            # 模拟真实路由的单项预警，观察规划后才补载的 greeks 与 case_review。
            risk.pop("simulation")
            risk.update(source="real", portfolio={})
            risk["features"]["concentration"].update(level=1, percentile=.91)
        for key in ("trace_id", "data_id"):
            risk.pop(key, None)
        task = await execute_task(
            trace_id=trace, data_id="sample", as_of=risk["as_of"], source=risk["source"],
            simulation=risk.get("simulation"), provider="fixture", goal="解释 RR25",
            planner=planner or fixed_planner(), narrator=fixed_narrator, store=self.store,
            gateway=ArchiveGateway(risk["alert_level"], risk_override=risk),
        )
        self.assertEqual(task["status"], "completed")
        result = task["result"]
        versions = result["skill_versions"]
        self.assertEqual(list(versions), result["skills"])
        self.assertEqual(set(versions), set(result["skill_reasons"]))
        loaded = [e["summary"] for e in self.store.events(trace) if e["event_type"] == "skill"]
        self.assertEqual(loaded, result["skills"])
        self.assertEqual(versions, result["report"]["analysis"]["skill_versions"])
        self.assertEqual(self.store.get_task(trace)["result"]["skill_versions"], versions)
        path = self.root / task["report_path"]
        self.assertEqual(json.loads(path.read_bytes()), result["report"])
        md = path.with_suffix(".md").read_text(encoding="utf-8")
        for name, version in versions.items():
            self.assertEqual(md.count(f"- {name} v{version} · {result['skill_reasons'][name]}"), 1)
        old = deepcopy(result["report"])
        old["analysis"].pop("skill_versions")
        old_md = as_markdown(old)
        for name in versions:
            self.assertIn(f"- {name} · {result['skill_reasons'][name]}", old_md)
            self.assertNotIn(f"- {name} v", old_md)
        return result

    async def test_versions_frozen_before_late_loading_and_repeated_reasons(self):
        self.set_version("greeks", "2.3.4")
        self.set_version("surface", "3.4.5")

        async def change_after_load(*args, **kwargs):
            self.set_version("greeks", "2.3.5")
            self.set_version("surface", "3.4.6")
            return await fixed_planner()(*args, **kwargs)

        first = await self.run_sample("first", planner=change_after_load)
        self.assertEqual(first["skills"], ["comprehensive", "report", "surface", "greeks", "case_review"])
        self.assertIn("用户分析目标", first["skill_reasons"]["surface"])
        self.assertIn("单项异常", first["skill_reasons"]["surface"])
        self.assertIn("单项异常", first["skill_reasons"]["greeks"])
        self.assertEqual(first["skill_versions"]["greeks"], "2.3.4")
        self.assertEqual(first["skill_versions"]["surface"], "3.4.5")
        second = await self.run_sample("second")
        self.assertEqual(second["skill_versions"]["greeks"], "2.3.5")
        self.assertEqual(second["skill_versions"]["surface"], "3.4.6")
        self.assertEqual(first["risk"]["features"], second["risk"]["features"])
        self.assertEqual(self.store.get_task("first")["result"], first)

    async def test_simulation_versions_do_not_include_case(self):
        self.set_version("portfolio", "4.1.7")
        result = await self.run_sample("simulated", simulated=True)
        self.assertEqual(result["skill_versions"]["portfolio"], "4.1.7")
        self.assertNotIn("case_review", result["skill_versions"])
        self.assertEqual(result["case"]["status"], "not_requested")

    async def test_tampered_version_rejected_but_task_keeps_original(self):
        class WrongVersion(FixedGateway):
            async def call(self, req):
                response = await super().call(req)
                if req.tool == REPORT:
                    response.payload["report"]["analysis"]["skill_versions"]["report"] = "9.9.9"
                return response

        self.set_version("report", "3.0.1")
        with self.assertRaisesRegex(ExecutionError, "analysis"):
            await execute_task(trace_id="tampered", data_id="sample", as_of="2026-11-13", source="real",
                               provider="fixture", planner=fixed_planner(), narrator=fixed_narrator,
                               store=self.store, gateway=WrongVersion(0))
        result = self.store.get_task("tampered")["result"]
        self.assertIsNone(result["report"])
        self.assertEqual(result["skill_versions"]["report"], "3.0.1")

    async def test_single_skill_without_report(self):
        task = await execute_task(trace_id="solo", data_id="sample", as_of="2026-11-13", source="real",
                                  provider="fixture", planner=fixed_planner(), mode="surface",
                                  store=self.store, gateway=FixedGateway(0))
        self.assertEqual(task["result"]["skill_versions"], {"surface": load_catalog(self.skills)["surface"].version})
        self.assertIsNone(task["report_path"])

    def test_direct_call_and_legacy_report_compatibility(self):
        def archive(trace, **fields):
            req = ToolRequest(trace_id=trace, tool=REPORT, data_id="sample", as_of="2026-11-13", source="real")
            risk = {"trace_id": trace, "source": "real", "provider": "【模拟数据】测试", "data_id": req.data_id,
                    "as_of": req.as_of.isoformat(), "alert_level": 0, "summary": "测试", "features": {},
                    "portfolio": {}, "triggers": [], "quality_flags": []}
            risk["evidence_ref"] = store_assessment(risk)
            req.arguments = {"risk": risk, "narrative": "测试", "model": "fixture",
                             "case": {"status": "no_alert"}, **fields}
            return save_report(req).payload["report"]

        analysis = {"intent": "测试", "provider": "fixture", "requested_model": "fixture", "tokens": 0,
                    "latency_ms": 0, "highlights": [], "model_calls": [], "skills": ["report"],
                    "skill_reasons": {"report": "归档"}}
        self.assertNotIn("analysis", archive("direct"))
        legacy = archive("legacy", analysis=analysis)
        self.assertNotIn("skill_versions", legacy["analysis"])
        self.assertIn("- report · 归档", as_markdown(legacy))
        for versions in (None, {}, [], {"report": 1}, {"report": "1.0"}, {"other": "1.0.0"},
                         {"report": "1.0.0", "surface": "1.0.0"}):
            with self.subTest(versions=versions), self.assertRaisesRegex(GatewayError, "Skill"):
                archive("invalid", analysis=dict(analysis, skill_versions=versions))
        for reasons in ({}, {"report": " "}, {"report": "归档", "surface": "未加载"}):
            with self.subTest(reasons=reasons), self.assertRaisesRegex(GatewayError, "Skill"):
                archive("invalid", analysis=dict(analysis, skill_versions={"report": "2.1.0"}, skill_reasons=reasons))
        self.assertFalse(report_directory("invalid").exists())
        current = archive("new", analysis=dict(analysis, skill_versions={"report": "2.1.0"}))
        self.assertIn("- report v2.1.0 · 归档", as_markdown(current))
