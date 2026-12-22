"""核查短句、持仓判断与模拟情景限额边界。"""

from unittest import TestCase

from riskapp.analysis.portfolio_risk.impact import analyze
from riskapp.reports.interpretation import watch_items
from riskapp.simulation.positions import _budget
from tests.reports.test_narrative import example, generate
from tests.reports.test_missing_indicators import without
from tests.reports.test_impact import two_terms


class ScopedReading(TestCase):
    def test_checks_are_local_and_conditional(self):
        for scenario, pid in (("S01", None), ("S02", None), ("S02", "P02"), ("S06", "P01"), ("S06", "P06")):
            r, c = example(scenario, pid)
            reading, evidence = generate(r, c, watch="虚构核查。" * 20, cases="虚构历史。")
            self.assertEqual(reading["version"], "reading-v2")
            self.assertFalse({"watch", "cases"} & set(evidence["需要字段"]))
            self.assertNotIn("虚构", str(reading))
            sections = {s["id"]: s["text"] for s in reading["sections"]}
            self.assertNotIn("cases", sections)
            self.assertEqual("watch" in sections, scenario != "S01")
            lines = sections.get("watch", "").splitlines()
            self.assertEqual(lines, watch_items(r))
            self.assertLessEqual(len(lines), 2)
            self.assertEqual(len(lines), len(set(lines)))
            self.assertTrue(all(0 < len(t) <= 20 and "…" not in t for t in lines))
            if scenario == "S06":
                self.assertIn("敏感度", reading["summary"])
                self.assertNotIn("风险较小", reading["summary"])
                self.assertIn("未落在" if pid == "P01" else "涉及敏感度集中", reading["summary"])

    def test_scoped_judgment_survives_model_and_local_fallback(self):
        r, c = two_terms(linked=False)
        for text in ("组合风险很低。", "组合已超过限额。", "历史案例显示可能承压。", "教学预算不足。"):
            reading, _ = generate(r, c, portfolio=text)
            self.assertNotIn("portfolio", reading["model_sections"])
            self.assertIn("持仓风险上，本次预警对持仓的直接影响较小", reading["summary"])
            self.assertIn("同时承压", reading["summary"])
            self.assertNotIn(text, str(reading))
        for risk, case in [two_terms(gamma=None, linked=False), two_terms(), without("rr25_change")]:
            reading, _ = generate(risk, case)
            self.assertNotIn("直接影响较小", reading["summary"])
        r["missing_indicators"] = [{"name": "rr25_change"}]
        r["features"]["rr25_change"]["level"] = None
        impact = analyze(r, r["portfolio"]["positions"])
        self.assertIn("可评指标范围内", impact["judgment"])
        self.assertNotIn("直接影响较小", impact["judgment"])

    def test_linked_scope_and_superseded_words(self):
        from riskapp.agent.executor import _qualitative_sentence

        r, c = two_terms(far=450)
        r["missing_indicators"] = [{"name": "rr25_change"}]
        r["features"]["rr25_change"]["level"] = None
        judgment = analyze(r, r["portfolio"]["positions"])["judgment"]
        self.assertIn("在可评指标范围内", judgment)
        self.assertIn("不到 1%", judgment)
        r, c = example()
        for term in ("降级数据", "降 级 数 据", "自调张数", "已自调", "已 自 调", "教学风险预算", "风险 预算", "解读降级"):
            claim = f"本次采用{term}。"
            reading, _ = generate(r, c, market=claim, portfolio=claim, summary=claim)
            self.assertFalse(reading["model_sections"])
            self.assertNotIn(term, str(reading))
            self.assertIsNone(_qualitative_sentence(claim, r))

    def test_net_loss_and_display_round_to_cents_first(self):
        for pnl, state, usage, internal in (
            (None, "无法评估", "—", "unavailable"),
            (51000, "未达提示线", "0.00%", "normal"),
            (-.01, "未达提示线", "0.00001%", "normal"),
            (-79999.99, "未达提示线", "79.99999%", "normal"),
            (-80000, "接近限额", "80.00%", "notice"),
            (-99999.99, "接近限额", "99.99999%", "notice"),
            (-99999.995, "已达到限额", "100.00%", "breach"),
            (-100000, "已达到限额", "100.00%", "breach"),
            (-100000.01, "已超过限额", "100.00001%", "breach"),
        ):
            with self.subTest(pnl=pnl):
                result = _budget(pnl)
                self.assertEqual(result["status"], internal)
                self.assertEqual(result["limit_display"], {"status": state, "usage": usage})
                if pnl is not None:
                    r, c = example("S02", "P02")
                    r["portfolio"].update(result, scenario_pnl=pnl)
                    reading, _ = generate(r, c)
                    self.assertIn(usage, reading["summary"])
                    self.assertNotIn("预算", str(reading))
                    if state == "已达到限额":
                        self.assertIn("已达到模拟情景净损失限额", reading["summary"])
                        self.assertNotIn("已超过", reading["summary"])
