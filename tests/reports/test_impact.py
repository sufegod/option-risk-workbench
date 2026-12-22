"""持仓解读以本次关联汇总为准，模型只收到脱敏且带范围的事实。"""

import json
from unittest import TestCase

from riskapp.analysis.portfolio_risk.impact import analyze
from tests.reports.test_narrative import example, generate


def two_terms(*, far=5, gamma=1, linked=True):
    """用一近一远两份合约控制净额和命中状态，无需行情库或外部模型。"""
    risk, _ = example()
    risk.pop("simulation")
    risk.update(source="real", triggers=["iv_deviation"])
    for key, f in risk["features"].items():
        if key != "iv_deviation":
            f["level"] = 0
    risk["features"]["iv_deviation"]["location"]["contracts"] = ["short-id" if linked else "other-id"]
    positions = [
        dict(contract_id="short-id", side="P", quantity=-300, days=15, expiry="2026-11-27", strike=2.8,
             vega=-3, gamma=-1, base_iv=.162, previous_iv=.165),
        dict(contract_id="long-id", side="P", quantity=300, days=40, expiry="2026-12-22", strike=2.8,
             vega=far, gamma=gamma, base_iv=.2, previous_iv=.22),
    ]
    impact = analyze(risk, positions)
    risk["portfolio"] = dict(
        id="P05", name="测试组合", positions=positions, vega=far - 3,
        gamma=gamma - 1 if gamma is not None else None, market_source="real",
        status=impact["label"], impact=impact, degraded=gamma is None,
    )
    return risk, {"status": "no_match", "matches": []}


