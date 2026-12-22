"""验证详情保留原始计数和曲率插值输入，不利用舍入后的分位推算。"""
import unittest
from datetime import date, timedelta

from riskapp.analysis.market_risk.assessment import _day, _rank, _rank_details, _score, FEATURES
from tests.analysis.test_market_risk import make_day


class MetricEvidenceTests(unittest.TestCase):
    def test_strict_rank_excludes_equal_magnitudes_and_missing_values(self):
        hist = [None] * 170 + [0.2] * 325 + [0.5, -0.5, 0.7, -0.7, 0.8]
        self.assertEqual(_rank_details(-.5, hist, magnitude=True), (325 / 330, 330, 325))
        self.assertEqual(_rank(-.5, hist, magnitude=True), (325 / 330, 330))
        self.assertEqual(_rank_details(.5, hist[:-1]), (None, 329, None))
        self.assertEqual(_rank_details(None, hist), (None, 330, None))
        self.assertEqual(_rank_details(.5, [None] * 251 + [.2] * 249), (None, 249, None))

    def test_uneven_strikes_capture_actual_neighbor_weight(self):
        sample = make_day(date(2026, 5, 4), 14)
        for row, iv in zip(sample["rows"], [.12, .41, .23]):
            row["iv"] = iv
        curve = _day(sample)["curvature"]
        l = curve["location"]
        self.assertEqual(l["strikes"], [90, 100, 112])
        self.assertEqual(l["ivs"], [.12, .41, .23])
        self.assertAlmostEqual(l["right_weight"], 10/22)
        self.assertAlmostEqual(l["neighbor_estimate"], .17)
        self.assertAlmostEqual(curve["value"], .24)

    def test_term_evidence_tracks_selected_series_and_non_inversion(self):
        day = date(2026, 5, 5)
        now = _day(make_day(day, 2))
        previous = _day(make_day(day - timedelta(days=1), 1))
        previous["spread"] = 0.
        past = [previous] * 500
        events = [{"features": {key: {"value": .01 if i < 400 else .04,
                                       "change": -.01 if i < 330 else .03 if i < 380 else None}
                                 for key in FEATURES}} for i in range(500)]
        now["spread"] = .02
        term = _score(now, past, events)["features"]["term_spread"]
        self.assertEqual((term["inversion_below_count"], term["inversion_baseline_count"]), (400, 500))
        self.assertEqual((term["change_below_count"], term["change_baseline_count"]), (330, 380))
        self.assertEqual((term["ranking_basis"], term["below_count"], term["baseline_count"]), ("change", 330, 380))
        previous["spread"] = .02
        term = _score(now, past, events)["features"]["term_spread"]
        self.assertEqual((term["ranking_basis"], term["below_count"], term["baseline_count"]), ("spread", 400, 500))
        now["spread"] = previous["spread"] = -.01
        term = _score(now, past, events)["features"]["term_spread"]
        self.assertEqual((term["ranking_basis"], term["percentile"], term["below_count"]), ("spread", 0, None))
        self.assertEqual(term["change_below_count"], 0)
        self.assertIsNone(term["inversion_below_count"])
