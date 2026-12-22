"""覆盖真实问法、变序、失败前文、逐条引用和冲突处理，不连接在线模型。"""
import json
import unittest

from riskapp.qa.orchestrator import _compose, _evidence


class QAQualityTests(unittest.TestCase):
    def setUp(self):
        self.iv = dict(level=2, percentile=.96, baseline_count=500, below_count=480,
                       location=dict(node="call25", tenor_days=60, iv=.33006, median=.1343))
        self.rr = dict(level=1, percentile=379/410, baseline_count=410, below_count=379,
                       current_rr25=.05657716, previous_rr25=.07134743, location={"tenor_days": 30})
        self.report = dict(analysis={}, as_of="2024-11-01", source="real", alert_level=2, valid_indicator_count=2,
                           triggers=["iv_deviation"], features=dict(iv_deviation=self.iv, rr25_change=self.rr),
                           calibration=dict(window=500, percentiles=[.90,.95,.99], rank_comparison="<", iv_window=60),
                           portfolio=dict(positions=[
                               dict(expiry="2024-12-25", quantity=-1, vega=-2, iv=.15, previous_iv=.13, iv_change=.02),
                               dict(expiry="2025-03-26", quantity=1, vega=1, iv=.1, previous_iv=.09, iv_change=.01)]))
        self.compare = "IV 历史偏离和 RR25 偏斜变化有什么区别？"

    def read(self, q, history=(), quote=""):
        payload, blocks = _evidence(self.report, q, quote, history)
        return payload, "\n\n".join(blocks)

    def test_diagnosis_and_follow_up(self):
        q = "今天的市场风险主要来自哪里？为什么是这个预警等级？"
        payload, body = self.read(q)
        self.assertIn("60 天期 25Δ 认购", body.splitlines()[0])
        self.assertIn("33.01%", body)
        self.assertIn("13.43%", body)
        self.assertIn("95%", body)
        self.assertIn("99%", body)
        self.assertEqual(payload["证据卡"]["IV"]["values"]["位置"], "25Δ 认购")
        self.assertNotIn("÷", body)
        _, ans = self.read("这个指标的历史分位是怎么算出来的？", [dict(question=q, answer=body)])
        self.assertEqual(ans.splitlines()[0], "480 ÷ 500 = 96%")
        self.assertIn("严格小于", ans)
        self.assertIn("60 个交易日", ans)

    def test_disagree_and_use_unrounded_gap(self):
        payload, body = self.read("我认为这次二级预警主要是 RR25 偏斜变化触发的，你觉得呢？")
        self.assertTrue({"RR", "IV"} <= payload["证据卡"].keys())
        for term in ("主因是 IV", "1 级", "96%", "92.44%", "1.48 个百分点"):
            self.assertIn(term, body)
        self.assertNotIn("1.47", body)

    def test_swap_report_and_tie(self):
        self.rr.update(level=2, percentile=325/330, below_count=325, baseline_count=330)
        self.report["triggers"] = ["rr25_change", "iv_deviation"]
        _, ans = self.read("市场风险主要来自哪里？")
        self.assertIn("RR25", ans.splitlines()[0])
        self.assertIn("IV", ans.splitlines()[0])
        self.iv.update(level=0, percentile=.8, below_count=400)
        self.report["triggers"] = ["rr25_change"]
        _, ans = self.read("市场风险主要来自哪里？")
        self.assertIn("RR25", ans.splitlines()[0])
        self.assertNotIn("96%", ans)
        self.assertIn("98.48%", ans)

    def test_concept_definition_survives_missing_data_and_order(self):
        del self.iv["percentile"]
        for q, first in ((self.compare, "IV"), ("偏斜变化和历史偏离有什么不同？", "RR25")):
            payload, ans = self.read(q)
            self.assertTrue(ans.startswith(first))
            self.assertIn("25Δ", ans)
            self.assertIn("历史常态", ans)
            self.assertNotIn("96%", ans)
            self.assertEqual(payload["相关前文"], [])

    def test_portfolio_switch_and_ambiguous_followup(self):
        prior = dict(question="RR25分位多少", answer="RR25 为 92.44%")
        for status in ("failed", "answered"):
            history = [prior, dict(question=self.compare, status=status, answer="错误原文不传")]
            for prefix in ("这次", "本次", ""):
                payload, body = self.read(prefix + "市场风险对我的持仓有什么实际影响？哪部分持仓最值得关注？", history)
                self.assertEqual(payload["相关前文"], [])
                self.assertNotIn("指标", payload["本轮证据"])
                self.assertNotIn("RR", payload["证据卡"])
                self.assertNotIn("RR25", body)
                self.assertIn("12 月空头", body.splitlines()[0])
                self.assertIn("次年 3 月多头受益", body.splitlines()[0])
            payload, _ = self.read("它怎么算？", history)
            self.assertTrue(payload["需澄清"])

    def test_explicit_subject_of_failed_turn_only(self):
        history = [dict(question="12 月持仓如何", answer="12 月空头承压"),
                   dict(question="3 月持仓如何", status="failed", answer="任何故障文本")]
        payload, body = self.read("那今天呢？", history)
        self.assertIn("3 月", body)
        self.assertNotIn("12 月", str(payload))
        self.assertNotIn("故障", str(payload))

    def test_percent_equivalence_wrong_unit_wrong_owner(self):
        payload, _ = self.read(self.compare)
        cards = payload["证据卡"]
        for num in ("96%", "96.00%", "96％"):
            ans = [dict(id="IV", dir="未知", t=f"IV 历史偏离分位为 {num}，"),
                   dict(id="RR", dir="认购较高", t="RR25 变化分位为 92.44%。", join=True)]
            self.assertEqual(_compose(json.dumps(ans), [], cards), "".join(a["t"] for a in ans))
        for key, wrong in (("IV", "IV 历史偏离分位为 92.44%。"), ("RR", "RR25 分位为 92.44 个百分点。"),
                           ("IV", "IV 历史偏离为 -96%。"), ("RR", "RR25 分位为 96%。"), ("RR", "RR25 是 60 天期。")):
            with self.subTest(wrong=wrong):
                stats = {}
                reply = [dict(id=key, dir=cards[key]["dir"], t=wrong)]
                out = _compose(json.dumps(reply), [], cards, stats=stats)
                self.assertNotIn(wrong, out)
                self.assertEqual(stats["replaced"], 1)
                self.assertFalse(stats["fallback"])

    def test_card_conflicts_and_intact_explanation(self):
        facts = ["12 月空头承压。", "这里只讨论 IV 的影响。"]
        cards = {"L1": {"subject": "12 月空头", "values": {"IV日变": "上升 0.3 个百分点"}, "dir": "承压"}}
        valid = "不同到期日的影响可能互相抵消。"
        for wrong in ("12 月空头受益。", "空头受益。", "无论如何，两个月都亏损。", "前日为 0。"):
            reply = [{"id": "L1", "dir": "承压", "t": wrong}, {"id": "说明", "dir": "", "t": valid}]
            out = _compose(json.dumps(reply), facts, cards, "持仓")
            self.assertNotIn(wrong, out)
            self.assertIn(valid, out)
            self.assertIn("12 月空头", out.splitlines()[0])
            self.assertIn("承压", out.splitlines()[0])
            self.assertNotIn(facts[1], out)
            self.assertNotIn("L1", out)
        self.assertEqual(_compose("[F2]\n[F99]", facts, cards),
                         "\n\n".join([*facts, "本轮仅展示可核实的报告信息。"]))
        with self.assertRaises(ValueError):
            _compose("已经修改持仓。", facts, {})

    def test_free_explanation_and_conflict_separate(self):
        payload, _ = self.read(self.compare)
        reply = [dict(id="说明", dir="", t="比较的时间基准不同。"), dict(id="RR", dir="认购较高", t="RR25 的分位为 96%。")]
        out = _compose(json.dumps(reply), [], payload["证据卡"])
        self.assertIn("时间基准不同", out)
        self.assertNotIn("96%", out)
        self.assertIn("92.44%", out)
