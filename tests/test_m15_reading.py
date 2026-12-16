"""有效指标评级后的专业解读、缺项披露和双格式归档。"""

from copy import deepcopy
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from riskapp.business_tools import save_report
from riskapp.gateway_types import GatewayError
from riskapp.reading import FEATURE_NAMES
from riskapp.risk_archive import as_markdown
from tests.test_m14_reading import example, generate


def without(*keys, scenario="S01"):
    """控制缺项集合，保留未定级项的原始观察值以检查展示边界。"""
    risk, case = example(scenario, None)
    risk.update(evidence_ref="qa", trace_id="qa-reading", provider="模拟行情")
    for k in keys:
        risk["features"][k].update(level=None, percentile=None, baseline_count=210)
        risk["missing_indicators"].append(
            {
                "name": k,
                "code": "insufficient_baseline",
                "reason": "有效历史观测仅 210 个。",
                "details": [],
            }
        )
        risk["quality_flags"].append("insufficient_baseline_" + k)
    valid = {k: f["level"] for k, f in risk["features"].items() if f["level"] is not None}
    level = max(valid.values(), default=None)
    risk.update(
        valid_indicator_count=len(valid),
        alert_level=level,
        triggers=[k for k, v in valid.items() if level and v == level],
    )
    return risk, case


def as_document(risk, case, reading):
    analysis = {
        "intent": "综合分析",
        "provider": "测试",
        "requested_model": "测试",
        "tokens": 0,
        "latency_ms": 0,
        "model_calls": [],
        "skills": [],
        "skill_reasons": {},
    }
    return dict(risk, reading=reading, case=case, analysis=analysis, narrative=reading["summary"])


class PartialRating(TestCase):
    def test_zero_is_limited_to_effective_scope_and_rejects_unsupported_claims(self):
        r, case = without("rr25_change")
        for unsupported in (
            "所有指标均未触发。",
            "市场整体平稳。",
            "五项指标全部正常。",
            "偏斜明显走强。",
            "RR25 处于正常范围。",
            "风险已排除。",
            "当前无法评级。",
            "数据完整。",
        ):
            with self.subTest(claim=unsupported):
                reading, evidence = generate(r, case, summary=unsupported, market="复核相邻行权价的报价。")
                self.assertEqual(reading["model_sections"], ["market"])
                self.assertEqual(evidence["不参与评级"], [FEATURE_NAMES["rr25_change"]])
                self.assertNotIn("limitations", evidence["需要字段"])
                self.assertIn("0 级", reading["summary"])
                self.assertIn("有效指标均未达到关注线", reading["summary"])
                self.assertIn("【4/5 项参评】", reading["heading"])
                self.assertNotIn("RR25", reading["summary"])
                self.assertNotIn(unsupported, reading["summary"])

    def test_zero_percentile_tie_does_not_promote_a_missing_indicator(self):
        r, case = without("iv_deviation", "rr25_change", "term_spread", "curvature")
        r["features"]["concentration"]["percentile"] = 0.0
        reading, _ = generate(r, case)
        self.assertIn("截面集中度", reading["summary"])
        self.assertIn("1 项可定级", reading["limitations"]["text"])
        self.assertNotIn("分位为 缺失", reading["summary"])

    def test_tied_alerts_and_appendix_are_same_in_both_formats(self):
        r, case = without("concentration", "term_spread", scenario="S02")
        reading, _ = generate(r, case, limitations="删除缺项，改用错误依据。")
        self.assertIn("并列主因", reading["summary"])
        self.assertIn("3 级", reading["summary"])
        self.assertNotIn("未参与评级", reading["summary"])
        doc = as_document(r, case, reading)
        md = as_markdown(doc)
        note = reading["limitations"]
        self.assertEqual(md.count("## 八、" + note["title"]), 1)
        self.assertTrue(md.rstrip().endswith(note["text"].replace("\n", "\n\n")))
        self.assertIn("3 项可定级", note["text"])
        self.assertNotIn("不能据此排除相关风险", note["text"])
        self.assertIn("缺项未按零计算", note["text"])
        self.assertNotIn("错误依据", md)
        self.assertNotIn("五项齐备", md)
        for issue in r["missing_indicators"]:
            key = FEATURE_NAMES[issue["name"]]
            self.assertIn(key + "未参与评级。" + issue["reason"], note["text"])
            self.assertIn(f"| {key} | — | — | — | 210 | — |", md)

    def test_without_any_grade_and_without_any_gap(self):
        for missing in ([], list(FEATURE_NAMES)):
            r, case = without(*missing)
            reading, _ = generate(r, case)
            md = as_markdown(as_document(r, case, reading))
            self.assertEqual("limitations" in reading, bool(missing))
            self.assertEqual(md.count("\n## "), 8 if missing else 6)
            if missing:
                self.assertIn("暂不可评估", reading["summary"])
                self.assertIn("综合等级留空", reading["limitations"]["text"])
                self.assertNotIn("最接近关注线", reading["summary"])
            else:
                self.assertIn("五项指标均未达到关注线", reading["summary"])

    def test_legacy_real_request_has_no_position_bucket_or_side(self):
        r, _ = without("rr25_change", scenario="S06")
        r.pop("simulation")
        r.update(source="real", portfolio={"positions": [{"contract_id": "example", "quantity": 1}]})
        self.assertIn("concentration", r["triggers"])
        case = {"status": "no_match", "matches": []}
        reading, evidence = generate(r, case)
        self.assertNotIn("portfolio", evidence["需要字段"])
        text = as_markdown(as_document(r, case, reading))
        self.assertIn("缺少购沽方向或合约分区信息", text)
        self.assertIn("| example | — | — |", text)
        self.assertIn("RR25 偏斜变化未参与评级", text)

    def test_omission_and_tampering_rejected_before_writing(self):
        r, case = without("rr25_change")
        reading, _ = generate(r, case)
        doc = as_document(r, case, reading)
        with (
            patch("riskapp.business_tools.assessment_for", return_value=r),
            patch("riskapp.business_tools.archive_report") as save,
        ):
            for tamper in (False, True):
                changed = deepcopy(reading)
                if tamper:
                    changed["limitations"]["text"] = "所有指标齐全。"
                else:
                    del changed["limitations"]
                req = SimpleNamespace(
                    arguments={
                        "risk": r,
                        "case": case,
                        "model": "测试",
                        "narrative": doc["narrative"],
                        "analysis": dict(doc["analysis"], reading=changed),
                    }
                )
                with self.assertRaisesRegex(GatewayError, "完整性说明"):
                    save_report(req)
                save.assert_not_called()
