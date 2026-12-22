"""M26、M27 的归档与回放，在独立临时目录读写，无模型请求。"""

import json
import os
import re
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from riskapp.agent.intent import highlights
from riskapp.integrations.mcp.business_tools import save_report
from riskapp.integrations.mcp.contracts import ToolRequest
from riskapp.integrations.mcp.types import GatewayError
from riskapp.reports.interpretation import watch_items
from riskapp.reports.archive import V1_TITLES, as_markdown, report_directory, similar_cases, store_assessment
from tests.reports.test_narrative import example, generate
from tests.reports.test_missing_indicators import without
from tools.support.report_samples import as_document


def real_fixture():
    """沿用可重复的测试截面，按真实行情的字段构造一条可核验的历史事件。"""
    risk, _ = without(scenario="S02")
    risk.pop("simulation")
    risk.update(source="real", portfolio={}, rule_version="50etf-daily-v5")
    key = risk["triggers"][0]
    then = deepcopy(risk["features"][key])
    then.update(percentile=then["percentile"] - 0.002)
    day = "2024-10-30"
    event = dict(as_of=day, data_id="sample", source="real", triggers=[key], alert_level=2, features={key: then})
    risk.update(history_events=[event], history_days=[day])
    return risk, dict(status="matched", matches=similar_cases(risk, [event], [day]))


