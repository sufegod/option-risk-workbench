"""量化结果的数值、时间边界与数据不足行为。"""
import copy
import math
import unittest
from datetime import date, timedelta

from riskapp.analysis.market_risk.assessment import assess, _iv_deviation, _rank, _score, _day, FEATURES


def make_day(day, i):
    rows = []
    base = .23 + .003 * math.sin(i * .43)
    for tenor in (20, 40, 80):
        for side, deltas in (("C", (.75, .5, .25)), ("P", (-.25, -.5, -.75))):
            for strike, delta in zip((90, 100, 112), deltas):
                rows.append({"contract_id": f"{tenor}-{side}-{strike}", "side": side, "version": "M",
                             "expiry": (day + timedelta(days=tenor)).isoformat(), "strike": strike,
                             "delta": delta, "iv": base + .0001 * tenor, "gamma": .1, "vega": .25,
                             "multiplier": 10000, "open_interest": 100})
    return {"data_id": day.isoformat(), "as_of": day.isoformat(), "source": "simulated", "spot": 100,
            "underlying": "510050", "units": {"vega": "模拟每份期权对波动率小数变动 1.0 的敏感度"},
            "positions": [{"contract_id": "20-C-90", "quantity": 2, "iv_shock": .02},
                          {"contract_id": "40-P-100", "quantity": -1, "iv_shock": .01}],
            "rows": rows}


class QuantTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        days = []
        d = date(2024, 2, 2)
        while len(days) < 561:
            if d.weekday() < 5:
                days.append(make_day(d, len(days)))
            d += timedelta(days=1)
        cls.history, cls.today = days[:-1], days[-1]

    def test_iv_60_days_node_specific_39_40_and_mad(self):
        def point(v):
            return (v, ["id"])
        today = {"grid": {(30, "atm"): point(.2), (60, "atm"): point(.9)}}
        # 窗口外的极值不能进入中位数；60D 节点全相等，MAD 为零。
        hist = [{"grid": {(30, "atm"): point(3), (60, "atm"): point(2)}}]
        hist += [{"grid": {(60, "atm"): point(.1)}} for _ in range(60)]
        for i in range(39):
            hist[-i-1]["grid"][(30, "atm")] = point(.1 + i * .001)
        self.assertIsNone(_iv_deviation(today, hist)["value"])
        hist[-40]["grid"][(30, "atm")] = point(.139)
        feature = _iv_deviation(today, hist)
        self.assertEqual(feature["valid_grid_nodes"], 1)
        self.assertEqual(feature["location"]["grid_observations"], 40)
        self.assertAlmostEqual(feature["location"]["median"], .1195)
        self.assertAlmostEqual(feature["location"]["mad"], .01)
        self.assertAlmostEqual(feature["value"], (.2 - .1195) / (.01 * 1.4826))

    def test_499_500_slots_and_249_250_observations(self):
        self.assertEqual(_rank(1., [0.]*499), (None, 499))
        self.assertEqual(_rank(1., [0.]*250+[None]*251), (None, 249))
        self.assertEqual(_rank(1., [0.]*250+[None]*250), (1., 250))
        self.assertEqual(_rank(1., [1.]*499+[1. - 1e-13]), (.002, 500))
        earlier = assess(self.today, self.history[-499:])
        latest = assess(self.today, self.history[-500:])
        self.assertIsNone(earlier["alert_level"])
        self.assertTrue(all(v["percentile"] is None for v in earlier["features"].values()))
        self.assertIsNotNone(latest["alert_level"])
        self.assertEqual(latest["baseline"]["count"], 500)
        self.assertEqual(latest["baseline"]["iv_count"], 60)
        self.assertEqual(latest["baseline"]["start"], self.history[-500]["as_of"])
        self.assertEqual(latest["baseline"]["iv_start"], self.history[-60]["as_of"])

    def test_exact_thresholds_and_term_series_counts(self):
        past = [_day(d) for d in self.history[-500:]]
        today = _day(self.today)
        today["spread"] = .01
        today["curvature"]["value"] = .5
        for below, expected in ((449, 0), (450, 1), (474, 1), (475, 2), (494, 2), (495, 3)):
            events = [{"features": {f: {"value": 0 if i < below else .5, "change": None}
                                    for f in FEATURES}} for i in range(500)]
            for i in range(500):
                term = events[i]["features"]["term_spread"]
                term["value"] = 0 if i < 250 else None
                term["change"] = 0 if i < 249 else None
            output = _score(today, past, events)["features"]
            self.assertEqual(output["curvature"]["level"], expected)
            self.assertEqual(output["term_spread"]["ranking_basis"], "spread")
            self.assertIsNone(output["term_spread"]["change_percentile"])
            self.assertEqual(output["term_spread"]["change_baseline_count"], 249)
            events[249]["features"]["term_spread"].update(change=0, value=None)
            term = _score(today, past, events)["features"]["term_spread"]
            self.assertEqual((term["ranking_basis"], term["baseline_count"]), ("change", 250))
            self.assertIsNone(term["inversion_percentile"])

    def test_missing_days_do_not_extend_slots_or_join_rr(self):
        missing = self.history[-329]["as_of"]
        report = assess(self.today, [d for d in self.history if d["as_of"] != missing],
                        include_observations=True)
        self.assertEqual(report["baseline"]["start"], self.history[-500]["as_of"])
        self.assertEqual(report["features"]["concentration"]["baseline_count"], 499)
        self.assertEqual(report["features"]["rr25_change"]["baseline_count"], 498)
        self.assertIsNone(report["_baseline_events"][-329]["alert_level"])
        self.assertIsNone(report["_baseline_events"][-328]["features"]["term_spread"]["change"])

    def test_historical_values_do_not_change_with_future_inputs(self):
        full = assess(self.today, self.history, include_observations=True)
        for offset in (1, 99, 500):
            old = assess(self.history[-offset], self.history[:-offset])
            saved = full["_baseline_events"][-offset]
            for name in FEATURES:
                self.assertEqual(saved["features"][name]["value"], old["features"][name]["value"])
            self.assertEqual(saved["features"]["term_spread"]["change"], old["features"]["term_spread"]["change"])

    def test_wing_mirrors_and_all_tied_triggers(self):
        for side, delta, direction in (("P", -.25, "put_wing"), ("C", .25, "call_wing")):
            s = copy.deepcopy(self.today)
            for row in s["rows"]:
                if row["side"] == side and row["delta"] == delta:
                    row["iv"] += .10
            out = assess(s, self.history)
            rr = out["features"]["rr25_change"]
            self.assertEqual((out["alert_level"], rr["level"], rr["direction"]), (3, 3, direction))
            self.assertAlmostEqual(abs(rr["value"]), .10)
            self.assertIn("iv_deviation", out["triggers"])
            self.assertIn("rr25_change", out["triggers"])
            self.assertLess(out["baseline"]["end"], s["as_of"])

    def test_curve_residual_and_term(self):
        s = copy.deepcopy(self.today)
        for row in s["rows"]:
            t = int(row["contract_id"].split("-")[0])
            # 各独立曲线先为线性函数，再向 20 日认购中点加入额外凸起。
            row["iv"] = .21 + .001 * row["strike"] + (.12 if t <= 40 else 0)
            if row["contract_id"] == "20-C-100":
                row["iv"] += .03
        out = assess(s, self.history)["features"]
        self.assertAlmostEqual(out["curvature"]["value"], .03)
        self.assertEqual(out["curvature"]["location"]["strikes"], [90, 100, 112])
        self.assertEqual(out["curvature"]["level"], 3)
        term = out["term_spread"]
        self.assertGreater(term["value"], .05)
        self.assertEqual(term["level"], 3)
        self.assertGreater(term["change"], 0)

    def test_concentration_and_portfolio(self):
        s = copy.deepcopy(self.today)
        s["rows"][0]["gamma"] = 200.0
        out = assess(s, self.history)
        peak = out["features"]["concentration"]
        # 20/40 日 × 同一低执行价桶，共四份合约；其他十七份合约 gamma 各为 0.1。
        self.assertAlmostEqual(peak["value"], (200 + 3 * .1) / (200 + 17 * .1))
        self.assertEqual(peak["location"]["greek"], "gamma")
        self.assertEqual(peak["level"], 3)
        self.assertEqual(out["portfolio"]["source"], "simulated")
        self.assertAlmostEqual(out["portfolio"]["scenario_pnl"], 75)
        s["positions"] = []
        self.assertEqual(assess(s, self.history)["alert_level"], out["alert_level"])

    def test_missing_core_no_fake_grade_and_no_lookahead(self):
        s = copy.deepcopy(self.today)
        del s["rows"][0]["gamma"]
        clean = assess(s, self.history)
        future = dict(s, as_of="2026-12-31")
        mixed = assess(s, [future, *self.history, *self.history, self.today,
                           dict(self.history[-1], source="real")])
        self.assertEqual(clean, mixed)
        self.assertEqual(clean["alert_level"], 0)
        self.assertEqual(clean["valid_indicator_count"], 4)
        self.assertIn("Gamma", clean["missing_indicators"][0]["reason"])
        self.assertIsNone(clean["features"]["concentration"]["value"])
        self.assertIsNotNone(clean["features"]["rr25_change"]["value"])
        real = dict(s, source="real", units={"vega": "接口单位待核验"})
        self.assertIsNone(assess(real, [])["portfolio"]["scenario_pnl"])

    def test_equal_contract_weight_bucket_sum_expiry_day_and_adjustment(self):
        from riskapp.analysis.market_risk.assessment import _concentration
        rows = [dict(contract_id="M0", version="M", expiry="today", strike=100, gamma=-2, vega=.1),
                dict(contract_id="M1", version="M", expiry="short", strike=100, gamma=3, vega=.2),
                dict(contract_id="M2", version="M", expiry="far", strike=120, gamma=1, vega=.9),
                dict(contract_id="A1", version="A", expiry="far", strike=120, gamma=900, vega=None),
                dict(contract_id="OLD", version="M", expiry="past", strike=100, gamma=None, vega=None)]
        dates = {"today": 0, "short": 30, "far": 95, "past": -1}
        result = _concentration(rows, dates, 100)
        loc, stats = result["location"], result["coverage"]
        self.assertAlmostEqual(result["value"], 5/6)
        self.assertAlmostEqual(loc["peaks"]["vega"]["share"], .9/1.2)
        self.assertEqual((stats["standard"], stats["valid_standard"], stats["expiry_day_included"],
                          stats["adjusted_excluded"], stats["expired_excluded"]), (4, 3, 1, 1, 1))
        self.assertEqual(loc["contracts"], ["M0", "M1"])
        self.assertEqual(sorted(b["count"] for b in loc["buckets"].values()), [1, 2])
        for replacement in (None, 0, 123456):
            modified = [dict(r, open_interest=replacement, multiplier=replacement) for r in rows]
            self.assertEqual(_concentration(modified, dates, 100), result)
        for field, value, reason in (("vega", None, "invalid_vega"),
                                     ("gamma", float("nan"), "invalid_gamma"),
                                     ("expiry", "invalid", "invalid_expiry"),
                                     ("contract_id", "M1", "missing_or_duplicate_id")):
            modified = [dict(rows[0], **{field: value}), *rows[1:]]
            out = _concentration(modified, dates, 100)
            self.assertIsNone(out["value"])
            self.assertIn(reason, out["coverage"]["issues"])
        zeros = _concentration([dict(r, gamma=0) for r in rows], dates, 100)
        self.assertIn("zero_gamma_total", zeros["coverage"]["issues"])
        self.assertIsNone(_concentration(rows[3:], dates, 100)["value"])

    def test_mad_zero_gap_and_sparse_grid(self):
        s = copy.deepcopy(self.today)
        hist = copy.deepcopy(self.history)
        for d in hist + [s]:
            for row in d["rows"]:
                row["iv"] = .2
        out = assess(s, hist)
        self.assertIsNone(out["features"]["iv_deviation"]["value"])
        self.assertEqual(out["features"]["term_spread"]["level"], 0)
        self.assertEqual(out["alert_level"], 0)
        self.assertIn("MAD", out["missing_indicators"][0]["reason"])
        self.assertEqual(out["triggers"], [])
        self.assertIn("missing_iv_deviation", out["quality_flags"])
        gap = assess(self.today, self.history[:-1])
        self.assertIsNone(gap["features"]["rr25_change"]["value"])
        self.assertIsNotNone(gap["features"]["term_spread"]["value"])
        self.assertIsNone(gap["features"]["term_spread"]["change"])
        self.assertIsNone(gap["features"]["term_spread"]["previous_day"])
        self.assertEqual(gap["alert_level"], 0)
        self.assertIn("当日 RR25 水平可计算", gap["missing_indicators"][0]["reason"])
        self.assertEqual(gap["triggers"], [])
        self.assertIn("missing_rr25_change", gap["quality_flags"])
        s["rows"] = [r for r in s["rows"] if r["side"] == "C"]
        sparse = assess(s, hist)
        self.assertIsNone(sparse["features"]["rr25_change"]["value"])
        self.assertIsNone(sparse["features"]["term_spread"]["value"])
        self.assertEqual(sparse["alert_level"], 0)
        self.assertEqual(sparse["triggers"], [])
        for flag in ("missing_rr25_change", "missing_term_spread"):
            self.assertIn(flag, sparse["quality_flags"])

    def test_one_missing_metric_retains_three_level_wing_and_ties(self):
        s = copy.deepcopy(self.today)
        for row in s["rows"]:
            if row["side"] == "C" and row["delta"] == .25:
                row["iv"] += .1
        s["rows"][0]["vega"] = None
        out = assess(s, self.history)
        self.assertEqual(out["features"]["rr25_change"]["level"], 3)
        self.assertIsNone(out["features"]["concentration"]["level"])
        self.assertEqual(out["alert_level"], 3)
        self.assertEqual(out["triggers"], ["iv_deviation", "rr25_change", "curvature"])
        self.assertEqual(out["quality_flags"], ["missing_concentration"])

    def test_zero_to_five_valid_indicators(self):
        today = _day(self.today)
        past = [_day(s) for s in self.history[-500:]]
        for count in range(6):
            with self.subTest(count=count):
                events = [{"features": {f: {"value": 0 if i < count else None, "change": None}
                                        for i, f in enumerate(FEATURES)}} for _ in range(500)]
                out = _score(today, past, events)
                self.assertEqual(out["valid_indicator_count"], count)
                self.assertEqual([g["name"] for g in out["missing_indicators"]], list(FEATURES[count:]))
                self.assertTrue(all(g["code"] == "insufficient_baseline" for g in out["missing_indicators"]))
                self.assertEqual(out["alert_level"], 3 if count else None)
                self.assertEqual(out["triggers"], [k for k in FEATURES if out["features"][k]["level"] == 3])

    def test_rr25_rejection_details_identify_both_dates_and_side(self):
        prev, snap = copy.deepcopy((self.history[-1], self.today))
        for sample, hi, lo in zip((prev, snap), (.585, .589), (.216, .214)):
            for row in sample["rows"]:
                if row["contract_id"] == "20-C-100":
                    row["delta"] = hi
                if row["contract_id"] == "20-C-112":
                    row["delta"] = lo
        out = assess(snap, [*self.history[:-1], prev])
        self.assertEqual(out["valid_indicator_count"], 4)
        gap, = out["missing_indicators"]
        self.assertEqual(gap["code"], "delta_span")
        self.assertIn("0.35", gap["reason"])
        self.assertEqual([(i["as_of"], i["span"], i["node"]) for i in gap["details"]],
                         [(snap["as_of"], .375, "call25"), (prev["as_of"], .369, "call25")])
        self.assertEqual(out["features"]["iv_deviation"]["valid_grid_nodes"], 5)
        self.assertEqual(out["features"]["iv_deviation"]["excluded_nodes"][0]["node"], "call25")

    def test_missing_expiry_and_outside_delta_are_not_span_rejections(self):
        snap = copy.deepcopy(self.today)
        snap["rows"] = [r for r in snap["rows"] if not r["contract_id"].startswith("20-")]
        out = assess(snap, self.history)
        self.assertEqual([g["code"] for g in out["missing_indicators"]], ["tenor_coverage", "tenor_coverage"])
        snap = copy.deepcopy(self.today)
        for r in snap["rows"]:
            if r["contract_id"] == "20-C-112":
                r["delta"] = .28
        self.assertEqual(assess(snap, self.history)["missing_indicators"][0]["code"], "delta_outside")

    def test_rr25_interpolates_delta_then_constant_30_day_tenor(self):
        history, today = copy.deepcopy(self.history), copy.deepcopy(self.today)
        # 构造两翼在 ±0.2/0.4 两侧，期限 20/40 天分别包夹 30 天。
        # 面为 Delta、期限的线性函数，故可直接写出目标节点的解析值。
        for i, snapshot in enumerate([*history, today]):
            for row in snapshot["rows"]:
                tenor = int(row["contract_id"].split("-")[0])
                side = row["side"]
                magnitude = {.25: .20, .50: .40, .75: .70}[abs(row["delta"])]
                row["delta"] = magnitude * (1 if side == "C" else -1)
                slope = .07 if side == "C" else .04
                offset = (.001 * i + .0003 * tenor) if side == "C" else .0002 * tenor
                row["iv"] = .18 + slope * magnitude + offset
                row["contract_id"] += "-" + snapshot["as_of"]
        obs = assess(today, history)["features"]["rr25_change"]
        loc = obs["location"]
        last = len(history)
        for idx, prefix in ((last, ""), (last-1, "previous_")):
            call = .18 + .07 * .25 + .001 * idx + .0003 * 30
            put = .18 + .04 * .25 + .0002 * 30
            self.assertAlmostEqual(loc[prefix + "call_iv"], call)
            self.assertAlmostEqual(loc[prefix + "put_iv"], put)
            for leg in ("call", "put"):
                ids = loc[prefix + leg + "_contracts"]
                self.assertEqual(len(ids), 4)
                self.assertEqual({int(cid.split("-")[0]) for cid in ids}, {20, 40})
        self.assertAlmostEqual(obs["value"], .001)
        self.assertEqual(loc["previous_day"], history[-1]["as_of"])
        self.assertEqual(loc["tenor_days"], 30)


if __name__ == "__main__":
    unittest.main()
