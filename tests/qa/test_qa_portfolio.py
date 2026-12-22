"""使用构造的逐笔证据测试真实日持仓问答，不调用模型。"""
from copy import deepcopy
import unittest

from riskapp.qa.calculations.portfolio import build_portfolio_facts


def _leg(cid, month, side, vega, change, year=2024):
    return {"contract_id": str(cid), "expiry": f"{year}-{month:02d}-25",
            "quantity": -3 if vega < 0 else 2, "side": side, "vega": vega,
            "previous_iv": .25, "iv_change": change, "iv": .25 + change}


def _answer(report, question="持仓影响如何？哪部分值得关注？", rows=None, prior=""):
    legs = report["portfolio"]["positions"] if rows is None else rows
    return "\n\n".join(build_portfolio_facts(report, question, legs, prior))


class PortfolioEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.legs = [_leg("p1", 11, "P", 4500, .023), _leg("c1", 11, "C", 13600, -.011),
                     _leg("p2", 12, "P", -57600, .015), _leg("c2", 12, "C", -76800, .009),
                     _leg("p3", 3, "P", 66600, .004, 2025), _leg("c3", 3, "C", 69400, .003, 2025)]
        self.impact = {"complete": True, "status": "unlinked", "direct": {"contracts": []},
                       "regional": {"contracts": []}}
        self.report = {"as_of": "2024-11-01", "source": "real", "portfolio": {
            "gross_vega": 288500, "positions": self.legs, "impact": self.impact}}

    def test_first_line_and_monthly_evidence(self):
        before = deepcopy(self.report)
        answer = _answer(self.report)
        first = answer.split("\n")[0]
        for term in ("重点关注 12 月空头", "承压", "次年 3 月多头受益"):
            self.assertIn(term, first)
        for term in ("46.59%", "1.5、0.9 个百分点", "0.4、0.3 个百分点", "一升一降",
                     "认沽受益、认购承压", "6 份持仓均未直接命中"):
            self.assertIn(term, answer)
        self.assertLessEqual(len(answer), 250)
        self.assertNotIn("元", answer)
        self.assertEqual(self.report, before)

    def test_other_dates_and_mixed_signs(self):
        rows = [_leg(11, 4, "P", 45, -.002), _leg(12, 4, "C", -60, -.003),
                _leg(13, 6, "P", -30, .002), _leg(14, 7, "C", -80, .004)]
        out = _answer(self.report, rows=rows)
        self.assertTrue(out.startswith("重点关注 7 月空头"))
        self.assertIn("认沽 11 IV 下降 0.2 个百分点，承压", out)
        self.assertIn("认购 12 IV 下降 0.3 个百分点，受益", out)
        self.assertNotIn("4 月持仓承压", out)

    def test_filtered_share_uses_full_and_verified_denominator(self):
        rows = self.legs[2:4]
        out = _answer(self.report, "这组持仓的 Vega 占比多少？", rows=rows)
        self.assertIn("46.59%", out)
        self.assertNotIn("100.00%", out)
        self.report["portfolio"]["gross_vega"] = 222222
        self.assertNotIn("%", _answer(self.report, rows=rows))
        self.report["portfolio"]["gross_vega"] = 288500
        self.legs[0]["vega"] = None
        self.assertNotIn("%", _answer(self.report, rows=rows))

    def test_missing_previous_iv_and_conditional_claim(self):
        short = _leg("B", 1, "C", -20, .012, 2025)
        short.update(previous_iv=None, iv_change=None)
        rows = [short, _leg("A", 1, "P", -35, -.005, 2025),
                _leg("C", 3, "C", 50, -.012, 2025), _leg("D", 3, "P", 60, -.001, 2025)]
        out = _answer(self.report, "这今天发生了吗？", rows, "若 1 月 IV 升、3 月 IV 降，两个月可能同时承压。")
        for text in ("特定条件下", "不能确认", "认购 B 缺少前一交易日 IV",
                     "认沽 A IV 下降 0.5 个百分点，受益", "3 月两份", "均下降", "多头承压"):
            self.assertIn(text, out)
        self.assertNotIn("1 月空头承压", out)
        self.assertIn("需要更正", _answer(self.report, "那今天呢？", rows, "两个到期月同时承压。"))

    def test_hypothesis_cannot_reverse_actual_movements(self):
        rows = [dict(leg, base_iv=leg["iv"], iv=.19) for leg in self.legs[2:]]
        out = _answer(self.report, "今天 12 月和 3 月都承压吗？", rows,
                      "若 12 月上升、3 月下降，两个月同时承压。")
        self.assertIn("特定条件下", out)
        self.assertIn("多头受益", out)
        self.assertNotIn("均下降", out)

    def test_unknown_direction_and_no_active_rows(self):
        bad = [dict(self.legs[0], previous_iv=.8), dict(self.legs[1], vega=None)]
        out = _answer(self.report, "11 月承压吗？", bad)
        self.assertIn("日变化无法核实", out)
        self.assertIn("缺少 Vega", out)
        self.assertNotIn("多头承压", out)
        self.assertIn("缺少可比较", _answer(self.report, rows=[dict(bad[0], quantity=0)]))
        self.assertIn("一阶影响为零", _answer(self.report, rows=[_leg(1, 2, "C", 5, 0)]))

    def test_direct_and_regional_hits_follow_filtered_contracts(self):
        self.impact.update(status="linked", direct={"contracts": ["p2", "p3"]},
                           regional={"contracts": ["c2", "p2"]})
        out = _answer(self.report, rows=self.legs[2:4])
        self.assertIn("p2 直接命中", out)
        self.assertIn("c2 仅与预警区域重合", out)
        self.assertNotIn("p3", out)
        self.assertIn("2 份持仓均未直接命中", _answer(self.report, rows=self.legs[:2]))
        self.impact.update(complete=False)
        self.assertIn("关联无法核实", _answer(self.report, rows=self.legs[:2]))