class ArchiveTests(TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.root = Path(directory)
        self.enterContext(patch.dict(os.environ, RISKAPP_DATA_DIR=directory))

    def request(self, risk, case, reading=None, trace="sample"):
        risk = dict(risk, trace_id=trace, provider="测试行情", data_id="fixture-" + trace)
        risk["evidence_ref"] = store_assessment(risk)
        reading = reading or generate(risk, case)[0]
        analysis = as_document(risk, case, reading)["analysis"]
        return ToolRequest(
            trace_id=trace, data_id=risk["data_id"], source=risk["source"], as_of=risk["as_of"],
            tool="report__save_report",
            arguments=dict(risk=risk, case=case, narrative=reading["summary"], model="测试",
                           analysis=dict(analysis, reading=reading)),
        )

    def export(self, request):
        payload = save_report(request).payload
        path = self.root / payload["report_path"]
        doc = json.loads(path.read_bytes())
        self.assertEqual(doc, payload["report"])
        md = path.with_suffix(".md").read_text(encoding="utf-8")
        self.assertEqual(md, as_markdown(doc))
        numbers = "".join(re.findall(r"^## (.)、", md, re.M))
        self.assertEqual(numbers, "一二三四五六七八"[:len(numbers)])
        return doc, md

    def test_no_watch_and_missing_indicator(self):
        for missing in ((), ("rr25_change",)):
            risk, case = without(*missing)
            doc, md = self.export(self.request(risk, case, trace="partial" if missing else "full"))
            self.assertEqual(doc["reading"]["version"], "reading-v2")
            self.assertEqual("重点核查事项" in md, bool(missing))
            self.assertEqual("数据完整性与分析局限" in md, bool(missing))
            self.assertIn("模拟市场不检索真实历史案例", md)
            self.assertNotIn("历史案例对照", md)
            self.assertNotIn("模拟情景净损失限额", md)
            self.assertIn("解读生成　本地解读", md)
            self.assertNotIn("【解读降级】", md)
            if missing:
                self.assertIn("## 八、数据完整性与分析局限", md)
            else:
                self.assertIn("## 四、历史案例检索", md)

    def test_simulated_positions_and_short_checks(self):
        risk, case = example("S02", "P02")
        doc, md = self.export(self.request(risk, case))
        checks = watch_items(risk)
        self.assertEqual(len(checks), 2)
        self.assertEqual(doc["reading"]["sections"][-1]["text"], "\n".join(checks))
        self.assertIn("\n".join("- " + item for item in checks), md)
        limit = risk["portfolio"]["limit_display"]
        for term in ("逐合约持仓明细", "情景损益估算（元）", "模拟情景净损失限额（元）",
                     "限额占用率", f"| {limit['usage']} | {limit['status']} |"):
            self.assertIn(term, md)
        for old in ("教学预算", "教学损失预算", "逐腿核对", "独立教学日历"):
            self.assertNotIn(old, md)

    def test_case_is_structured_only_and_absolute_gap_is_in_percentage_points(self):
        risk, case = real_fixture()
        self.assertEqual(highlights({"case_review": SimpleNamespace(title="历史案例检索")},
                                    ["case_review"], risk, case), [])
        doc, md = self.export(self.request(risk, case))
        self.assertEqual(doc["case"], case)
        self.assertNotIn("cases", [s["id"] for s in doc["reading"]["sections"]])
        section = md.split("、历史案例检索\n", 1)[1].split("\n## ", 1)[0].strip().splitlines()
        self.assertEqual(len(section), 3)
        self.assertIn("分位差（绝对值，百分点）", section[0])
        self.assertIn("2024-10-30", section[-1])
        self.assertTrue(section[-1].endswith("| 0.20 |"))
        self.assertNotIn("限额占用率", md)

    def test_no_case_status_is_separate_from_case_outage(self):
        risk, _ = real_fixture()
        risk.update(history_events=[], history_days=[])
        for status, expected in (("no_match", "无相似案例"), ("unavailable", "案例服务不可用")):
            _, md = self.export(self.request(risk, dict(status=status, matches=[]), trace=status))
            section = md.split("、历史案例检索\n", 1)[1].split("\n## ", 1)[0].strip()
            self.assertEqual(section, expected)

    def test_reject_insertions_and_omissions_for_both_markets(self):
        for risk, case in (real_fixture(), without(scenario="S02")):
            req = self.request(risk, case)
            for problem in ("case", "text", "watch", "missing", "source", "blank", "heading", "highlights", "metadata"):
                changed = req.model_copy(deep=True)
                analysis = changed.arguments["analysis"]
                reading = analysis["reading"]
                sections = reading["sections"]
                if problem == "case":
                    sections.insert(2, dict(id="cases", title="历史案例对照", text="额外解读"))
                elif problem == "text":
                    sections[0]["text"] += "\n## 历史案例对照\n额外解读"
                elif problem == "watch":
                    sections[-1]["text"] += "\n自行追加核查事项"
                elif problem == "missing":
                    sections.pop(-1)
                elif problem == "source":
                    reading["model_sections"].append("watch")
                elif problem == "blank":
                    sections[1]["text"] = "  "
                elif problem == "heading":
                    del reading["heading"], reading["standalone_summary"]
                elif problem == "highlights":
                    analysis["highlights"] = [{"skill": "case_review", "text": "额外解读"}]
                else:
                    reading["cases"] = "额外解读"
                with self.subTest(source=risk["source"], problem=problem), self.assertRaises(GatewayError):
                    save_report(changed)
                self.assertFalse(report_directory(req.trace_id).exists())

    def test_no_invented_check_when_no_action_is_needed(self):
        req = self.request(*without())
        req.arguments["analysis"]["reading"]["sections"].append(
            dict(id="watch", title="重点核查事项", text="伪造核查事项"))
        with self.assertRaises(GatewayError):
            save_report(req)
        self.assertFalse(report_directory(req.trace_id).exists())

    def test_legacy_sections_and_fallback_metadata_are_preserved(self):
        risk, case = without()
        legacy = {
            "version": "reading-v1", "generation": "local", "summary": "原摘要",
            "sections": [{"id": key, "title": title, "text": "原文 " + key} for key, title in V1_TITLES.items()],
            "fallback_reason": "原回落原因", "fallback_sections": ["cases"],
        }
        req = self.request(risk, case, legacy)
        doc, md = self.export(req)
        self.assertEqual(doc["reading"], legacy)
        self.assertIn("## 四、历史案例对照\n\n原文 cases", md)
        self.assertIn("## 五、重点核查事项\n\n原文 watch", md)
        self.assertIn("历史案例对照使用本地解读", md)
        self.assertNotIn("历史案例检索", md)
        req.arguments["analysis"]["reading"]["sections"].pop()
        with self.assertRaisesRegex(GatewayError, "完整分段"):
            save_report(req)
