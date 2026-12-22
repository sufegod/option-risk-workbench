"""补充分析同源归档。只用程序生成的测试行情和临时目录。"""
import json
import os
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from riskapp.analysis.market_risk import diagnostics
from riskapp.integrations.mcp.business_tools import save_report
from riskapp.integrations.mcp.contracts import ToolRequest
from riskapp.integrations.mcp.types import GatewayError
from riskapp.reports.archive import as_markdown, report_directory, store_assessment
from riskapp.agent.skill_loader import analysis_catalog, load_catalog
from tests.reports.test_narrative import example, generate
from tools.support.report_samples import as_document


class SupplementalArchive(TestCase):
    def setUp(self):
        root = self.enterContext(TemporaryDirectory())
        self.root = Path(root)
        self.enterContext(patch.dict(os.environ, RISKAPP_DATA_DIR=root))
        self.specs = load_catalog()
        self.catalog = analysis_catalog(self.specs)

    def prepare(self, scenario="S06"):
        risk, case = example(scenario, "P05")
        risk = dict(risk, provider="模拟行情", trace_id="sample-41", data_id="sim-41")
        risk["evidence_ref"] = store_assessment(risk)
        reading = generate(risk, case)[0]
        analysis = as_document(risk, case, reading)["analysis"]
        analysis.update(reading=reading, skills=list(self.specs), skill_reasons={k: "示例" for k in self.specs},
                        skill_versions={k: v.version for k, v in self.specs.items()},
                        model_calls=[dict(stage=stage, total_tokens=0, latency_ms=0)
                                     for stage in ("规划", "补充选择", "报告解读")])
        gamma = diagnostics.compute(diagnostics.GAMMA, risk)
        items = []
        for key, status, summary, result in (
            (diagnostics.GAMMA, "ok", gamma["summary"], gamma["facts"]),
            (diagnostics.CURVE, "unavailable", "模拟市场不读取真实行情进行跨日曲率拆解。", {}),
        ):
            entry = self.catalog[key]
            items.append(dict(id=key, owner=entry["owner"], goal=entry["goal"], status=status,
                              source="user", summary=summary, result=result))
        checks = dict(trace_id=risk["trace_id"], data_id=risk["data_id"], selection="两项均为用户指定。", items=items)
        req = ToolRequest(trace_id=risk["trace_id"], data_id=risk["data_id"], source="simulated",
                          as_of=risk["as_of"], tool="report__save_report",
                          arguments=dict(risk=risk, narrative=reading["summary"], model="离线",
                                         case=case, analysis=dict(analysis, supplemental=checks)))
        return req

    def test_independent_partial_and_six_case(self):
        req = self.prepare()
        supplied = req.arguments
        with patch.object(diagnostics, "compute", side_effect=AssertionError("归档不重跑补充分析")):
            out = save_report(req)
        doc = out.payload["report"]
        checks = doc["supplemental"]
        self.assertEqual(checks, supplied["analysis"]["supplemental"])
        self.assertNotIn("supplemental", doc["analysis"])
        for key in ("alert_level", "triggers", "features", "portfolio"):
            self.assertEqual(doc[key], supplied["risk"][key])
        path = self.root / out.payload["report_path"]
        self.assertEqual(json.loads(path.read_bytes()), doc)
        md = path.with_suffix(".md").read_text(encoding="utf-8")
        self.assertEqual(md, as_markdown(doc))
        for row in checks["items"]:
            self.assertEqual(md.count(row["summary"]), 1)
        self.assertIn("模型", md)
        self.assertIn("补充选择", md)
        self.assertIn("依据不足", md)
        self.assertIn("【模拟市场】", md)
        self.assertNotIn("## 二、补充分析", as_markdown({k:v for k,v in doc.items() if k != "supplemental"}))

    def test_cross_task_invalid_selection_or_result_not_archived(self):
        req = self.prepare()
        for label in ("trace_id", "data_id", "duplicate", "source", "two_model", "goal", "owner", "unknown",
                      "failed", "summary", "amount", "contract", "missing_skill", "extra_field",
                      "fabricated", "malformed", "selection"):
            with self.subTest(label=label), self.assertRaises(GatewayError):
                current = deepcopy(req)
                a = current.arguments["analysis"]
                c = a["supplemental"]
                one, two = c["items"]
                if label in ("trace_id", "data_id"):
                    c[label] = "other"
                elif label == "duplicate":
                    c["items"] = [one, one]
                elif label == "two_model":
                    one["source"] = two["source"] = "model"
                elif label in ("goal","owner","source","summary"):
                    one[label] = "other"
                elif label == "unknown":
                    one["id"] = "external"
                elif label == "failed":
                    one["status"] = "failed"
                elif label == "amount":
                    one["result"]["regional_abs_gamma"] += 100
                elif label == "contract":
                    one["result"]["top"][1]["contract_id"] = "other"
                elif label == "missing_skill":
                    for k in ("skill_reasons", "skill_versions"):
                        del a[k]["greeks"]
                    a["skills"].remove("greeks")
                elif label == "extra_field":
                    one["result"]["raw_response"] = "禁止归档"
                elif label == "fabricated":
                    two.update(status="ok", result=one["result"])
                elif label == "malformed":
                    c["items"] = [None]
                else:
                    c["selection"] = "# 更多标题\n不应插入"
                save_report(current)
        self.assertFalse(report_directory(req.trace_id).exists())

    def test_non_alert_user_only(self):
        req = self.prepare(scenario="S01")
        item = req.arguments["analysis"]["supplemental"]["items"][0]
        item["source"] = "conditional"
        with self.assertRaises(GatewayError):
            save_report(req)
        item["source"] = "user"
        self.assertEqual(save_report(req).payload["report"]["supplemental"]["items"][0]["status"], "ok")
