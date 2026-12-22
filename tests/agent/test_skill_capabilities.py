"""补充分析声明、问答同版规则及三条取证路径的隔离回归。"""
import shutil
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from riskapp.integrations.models import client as models
from riskapp.qa import analysis as qa_analysis
from riskapp.qa import api as qa_api
from riskapp.qa.calculations import history as qa_history
from riskapp.qa.evidence import retrieval as qa_retrieval
from riskapp.qa.records import timeline as qa_timeline
from riskapp.qa import orchestrator as report_qa
from riskapp.agent import skill_loader as catalog
from riskapp.integrations.mcp.qa_tools import HISTORY
from tools.support.qa_records import _MODEL, reply
from tests.qa.test_retrieval import sample


class AnalysisDeclarations(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())) / "skills"
        shutil.copytree(catalog.ROOT, self.root)
        self.file = self.root / "analysis" / "portfolio" / "SKILL.md"
        self.original = self.file.read_text(encoding="utf8")

    def test_only_declaration_changes_catalog_not_permissions(self):
        before = catalog.load_catalog(self.root)
        entries = catalog.analysis_catalog(before)
        top = entries["regional_gamma_top2"]
        self.assertEqual((top["owner"], top["rules_refs"]), ("portfolio", ["greeks"]))
        self.assertEqual(entries["curvature_daily_split"]["owner"], "surface")
        self.assertEqual(before["portfolio"].public()["analyses"], [
            {key: value for key, value in top.items() if key != "owner"}])
        prefix, rest = self.original.split("analyses:\n")
        self.file.write_text(prefix + "keywords:" + rest.split("keywords:", 1)[1], encoding="utf8")
        after = catalog.load_catalog(self.root)
        self.assertEqual(list(catalog.analysis_catalog(after)), ["curvature_daily_split"])
        self.assertEqual(list(before), list(after))
        self.assertEqual(before["portfolio"].tools, after["portfolio"].tools)
        self.assertFalse(after["portfolio"].public()["analyses"])

    def test_wrong_owner_unknown_evidence_code_injection_and_repeat_rejected(self):
        clause = self.original.split("analyses:\n")[1].split("keywords:")[0]
        for replacement in (
            clause.replace("regional_gamma_top2", "unknown_id"),
            clause.replace("position_gamma", "arbitrary_data"),
            clause.replace("position_gamma, ", ""),
            clause.replace("position_gamma", "position_gamma, position_gamma"),
            clause.replace("[greeks]", "[report]"),
            clause.replace("[greeks]", "[greeks, greeks]"),
            clause.replace("goal:", "run: eval\n    goal:"),
            clause.replace("goal:", "tools: [report__save_report]\n    goal:"),
            clause + clause,
        ):
            with self.subTest(replacement=replacement), self.assertRaises(ValueError):
                catalog._parse_skill(self.original.replace(clause, replacement))
        for target in ("report_qa", "surface", "greeks"):
            with self.subTest(owner=target), self.assertRaises(ValueError):
                catalog._parse_skill(self.original.replace("name: portfolio", "name: " + target))


