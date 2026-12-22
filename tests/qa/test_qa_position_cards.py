"""仅用构造数据核对问答提供给模型的持仓事实。"""
from copy import deepcopy
import unittest

from riskapp.qa.calculations.portfolio import position_cards


class PositionCardTests(unittest.TestCase):
    def setUp(self):
        self.call = dict(contract_id="801", expiry="2032-04-28", side="C", quantity=-4, vega=-45,
                         previous_day="2032-03-29", previous_iv=.198, iv=.19, iv_change=-.008,
                         links=[dict(kind="direct", name="RR25 偏斜变化", basis="30 天 25Δ 认购翼")])
        self.put = dict(self.call, contract_id="802", side="P", iv=.21, iv_change=.012, vega=-15,
                        links=[dict(kind="regional", name="截面集中度")])
        self.later = dict(self.call, contract_id="803", expiry="2032-06-23", quantity=1, vega=40, links=[])
        self.book = dict(positions=[self.call, self.put, self.later], gross_vega=100,
                         impact=dict(status="linked", complete=True))
        self.report = dict(as_of="2032-03-30", source="real", portfolio=self.book)

    def test_selected_month_binds_movement_and_link_to_contract(self):
        before = deepcopy(self.report)
        cards = position_cards(self.report, [self.call, self.put])
        self.assertEqual(set(cards), {"L1", "L2", "M1"})
        self.assertIn("4 月认购 801", cards["L1"]["subject"])
        self.assertEqual(cards["L1"]["dir"], "受益")
        self.assertEqual(cards["L2"]["dir"], "承压")
        call = cards["L1"]["values"]
        for key, expected in {"前交易日": "2032-03-29", "方向": "空头", "数量": "4 张", "Vega": "-45",
                              "前日IV": "19.80%", "当日IV": "19.00%", "IV日变": "下降 0.8 个百分点",
                              "直接命中": "RR25 偏斜变化", "占全仓绝对Vega": "45.00%"}.items():
            self.assertEqual(call[key], expected)
        put = cards["L2"]["values"]
        self.assertEqual(put["IV日变"], "上升 1.2 个百分点")
        self.assertEqual(put["直接命中"], "否")
        self.assertEqual(put["区域重合"], "截面集中度")
        self.assertEqual(cards["M1"]["dir"], "分化")
        self.assertEqual(cards["M1"]["values"]["占全仓绝对Vega"], "60.00%")
        self.assertNotIn("803", str(cards))
        self.assertEqual(self.report, before)

    def test_partial_data_does_not_imply_group_direction_or_no_hit(self):
        self.call.update(previous_iv=None)
        self.put.update(links=[])
        self.book.update(gross_vega=1, impact=dict(status="unknown", complete=False))
        cards = position_cards(self.report, self.book["positions"])
        self.assertEqual(cards["L1"]["values"]["前日IV"], "缺失")
        self.assertEqual(cards["L1"]["dir"], "未知")
        self.assertEqual(cards["M1"]["dir"], "未知")
        self.assertEqual(cards["L2"]["values"]["直接命中"], "未知")
        self.assertEqual(cards["L2"]["dir"], "承压")
        self.assertNotIn("占全仓绝对Vega", str(cards))

    def test_missing_vega_keeps_only_verified_iv_movement(self):
        self.put["vega"] = None
        card = position_cards(self.report, [self.put])["L1"]
        self.assertEqual(card["dir"], "未知")
        self.assertEqual(card["values"]["IV日变"], "上升 1.2 个百分点")
        self.put["iv_change"] = -.007
        self.assertEqual(position_cards(self.report, [self.put])["L1"]["values"]["IV日变"], "未知")

    def test_real_evidence_not_overridden_by_scenario(self):
        self.call.update(base_iv=.19, iv=.27, iv_shock=.08)
        self.book.update(scenario_pnl=150, vega_iv_step=None)
        self.book["positions"].append(dict(self.call, contract_id="inactive", quantity=0))
        cards = position_cards(self.report, self.book["positions"])
        self.assertEqual(cards["L1"]["values"]["当日IV"], "19.00%")
        self.assertEqual(cards["L1"]["dir"], "受益")
        self.assertNotIn("inactive", str(cards))
        self.assertEqual(cards["P"]["values"]["Vega 冲击单位"], "未核准")
        self.assertNotIn("元", str(cards))

    def test_simulated_uses_shock_and_archive_pnl(self):
        self.report["source"] = "simulated"
        self.book.update(positions=[self.call], gross_vega=45, scenario_pnl=-4.5, vega_iv_step=.01)
        self.call.update(base_iv=.20, iv=.201, iv_shock=.001)
        cards = position_cards(self.report, [self.call])
        self.assertEqual(cards["L1"]["dir"], "承压")
        self.assertEqual(cards["L1"]["values"]["情景IV冲击"], "上升 0.1 个百分点")
        self.assertNotIn("前日IV", str(cards))
        self.assertEqual(cards["P"]["values"]["模拟情景损益"], "-4.50 元")
        self.book["vega_iv_step"] = None
        self.assertNotIn("元", str(position_cards(self.report, [self.call])))
