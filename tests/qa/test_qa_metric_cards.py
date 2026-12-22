"""仅用合成的归档字段核对问答指标证据，不请求模型。"""
import json
import unittest
from copy import deepcopy

from riskapp.qa.records.validation import compose
from riskapp.qa.evidence.metrics import metric_cards
from riskapp.qa.orchestrator import _evidence


class MetricCardsTests(unittest.TestCase):
    def setUp(self):
        self.report = {
            "as_of": "2025-03-10", "alert_level": 2, "triggers": ["rr25_change", "term_spread"],
            "valid_indicator_count": 2,
            "calibration": {"window": 100, "rank_comparison": "<", "percentiles": [.9, .95, .99], "iv_window": 40},
            "features": {
                "rr25_change": {
                    "level": 2, "percentile": .96, "baseline_count": 75, "below_count": 72,
                    "current_rr25": -.01234, "previous_rr25": -.02466,
                    "location": {"previous_day": "2025-03-07", "tenor_days": 30, "call_iv": .2, "put_iv": .21234,
                                 "previous_call_iv": .21, "previous_put_iv": .23466, "contracts": ["不展示底稿"]},
                },
                "term_spread": {
                    "level": 2, "percentile": .95, "baseline_count": 80, "below_count": 76,
                    "previous_day": "2025-03-07", "previous_spread": .025, "value": -.01, "ranking_basis": "change",
                    "location": {"short_days": 20, "long_days": 50, "short_atm_iv": .23, "long_atm_iv": .24},
                },
            },
        }

    def test_daily_rr_wings_and_unrounded_change(self):
        original = deepcopy(self.report)
        cards = metric_cards(self.report, ["rr25_change"])
        self.assertEqual(set(cards), {"A", "RR", "RRprev", "RRdiff"})
        self.assertEqual(cards["RR"]["dir"], "认沽较高")
        self.assertEqual(cards["RR"]["values"]["RR25"], "-1.23 个百分点")
        self.assertEqual(cards["RRprev"]["values"]["RR25"], "-2.47 个百分点")
        self.assertEqual(cards["RRprev"]["values"]["交易日"], "2025-03-07")
        self.assertNotIn("2025-03-07", str(cards["RR"]))
        self.assertNotIn("不展示底稿", str(cards))
        self.assertEqual(cards["RRdiff"]["dir"], "上升")
        self.assertEqual(cards["RRdiff"]["values"]["RR25日变"], "+1.23 个百分点")
        self.assertEqual(cards["RRdiff"]["values"]["认购IV日变"], "-1 个百分点")
        self.assertEqual(cards["RRdiff"]["values"]["认沽IV日变"], "-2.23 个百分点")
        self.assertEqual(original, self.report)

    def test_term_and_counts(self):
        cards = metric_cards(self.report, ["term_spread"])
        term = cards["Term"]["values"]
        self.assertEqual(term["定级依据"], "利差日变幅度")
        self.assertEqual(term["近端期限"], "20 天期")
        self.assertEqual(term["远端平值IV"], "24%")
        self.assertEqual(term["历史分位"], "95%")
        self.assertEqual(term["观察窗口"], "100 个交易日")
        self.assertEqual(term["有效样本"], "80 个")
        self.assertEqual(term["严格小于"], "76 个")
        self.assertEqual(cards["Term"]["dir"], "未倒挂")
        self.assertEqual(cards["Termprev"]["dir"], "倒挂")
        self.assertEqual(cards["Termdiff"]["values"]["利差日变"], "-3.5 个百分点")
        self.assertEqual(cards["A"]["values"]["2级门槛"], "95%")
        self.assertEqual(cards["A"]["values"]["主因2"], "期限结构")

    def test_dates_corrections_and_mechanism_in_model_words(self):
        report = dict(self.report, analysis={}, source="real")
        payload, facts = _evidence(report, "3 月 7 日和 3 月 10 日的 RR25 相比，认购是否反超？", "", [])
        self.assertNotIn("模拟持仓", payload["本轮证据"])
        self.assertNotIn("不展示底稿", str(payload))
        items = [
            dict(id="RR", dir="认沽较高", t="没有。3 月 10 日认购 IV 为 20%，仍低于认沽的 21.23%。"),
            dict(id="RRprev", dir="认沽较高", t="3 月 7 日的 RR25 是 −2.47 个百分点。"),
            dict(id="RRdiff", dir="上升", t="认购下降 1 个百分点，认沽下降 2.23 个百分点，所以差值回升了 1.23 个百分点。"),
            dict(id="RR", dir="认沽较高", t="回升不代表认购已经反超。当日差值仍为 -1.23 个百分点。"),
            dict(id="RR", dir="认沽较高", t="也就是说，认购 IV 比认沽低了约 1.23 个百分点。"),
        ]
        wrapped = "```json\n" + json.dumps({"items": items}, ensure_ascii=False) + "\n```"
        self.assertEqual(compose(wrapped, facts, payload["证据卡"]), "\n\n".join(i["t"] for i in items))
        history = [dict(question=payload["问题"], answer=items[0]["t"])]
        more, _ = _evidence(report, "这次回升主要是哪边造成的？", "", history)
        self.assertIn("RRdiff", more["证据卡"])
        self.assertNotIn("Term", more["证据卡"])

    def test_wrong_day_value_and_direction_only_replace_one_item(self):
        cards = metric_cards(self.report, ["rr25_change"])
        for direction, wrong in (("认沽较高", "3 月 7 日的差值为 -1.23 个百分点。"),
                                 ("认沽较高", "3 月 10 日的差值为 -2.47 个百分点。"),
                                 ("认沽较高", "认购 IV 已经超过认沽。"), ("认购较高", "差值已经改变。")):
            valid = "前一交易日的 RR25 为 -2.47 个百分点。"
            reply = [dict(id="RR", dir=direction, t=wrong), dict(id="RRprev", dir="认沽较高", t=valid)]
            stats = {}
            out = compose(json.dumps(reply), ["整段回退"], cards, stats=stats)
            self.assertNotIn(wrong, out)
            self.assertIn(valid, out)
            self.assertIn("-1.23 个百分点", out)
            self.assertEqual(stats, dict(items=2, kept=1, replaced=1, fallback=False))

    def test_selected_features_and_missing_data(self):
        self.report["features"].update({
            "iv_deviation": {"value": -2.5, "location": {"node": "put25", "iv": .22, "median": .3, "tenor_days": 50}},
            "curvature": {"location": {"side": "C", "strike": 2.5, "signed_residual": -.001}},
            "concentration": {"value": .6, "location": {"region": "近端", "greek": "gamma"}},
        })
        self.report["missing_indicators"] = [{"name": "iv_deviation", "reason": "窗口不完整"}]
        cards = metric_cards(self.report, ["iv_deviation", "curvature", "concentration"])
        self.assertEqual(cards["IV"]["values"]["缺口"], "窗口不完整")
        self.assertEqual(cards["IV"]["values"]["位置"], "25Δ 认沽")
        self.assertEqual(cards["IV"]["values"]["常态窗口"], "40 个交易日")
        self.assertNotIn("等级", cards["IV"]["values"])
        self.assertEqual(cards["Curve"]["values"]["类型"], "认购")
        self.assertEqual(cards["Conc"]["values"]["集中占比"], "60%")
        self.assertEqual(metric_cards(self.report, []), {})
        self.assertTrue(all(isinstance(v, str) for card in cards.values() for v in card["values"].values()))

    def test_conflict_never_invents_missing_counts_or_previous_day(self):
        self.report["features"]["rr25_change"].update(previous_rr25=None, below_count=71)
        cards = metric_cards(self.report, ["rr25_change"])
        self.assertNotIn("RRprev", cards)
        self.assertNotIn("RRdiff", cards)
        self.assertNotIn("历史分位", cards["RR"]["values"])
        self.assertIn("不符", cards["RR"]["values"]["缺口"])