class ProfessionalRules(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.specs = catalog.load_catalog()
        self.rules = catalog.capture_rules(self.specs, self.specs)
        self.report = sample()
        self.report["analysis"] = {"skills": list(self.specs), "skill_versions": {
            key: value.version for key, value in self.specs.items()}}
        self.task = {"trace_id": "memory", "_qa_request_id": "offline", "_qa_rules": self.rules}
        self.enterContext(patch.object(report_qa, "_report", return_value=self.report))
        self.enterContext(patch.object(report_qa, "_binding", return_value=(_MODEL, "offline-v1")))
        self.model = self.enterContext(patch.object(models, "_complete", new_callable=AsyncMock))
        self.mcp = self.enterContext(patch("riskapp.qa.analysis.GatewayClient.call_qa", new_callable=AsyncMock))

    def check_roles(self, data, *names):
        self.assertEqual(set(data), {f"{self.specs[n].title} v{self.specs[n].version}" for n in names})
        for text in data.values():
            for no in ("05", "06", "07"):
                self.assertEqual(text.count("### " + no), 1)
            for forbidden in ("### 01", "### 04", "### 08", "参考附录", "analyses:", *catalog.TOOL_DETAILS):
                self.assertNotIn(forbidden, text)

    def test_union_and_deduplication_across_direct_and_batch_paths(self):
        versions, events = {}, []
        token = qa_timeline.begin(monotonic(), events)
        try:
            q = "局部曲率和截面集中度是什么意思"
            payload, _ = report_qa._evidence(self.report, q, "", [], versions, captured=self.rules)
            self.check_roles(payload["同版专业规则"], "surface", "greeks")
            _, _, batch = qa_retrieval.read(self.report, ["Conc", "Curve", "RR"], q, "", [], versions,
                                            captured=self.rules)
            self.assertEqual(payload["同版专业规则"], batch)
            self.assertEqual([e["skill_id"] for e in events if e["code"] == "rule"], ["surface", "greeks"])
            self.assertEqual(versions, {n: self.specs[n].version for n in ("surface", "greeks")})
            _, _, batch = qa_retrieval.read(self.report, ["ratings"], q, "", [], versions, captured=self.rules)
            self.check_roles(batch, "comprehensive")
        finally:
            qa_timeline.end(token)

    def test_frozen_content_version_and_actual_load_are_all_required(self):
        self.rules["surface"]["text"] += "\n同版原文"
        self.report["analysis"]["skills"].remove("greeks")
        self.report["analysis"]["skill_versions"]["portfolio"] = "1.0.0"
        with patch("riskapp.qa.evidence.rules._skill", side_effect=AssertionError("有冻结正文时不应重读当前目录")):
            excerpt = report_qa._rules(self.report, ["portfolio"], metrics=["rr25", "concentration"],
                                       captured=self.rules)
            self.check_roles(excerpt, "surface")
            self.assertIn("同版原文", next(iter(excerpt.values())))
            self.assertEqual(report_qa._rules(self.report, ["surface"], captured={}), {})
        self.assertEqual(report_qa._rules(self.report, ["portfolio"]), {})

    def test_indicator_metadata_controls_assignment_without_granting_permissions(self):
        self.specs["surface"].indicators.remove("curvature")
        self.specs["greeks"].indicators.append("curvature")
        frozen = catalog.capture_rules(self.specs, ["surface", "greeks", "comprehensive"])
        self.assertEqual(catalog.rule_owners(frozen, ["curvature", "concentration"]), ["greeks"])
        self.assertEqual(catalog.rule_owners(frozen, ["rr25", "rr25_change"]), ["surface"])
        self.assertEqual(catalog.rule_owners(frozen, ["alert_level"]), ["comprehensive"])
        self.assertTrue(all(set(entry) == {"title", "version", "text", "indicators"} for entry in frozen.values()))

    def test_overall_title_is_not_duplicated_and_grade_filter_unchanged(self):
        question = "过去三个交易日综合预警有几天？"
        params = qa_history.history_plan(question, "", [], self.report)
        self.assertEqual(params["metrics"], ["alert_level"])
        daily = [["2026-12-15", 0, 0], ["2026-12-16", 1, 1], ["2026-12-17", 2, 2]]
        for minimum, hits in [(1, 2), (2, 1), (3, 0)]:
            result = qa_history._summarize(self.report, params | {"min_level": minimum},
                                           daily[0][0], daily, [], 0)
            self.assertEqual(result["title"], "综合预警")
            self.assertTrue(result["summary"].startswith(f"综合预警在 3 个有效日中命中 {hits} 天"))
            self.assertEqual(result["facts"]["命中日数"], hits)

    async def test_history_metrics_and_combined_level_with_only_history_permission(self):
        self.mcp.return_value = dict(title="预警统计", source="隔离样例", summary="有效期内 2 天预警。",
                                     facts={"命中日数": 2})
        with patch.object(qa_analysis, "validate_history_result", return_value=True):
            for q, relation, expected in (
                ("过去一年局部曲率和截面集中度同时预警有几天？", "joint", ("surface", "greeks")),
                ("过去一年综合预警有几天？", "single", ("comprehensive",)),
            ):
                self.model.side_effect = [
                    reply({"operations": ["history"], "history": {"relation": relation, "outputs": ["count"]}}),
                    reply([{"id": "history", "t": "有效期内 2 天预警。"}])]
                result = await report_qa.answer(self.task, q, "", [])
                self.assertEqual(len(result["usage"]["calls"]), 2)
                self.check_roles(self.model.await_args.args[2]["同版专业规则"], *expected)
                self.assertEqual(self.mcp.await_args.args, (HISTORY,))
                self.assertNotIn("_qa_rules", self.mcp.await_args.kwargs)
        self.assertEqual(self.mcp.await_count, 2)

    async def test_session_captures_once_and_releases_when_ended(self):
        with TemporaryDirectory() as tmp:
            runtime = qa_api.QARuntime(Path(tmp) / "qa.sqlite3")
            key, other = "page", "another"
            secret = runtime.open(key)
            runtime.capture_rules(key, self.rules)
            runtime.capture_rules(key, {})
            self.rules["surface"]["text"] = "已修改"
            self.assertNotEqual(runtime.rules[key]["surface"]["text"], "已修改")
            runtime.capture_rules(other, self.rules)
            self.assertNotIn(other, runtime.rules)
            request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(report_qa=runtime)),
                                      headers={"x-qa-session": secret})
            await qa_api.end(key, request)
            runtime.capture_rules(key, self.rules)
            self.assertNotIn(key, runtime.rules)
            self.assertFalse(runtime.active(key, request))
            self.assertFalse(runtime.store.path.exists())

    async def test_session_reuses_original_text_and_never_persists_it(self):
        with TemporaryDirectory() as tmp:
            runtime = qa_api.QARuntime(Path(tmp) / "qa.sqlite3")
            key = "offline-memory"
            runtime.open(key)
            self.rules["surface"]["text"] += "\n同版原文标记"
            runtime.capture_rules(key, self.rules)
            body = SimpleNamespace(request_id="question", question="局部曲率和截面集中度是什么意思", quote="")
            runtime.store.begin(key, body.request_id, body.question)
            runtime.running[key] = body.request_id
            self.model.return_value = reply([{"id": "Curve", "t": "曲率反映相邻报价的平滑程度。"}])
            await runtime.run({"trace_id": key}, body, [])
            rules = self.model.await_args.args[2]["同版专业规则"]
            self.assertIn("同版原文标记", str(rules))
            self.assertNotIn("同版原文标记", str(runtime.store.rows(key)))
            self.mcp.assert_not_awaited()
