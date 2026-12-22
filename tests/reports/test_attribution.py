"""报告身份、证据边界和自然段落的回归。"""

import json
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from riskapp.integrations.mcp.business_tools import save_report
from riskapp.integrations.mcp.types import GatewayError
from riskapp.reports.interpretation import assemble, prepare_reading
from riskapp.reports.archive import as_markdown
from tests.reports.test_narrative import example, generate
from tests.reports.test_missing_indicators import without
from tools.support.report_samples import as_document
from tests.reports.test_impact import two_terms


class ReadingStyle(TestCase):
    def test_scope_and_replay(self):
        risk, case = example()
        risk["simulation"]["quantities"] = [
            leg["quantity"] for leg in risk["portfolio"]["positions"]
        ]
        risk.update(trace_id="sample", evidence_ref="sample", provider="测试")
        body, evidence = prepare_reading(risk, case, "测试", [])
        note = "两翼的相对变化可结合相邻行权价复核。"
        for raw in (None, json.dumps({"summary": note})):
            reading = assemble(risk, case, body, evidence, raw)
            header = reading["heading"]
            self.assertTrue(header.startswith("【模拟市场】S02"))
            for item in (
                "自定义张数",
                "【模拟持仓】P02",
                risk["simulation"]["strength_label"],
            ):
                self.assertIn(item, header)
            market, portfolio = reading["summary"].split("\n\n")
            self.assertTrue(market.startswith("市场风险上，"))
            self.assertTrue(portfolio.startswith("持仓风险上，"))
            self.assertEqual(note in market, raw is not None)
            self.assertIn("一阶模拟损失", portfolio)
            self.assertIn("限额占用率", portfolio)
            self.assertNotIn("P02", reading["summary"])
            md = as_markdown(as_document(risk, case, reading))
            self.assertIn(
                header + "\n\n## 一、核心风险研判\n\n" + reading["summary"], md
            )
            self.assertEqual(md.count("P02"), 1)

    def test_invalid_heading_and_detached_summary_are_rejected(self):
        risk, case = without()
        reading = generate(risk, case)[0]
        doc = as_document(risk, case, reading)
        with (
            patch("riskapp.integrations.mcp.business_tools.assessment_for", return_value=risk),
            patch("riskapp.integrations.mcp.business_tools.archive_report") as save,
        ):
            for key in ("heading", "standalone_summary"):
                changed = {**reading, key: "【真实市场】"}
                request = SimpleNamespace(
                    arguments={
                        "risk": risk,
                        "case": case,
                        "model": "测试",
                        "narrative": doc["narrative"],
                        "analysis": dict(doc["analysis"], reading=changed),
                    }
                )
                with self.assertRaisesRegex(GatewayError, "题头"):
                    save_report(request)
                save.assert_not_called()

    def test_only_positive_evidence(self):
        risk, case = two_terms(linked=False)
        for filler in (
            "仅依据本次变化，尚不足以判断市场对下行风险的担忧明显加剧。",
            "仍需关注组合自身的风险敞口。",
            "组合未受影响。",
            "持仓直接命中。",
        ):
            reading, _ = generate(
                risk, case, portfolio=filler, market="可对照相邻期限的认沽报价。"
            )
            self.assertEqual(reading["model_sections"], ["market"])
            self.assertNotIn(filler, str(reading))
            self.assertIn("同时承压", reading["summary"])
        self.assertNotIn("不能据此", str(reading))

    def test_fields_do_not_migrate_between_paragraphs(self):
        risk, case = two_terms()
        answer, _ = generate(
            risk, case, summary="持仓未受影响。", portfolio="持仓均未参与预警。"
        )
        self.assertEqual(answer["generation"], "local")
        self.assertIn("37.50%", answer["summary"])
        self.assertIn("方向相反", answer["summary"])
        self.assertIn("自身 IV", answer["sections"][1]["text"])

    def test_incomplete_scope_keeps_reasons_at_end(self):
        risk, case = without("rr25_change")
        answer, _ = generate(risk, case)
        self.assertIn("4 项指标参与评级", answer["summary"])
        self.assertNotIn("持仓风险上", answer["summary"])
        self.assertNotIn("RR25", answer["summary"])
        self.assertIn("RR25", answer["limitations"]["text"])
        self.assertNotIn("不能据此", answer["limitations"]["text"])