class PortfolioReading(TestCase):
    def test_opposite_local_and_total_direction_and_redacted_evidence(self):
        r, c = two_terms()
        accepted, evidence = generate(r, c, portfolio="关联持仓净 Vega 为负，全仓净 Vega 为正。")
        self.assertEqual(accepted["model_sections"], ["portfolio"])
        self.assertIn("37.50%", accepted["summary"])
        self.assertIn("16.50%", accepted["sections"][1]["text"])
        facts = evidence["组合"]
        self.assertEqual(facts["净Vega"], "正")
        self.assertEqual(facts["关联持仓去重"]["净Vega"], "负")
        self.assertEqual(facts["关联持仓去重"]["绝对Vega占比"], "37.50%")
        self.assertEqual([t["净Vega"] for t in facts["全仓按实际期限分组"]], ["负", "正"])
        raw = json.dumps(facts, ensure_ascii=False)
        for private in ("short-id", "long-id", "300 张", "quantity", "contract_id"):
            self.assertNotIn(private, raw)
        for wrong in ("关联持仓净 Vega 为正。", "全仓净 Vega 为负。", "近端净 Vega 为正。", "全仓净 Vega 为零。",
                      "关联持仓净 Vega 为负，全仓净 Vega 也为负。"):
            with self.subTest(claim=wrong):
                rejected, _ = generate(r, c, portfolio=wrong)
                self.assertNotIn("portfolio", rejected["model_sections"])

    def test_net_zero_does_not_prove_hedging(self):
        r, c = two_terms(far=3)
        ok, _ = generate(r, c, portfolio="全仓净 Vega 为零不代表完全对冲。近端净 Vega 为负，远端净 Vega 为正。")
        self.assertIn("portfolio", ok["model_sections"])
        for wrong in ("组合已完全对冲。", "两端可以完全抵消。", "抵销率说明组合已有保护。"):
            answer, _ = generate(r, c, portfolio=wrong)
            self.assertNotIn("portfolio", answer["model_sections"])
            self.assertIn("同时承压", answer["sections"][1]["text"])

    def test_partial_evidence_keeps_available_exposure(self):
        r, c = two_terms(gamma=None)
        answer, e = generate(r, c)
        self.assertIn("37.50%", answer["summary"])
        self.assertIn("Gamma", answer["sections"][1]["text"])
        self.assertEqual(e["组合"]["关联持仓去重"]["绝对Gamma占比"], "—")
        self.assertNotIn("portfolio", e["需要字段"])

    def test_unlinked_does_not_borrow_whole_book_direction(self):
        r, c = two_terms(linked=False)
        answer, e = generate(r, c, portfolio="关联部分净 Vega 为正。")
        self.assertNotIn("portfolio", answer["model_sections"])
        self.assertNotIn("关联持仓去重", e["组合"])
        self.assertIn("未发现关联", e["组合"]["异常关联"])

    def test_scenario_pnl_includes_unlinked_positions(self):
        r, c = example("S02", "P02")
        answer, evidence = generate(r, c)
        self.assertIn("285,583.50", answer["summary"])
        self.assertIn("未关联预警的合约也可能受到冲击", answer["sections"][1]["text"])
        self.assertIn("全部持仓", evidence["组合"]["损益范围"])

    def check_direction(self, risk, case, claim, *, accepted):
        with self.subTest(claim=claim):
            answer, evidence = generate(risk, case, portfolio=claim, summary="可对照不同期限的波动率变化。")
            self.assertIn("portfolio", evidence["需要字段"])
            self.assertIn("summary", answer["model_sections"])
            self.assertEqual("portfolio" in answer["model_sections"], accepted)
            if not accepted:
                self.assertIn("portfolio", answer["fallback_sections"])
                self.assertNotIn(claim, answer["sections"][1]["text"])

    def test_fail_closed_when_subject_missing_or_lost_after_comma(self):
        r, c = two_terms()
        for claim in (
            "净 Vega 为正。",
            "可见净 Vega 为正。",
            "关联持仓净 Vega 为负，净 Vega 为正。",
            "近端持仓净 Vega 为负, 净 Vega 仍为正。",
            "关联持仓净 Vega 为负，净 Gamma 为零。",
            "该区抵销率为百分之百。",
            "持仓抵消率反映风险已经缓解。",
        ):
            self.check_direction(r, c, claim, accepted=False)

    def test_linked_synonym_requires_active_matching_contracts(self):
        r, c = two_terms()
        self.check_direction(r, c, "相关持仓净 Vega 为负，全仓净 Vega 为正。", accepted=True)
        self.check_direction(r, c, "相关持仓净 Vega 为正。", accepted=False)
        empty, c = two_terms(linked=False)
        self.check_direction(empty, c, "相关持仓净 Vega 为正。", accepted=False)

    def test_near_far_scope_and_opposite_direction(self):
        r, c = two_terms()
        for near, far in (("近端", "远端"), ("近期", "远期"), ("近月", "远月")):
            self.check_direction(r, c, f"{near}净 Vega 为负，{far}净 Vega 为正。", accepted=True)
            self.check_direction(r, c, f"{near}净 Vega 为正。", accepted=False)
            self.check_direction(r, c, f"{far}净 Vega 为负。", accepted=False)

    def test_days_bind_to_exact_current_term_and_do_not_relax_other_numbers(self):
        r, c = two_terms()
        p = r["portfolio"]
        p["positions"][0].update(days=48, expiry="2026-12-30")
        p["positions"][1].update(days=76, expiry="2027-01-27")
        p["impact"] = analyze(r, p["positions"])
        self.check_direction(r, c, "48天持仓净Vega为负，76 天持仓净 Vega 为正。", accepted=True)
        for claim in (
            "48天持仓净Vega为正。",
            "76 天持仓净 Vega 为负。",
            "49 天持仓净 Vega 为正。",
            "48.5天持仓净 Vega 为负。",
            "四十八天持仓净 Vega 为负。",
            "48天持仓净 Vega 为负，占比 40%。",
            "48天持仓净 Vega 为负，涉及 300 张。",
            "请核对 48 天内的报价。",
        ):
            self.check_direction(r, c, claim, accepted=False)

    def test_legacy_without_impact_only_accepts_explicit_whole_book(self):
        r, c = two_terms()
        p = r["portfolio"]
        p.pop("impact")
        for leg in p["positions"]:
            leg["bucket"] = "≤45D / K/S<0.97"
        self.check_direction(r, c, "全仓净 Vega 为正。", accepted=True)
        for claim in ("净 Vega 为正。", "近期净 Vega 为正。", "相关持仓净 Vega 为正。", "40天持仓净 Vega 为正。"):
            self.check_direction(r, c, claim, accepted=False)
