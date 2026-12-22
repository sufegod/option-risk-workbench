"""M41 补充分析只读边界，临时目录中的构造样本不进入行情索引。"""

import os
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

from riskapp.analysis.market_risk import diagnostics as d
from riskapp.market.snapshots import save_snapshot
from riskapp.reports.archive import store_assessment


def quote(cid, strike, iv):
    return dict(contract_id=cid, version="M", expiry="2026-12-23", side="C", strike=strike, iv=iv)


def leg(cid, gamma, bucket="G"):
    return dict(contract_id=cid, quantity=-1 if gamma < 0 else 1, multiplier=10000, gamma=gamma, bucket=bucket)


class Diagnostics(unittest.TestCase):
    def setUp(self):
        storage = tempfile.TemporaryDirectory()
        self.addCleanup(storage.cleanup)
        self.root = Path(storage.name)
        self.enterContext(patch.dict(os.environ, RISKAPP_DATA_DIR=storage.name))
        self.prior = dict(as_of="2026-12-17", underlying="510050", provider="offline-test", source="real",
                          quality={"test": True}, units={"iv": "小数", "strike": "元"},
                          rows=[quote("a", 98, .15), quote("b", 100, .15), quote("c", 101, .15)])
        self.today = dict(self.prior, as_of="2026-12-18", rows=[
            quote("a", 98, .18), quote("b", 100, .10), quote("c", 101, .21)])
        self.peak = dict(greek="gamma", region="G", peaks={"gamma": {"region": "G"}},
                        contracts=["a", "b", "c"])
        self.point = dict(contracts=["a", "b", "c"], strikes=[98, 100, 101], strike=100,
                          expiry="2026-12-23", side="C", ivs=[.18, .10, .21])
        self.positions = [leg("b", -5), leg("a", 5), leg("c", 3), leg("out", -7, "V")]
        self.workbench = dict(portfolio="P05")
        self.record = dict(
            as_of=self.today["as_of"], trace_id="test-local", source="real", workbench=self.workbench,
            provider=self.today["provider"],
            features={"curvature": dict(level=1, location=self.point),
                      "concentration": dict(level=1, location=self.peak)},
            portfolio=dict(source="simulated", market_source="real", positions=self.positions),
            baseline={"end": self.prior["as_of"]}, history_days=[self.prior["as_of"]])

    def feed(self, **edits):
        refs = [save_snapshot(self.prior, index=False)]
        current = dict(self.today, history_ids=refs, workbench=self.workbench)
        record = self.record | dict(data_id=save_snapshot(current), history_ids=refs) | edits
        ref = store_assessment(record)
        return deepcopy({k: v for k, v in record.items() if not k.startswith("history_")} | {"evidence_ref": ref})

    def blocked(self, risk, target):
        status = d.availability(risk, [target])[target]
        self.assertFalse(status["available"] or status["eligible"])
        self.assertTrue(status["reason"])
        with self.assertRaises(d.DiagnosticError) as err:
            d.compute(target, risk)
        self.assertNotIn(str(self.root), str(err.exception))

    def test_two_denominators_abs_tie_order_and_no_mutation(self):
        risk = self.feed()
        original = deepcopy(risk)
        with patch.object(d, "load_snapshot", side_effect=AssertionError("不得回读行情")):
            result = d.compute(d.GAMMA, risk)
        facts = result["facts"]
        self.assertEqual([x["contract_id"] for x in facts["top"]], ["a", "b"])
        self.assertEqual([x["gamma"] for x in facts["top"]], [5, -5])
        self.assertAlmostEqual(facts["regional_share"], 10/13)
        self.assertAlmostEqual(facts["portfolio_share"], 10/20)
        self.assertIn("76.92%", result["summary"])
        self.assertIn("50.00%", result["summary"])
        self.assertEqual(risk, original)

    def test_only_selected_calculates(self):
        risk = self.feed()
        with patch.object(d, "fsum", side_effect=AssertionError("未选中不得排序求和")), \
                patch.object(d, "load_snapshot", side_effect=AssertionError("未登记不得取数")):
            self.assertEqual(d.availability(risk, []), {})
            self.assertTrue(d.availability(risk, [d.GAMMA])[d.GAMMA]["eligible"])
        with self.assertRaises(d.DiagnosticError):
            d.compute("unknown", risk)

    def test_no_level_two_floor_and_explicit_selection(self):
        self.assertTrue(all(v["eligible"] for v in d.availability(self.feed()).values()))
        for feature in self.record["features"].values():
            feature["level"] = 0
        self.assertTrue(all(v["available"] and not v["eligible"] for v in d.availability(self.feed()).values()))
        self.assertNotIn("预警区域", d.compute(d.GAMMA, self.feed())["summary"])
        self.peak.update(greek="vega", region="V", contracts=["out"])
        self.record["features"]["concentration"]["level"] = 3
        self.assertFalse(d.availability(self.feed())[d.GAMMA]["eligible"])
        self.assertIn("Gamma 峰值区域", d.compute(d.GAMMA, self.feed())["summary"])

    def test_zero_quantity_missing_and_partial(self):
        self.positions[0].update(quantity=0, gamma=None)
        status = d.availability(self.feed())[d.GAMMA]
        self.assertTrue(status["available"])
        self.assertFalse(status["eligible"])
        self.assertEqual(d.compute(d.GAMMA, self.feed())["facts"]["regional_count"], 2)
        self.positions[1]["quantity"] = 0
        self.blocked(self.feed(), d.GAMMA)
        self.positions.clear()
        self.blocked(self.feed(), d.GAMMA)

    def test_incomplete_portfolio_blocks_only_gamma(self):
        for changes in (dict(multiplier=None), dict(gamma=None), dict(gamma=True), dict(matched=False),
                        dict(bucket="区域不可用"), dict(contract_id="a"), dict(bucket="G")):
            with self.subTest(**changes):
                self.positions[-1] = leg("out", -7, "V") | changes
                risk = self.feed()
                self.blocked(risk, d.GAMMA)
                self.assertTrue(d.availability(risk)[d.CURVE]["eligible"])

    def test_curvature_weighted_not_mean_or_change_in_maxima(self):
        risk = self.feed()
        with patch("riskapp.market.snapshots.list_snapshots", side_effect=AssertionError("不得查询活动目录")):
            facts = d.compute(d.CURVE, risk)["facts"]
        self.assertAlmostEqual(facts["right_weight"], 2/3)
        self.assertAlmostEqual(facts["center_change_pp"], -5)
        self.assertAlmostEqual(facts["neighbor_change_pp"], 5)
        self.assertAlmostEqual(facts["residual_change_pp"], -10)

    def test_previous_same_triplet_required(self):
        for changes in (dict(side="P"), dict(expiry="2027-01-27"), dict(contract_id="other"),
                        dict(strike=99.5), dict(iv=None), dict(iv=0)):
            with self.subTest(**changes):
                self.prior["rows"][1] = quote("b", 100, .15) | changes
                risk = self.feed()
                self.blocked(risk, d.CURVE)
                self.assertTrue(d.availability(risk)[d.GAMMA]["eligible"])

    def test_archive_checks_only_locked_prior(self):
        risk = self.feed()
        record = d._record(risk)
        facts = d.compute(d.CURVE, risk)["facts"]
        with patch.object(d, "load_snapshot", wraps=d.load_snapshot) as load:
            self.assertTrue(d.match_previous(record, facts))
            load.assert_called_once_with(record["history_ids"][-1])
        for changes in (dict(previous_ivs=[.15, .11, .15]), dict(previous_day="2026-12-16"),
                        dict(previous_data_id=risk["data_id"])):
            self.assertFalse(d.match_previous(record, facts | changes))
        self.assertFalse(d.match_previous(record | {"history_ids": []}, facts))

    def test_missing_quote_cannot_be_skipped_and_duplicate_strike_priority(self):
        self.prior["rows"].append(quote("x", 99, None))
        self.blocked(self.feed(), d.CURVE)
        self.prior["rows"][-1] = dict(quote("001", 100, .3), version="A")
        self.assertEqual(d.compute(d.CURVE, self.feed())["facts"]["previous_ivs"][1], .15)
        self.prior["rows"][-1]["version"] = "M"
        self.blocked(self.feed(), d.CURVE)

    def test_no_prior_slot_substitution_or_mixed_market(self):
        self.blocked(self.feed(history_ids=[None]), d.CURVE)
        for changes in (dict(as_of="2026-12-16"), dict(source="simulated"),
                        dict(provider="other"), dict(units={"iv": "百分数", "strike": "元"})):
            with self.subTest(**changes), patch.dict(self.prior, changes):
                self.blocked(self.feed(), d.CURVE)
        self.record["portfolio"]["market_source"] = "simulated"
        risk = self.feed(source="simulated", simulation={"scenario": "S06"})
        with patch.object(d, "load_snapshot", side_effect=AssertionError("模拟市场不得读取真实历史")):
            self.blocked(risk, d.CURVE)
            self.assertTrue(d.availability(risk)[d.GAMMA]["eligible"])

    def test_tampering_and_file_errors_do_not_leak(self):
        risk = self.feed()
        for edit in (dict(data_id="other"), dict(trace_id="other"), dict(evidence_ref="../abc"),
                     dict(features={}), dict(portfolio={}), dict(source="simulated")):
            with self.subTest(**edit):
                self.blocked(risk | edit, d.GAMMA)
        (self.root / "market" / (risk["data_id"] + ".json")).write_text("{}", encoding="utf8")
        self.blocked(risk, d.CURVE)
        (self.root / "assessments" / (risk["evidence_ref"] + ".json")).write_text("{}", encoding="utf8")
        self.blocked(risk, d.GAMMA)


if __name__ == "__main__":
    unittest.main()
