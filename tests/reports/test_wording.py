"""正文从当前风险结论开始，保留报告标识、模拟口径和历史报告。"""

from unittest import TestCase

from riskapp.reports.archive import as_markdown
from tests.reports.test_narrative import example, generate
from tests.reports.test_missing_indicators import without
from tools.support.report_samples import as_document
from tests.reports.test_impact import two_terms


class ReportOpening(TestCase):
    def test_real_market_in_header_only_with_model_and_local_fallback(self):
        risk, case = without()
        risk.pop("simulation")
        risk.update(source="real", provider="测试", as_of="2026-11-30")
        note = "请核对关键报价。"
        for text, accepted in ((note, True), ("【真实市场】2026-11-30，全部正常。", False)):
            with self.subTest(accepted=accepted):
                reading, _ = generate(risk, case, summary=text)
                self.assertEqual("summary" in reading["model_sections"], accepted)
                doc = as_document(risk, case, reading)
                header, body = as_markdown(doc).split("## 一、核心风险研判\n\n")
                self.assertEqual(header.count("【真实市场】"), 1)
                self.assertEqual(header.count(risk["as_of"]), 1)
                summary = body.split("\n\n## 二、")[0]
                self.assertEqual(summary, doc["narrative"])
                self.assertTrue(summary.startswith("市场风险上，综合评级"))
                self.assertNotIn("【真实市场】", summary)
                self.assertNotIn(risk["as_of"], summary)
                self.assertEqual(note in summary, accepted)

    def test_simulation_markers_stay_with_standalone_summary(self):
        for (risk, case), source, pid in ((two_terms(), "【真实市场】", "P05"), (example(), "【模拟市场】S02", "P02")):
            reading = generate(risk, case)[0]
            self.assertTrue(reading["heading"].startswith(source))
            self.assertIn("【模拟持仓】" + pid, reading["heading"])
            self.assertTrue(reading["summary"].startswith("市场风险上，"))
            self.assertIn("\n\n持仓风险上，", reading["summary"])
            self.assertNotIn("【", reading["summary"])
            self.assertEqual(reading["standalone_summary"], reading["heading"] + "\n\n" + reading["summary"])

    def test_legacy_summary_already_contains_the_date(self):
        risk, case = without("rr25_change")
        risk.pop("simulation")
        risk.update(source="real", provider="测试")
        reading, _ = generate(risk, case)
        self.assertIn("【4/5 项参评】", reading.pop("heading"))
        reading["version"] = "reading-v1"
        reading["sections"].insert(2, {"id": "cases", "title": "历史案例对照", "text": "原归档对照。"})
        reading.pop("standalone_summary")
        original = f"【真实市场】【降级数据】{risk['as_of']}，50ETF 期权综合评级为 0 级。"
        reading["summary"] = original
        doc = as_document(risk, case, reading)
        header, body = as_markdown(doc).split("## 一、核心风险研判\n\n")
        self.assertNotIn(risk["as_of"], header)
        self.assertTrue(body.startswith(original))
        self.assertEqual(reading["summary"], original)
