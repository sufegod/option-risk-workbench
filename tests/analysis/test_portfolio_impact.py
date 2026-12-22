"""持仓影响范围的确定性回归。构造的合约均为模拟示例，不依赖本机行情。"""
import unittest
from copy import deepcopy

from riskapp.analysis.portfolio_risk.impact import analyze, share_text
from riskapp.reports.markdown import _impact_tables


def leg(cid, days, vega, gamma=5, **extra):
    return {
        "contract_id": cid, "quantity": -1 if vega is not None and vega < 0 else 1,
        "days": days, "expiry": f"模拟到期日{days}", "strike": 3, "side": "P",
        "bucket": "近月" if days <= 45 else "远月", "vega": vega, "gamma": gamma,
        "base_iv": .162, "previous_iv": .165, **extra,
    }


def alarm(**features):
    return {"source": "real", "alert_level": 3, "features": features}


def node(*ids, level=3):
    return {"level": level, "location": {"node": "put25", "tenor_days": 60, "contracts": list(ids)}}


class ImpactTests(unittest.TestCase):
    def test_cross_term_net_zero_does_not_erase_risk(self):
        # 近端升、远端降，两端可同时承压。实际到期日分组不能套用标准节点天数。
        legs = [leg("远", 88, 1_000_000), leg("近", 17, -1_000_000)]
        r = analyze(alarm(term_spread={"level": 3, "location": {
            "contracts": ["近", "远"], "short_contracts": ["近"], "long_contracts": ["近", "远"]}}), legs)
        self.assertEqual(r["overall"]["vega"], 0)
        self.assertEqual(r["overall"]["vega_share"], 1)
        self.assertEqual([x["days"] for x in r["terms"]], [17, 88])
        self.assertIn("30、60", legs[1]["links"][0]["basis"])
        self.assertTrue(r["show_terms"])
        text = "".join(r["details"])
        self.assertIn("同时承压", text)
        self.assertIn("净 Vega 为零", text)
        self.assertNotIn("+0.00", r["summary"])
        self.assertNotIn("抵销率", text)
        self.assertNotIn("完全对冲", text)
        self.assertIn("并列最大", text)

    def test_all_positive_levels_and_only_current_wings(self):
        # 包含次级预警及前日合约，整体不可重复累计或混用前日列表。
        market = alarm(iv_deviation=node("a", "b"), rr25_change={"level": 1, "location": {
            "put_contracts": ["b", "c"], "call_contracts": ["d"], "previous_put_contracts": ["e"]}})
        market["triggers"] = ["iv_deviation"]
        previous = deepcopy(market)
        legs = [leg(k, 35, v) for k, v in zip("abcde", [1, -8, 3, 0, 4])]
        legs[3]["quantity"] = 0
        r = analyze(market, legs)
        self.assertEqual(market, previous)
        self.assertEqual([x["count"] for x in r["by_feature"]], [2, 2])
        self.assertEqual(r["overall"]["contracts"], ["a", "b", "c"])
        self.assertEqual(r["overall"]["quantity"], 3)
        self.assertEqual(r["overall"]["vega_share"], 12 / 16)
        self.assertEqual(r["overall"]["vega"], -4)
        self.assertEqual(r["overall"]["top_vega"], "b")
        self.assertEqual(len(legs[1]["links"]), 2)
        self.assertFalse(legs[3]["links"] or legs[4]["links"])
        self.assertIn("认沽翼", "".join(r["details"]))
        self.assertIn("75.00%", "".join(_impact_tables({"impact": r})))

    def test_curvature_center_and_concentration_are_distinct(self):
        legs = [leg("a", 12, 3), leg("b", 12, -4), leg("c", 75, 5)]
        r = analyze(alarm(curvature={"level": 2, "location": {
            "contracts": ["a", "b", "c"], "side": "P", "strike": 3, "expiry": "模拟到期日12"}},
            concentration={"level": 3, "value": .8, "location": {"greek": "gamma", "peaks": {
                "gamma": {"share": .8, "region": "近月"}, "vega": {"share": .68, "region": "远月"}}}}), legs)
        self.assertEqual(r["primary"], "gamma")
        self.assertEqual(r["direct"]["contracts"], ["b"])
        self.assertEqual(r["regional"]["contracts"], ["a", "b"])
        self.assertEqual(r["overall"]["count"], 2)
        self.assertAlmostEqual(r["overall"]["gamma_share"], 2 / 3)
        self.assertFalse(legs[2]["links"])

    def test_missing_observation_does_not_block_unrelated_fields(self):
        legs = [leg("a", 10, -5, previous_iv=None), leg("b", 30, 15, gamma=None)]
        r = analyze(alarm(iv_deviation=node("a")), legs)
        self.assertIsNone(legs[0]["iv_change"])
        self.assertAlmostEqual(legs[1]["iv_change"], -.003)
        self.assertEqual(r["overall"]["gamma"], 5)
        self.assertIsNone(r["overall"]["gamma_share"])
        self.assertEqual(r["overall"]["vega_share"], .25)
        self.assertIn("无法计算自身 IV", "".join(r["details"]))
        legs[1].update(vega=None, multiplier=None)
        r = analyze(alarm(iv_deviation=node("a", "b")), legs)
        self.assertEqual(r["overall"]["count"], 2)
        self.assertIsNone(r["overall"]["vega"])
        self.assertIsNone(r["overall"]["vega_share"])
        self.assertNotIn("同幅上升", "".join(r["details"]))

    def test_status_and_empty_denominator(self):
        legs = [leg("b", 40, 0)]
        market = alarm(iv_deviation=node("a"))
        self.assertEqual(analyze(market, legs)["status"], "unlinked")
        r = analyze(alarm(iv_deviation=node("b")), legs)
        self.assertEqual(r["status"], "linked")
        self.assertIsNone(r["overall"]["vega_share"])
        self.assertEqual(r["overall"]["gamma_share"], 1)
        self.assertEqual(analyze({**alarm(), "alert_level": 0}, legs)["status"], "no_alert")
        self.assertEqual(analyze({**alarm(), "alert_level": None}, legs)["status"], "unknown")
        self.assertEqual(analyze(market, [leg(None, 12, None, None)])["status"], "unknown")
        partial = analyze(market, [leg("a", 10, -5), leg(None, 12, None, None)])
        self.assertFalse(partial["complete"])
        self.assertEqual(partial["overall"]["vega"], -5)
        self.assertIsNone(partial["overall"]["vega_share"])

    def test_missing_trigger_location_suppresses_incomplete_union(self):
        legs = [leg("a", 21, -10), leg("b", 76, 40)]
        market = alarm(iv_deviation=node("a"), term_spread={"level": 1, "location": {}})
        partial = analyze(market, legs)
        self.assertFalse(partial["complete"])
        self.assertIsNone(partial["overall"]["vega_share"])
        self.assertEqual(partial["by_feature"][0]["vega_share"], .2)
        self.assertEqual(partial["overall"]["contracts"], ["a"])
        self.assertIn("已核实", partial["summary"])
        self.assertNotIn("20.00%", partial["summary"])

    def test_region_alias_matches_same_bucket_and_label(self):
        leg_a = leg("a", 21, 4)
        leg_a["region"] = leg_a.pop("bucket")
        r = analyze(alarm(concentration={"level": 3, "value": .8, "location": {"greek": "gamma", "peaks": {
            "gamma": {"share": .8, "region": "近月"}}}}), [leg_a, leg("b", 70, 6)])
        self.assertTrue(r["complete"])
        self.assertEqual(r["label"], "1 份合约落在预警区域")
        self.assertEqual(r["regional"]["gamma_share"], .5)
        self.assertIn("近月", leg_a["links"][0]["basis"])

    def test_direction_quantity_and_small_shares(self):
        market = alarm(iv_deviation=node("a"))
        for q, share in [(-600, "33.67%"), (-1, "0.085%"), (600, "33.67%")]:
            legs = [leg("a", 20, q * 3200, quantity=q), leg("b", 20, -3_782_000)]
            r = analyze(market, legs)
            self.assertEqual(share_text(r["overall"]["vega_share"]), share)
            self.assertEqual(r["overall"]["quantity"], abs(q))
            self.assertIn("同幅上升" if q < 0 else "同幅下降", "".join(r["details"]))
        self.assertEqual(share_text(.0000003), "<0.001%")
        self.assertEqual(share_text(None), "—")
