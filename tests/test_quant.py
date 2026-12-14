"""量化结果的数值、时间边界与数据不足行为。"""
import copy
import math
import unittest
from datetime import date, timedelta

from riskapp.quant import assess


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
        d = date(2026, 2, 2)
        while len(days) < 41:
            if d.weekday() < 5:
                days.append(make_day(d, len(days)))
            d += timedelta(days=1)
        cls.history, cls.today = days[:-1], days[-1]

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
        self.assertIsNone(clean["alert_level"])
        self.assertIsNone(clean["features"]["concentration"]["value"])
        self.assertIsNotNone(clean["features"]["rr25_change"]["value"])
        real = dict(s, source="real", units={"vega": "接口单位待核验"})
        self.assertIsNone(assess(real, [])["portfolio"]["scenario_pnl"])

    def test_equal_contract_weight_bucket_sum_expiry_day_and_adjustment(self):
        from riskapp.quant import _concentration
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
        self.assertIsNone(out["alert_level"])
        self.assertEqual(out["triggers"], [])
        self.assertIn("missing_iv_deviation", out["quality_flags"])
        gap = assess(self.today, self.history[:-1])
        self.assertIsNone(gap["features"]["rr25_change"]["value"])
        self.assertIsNotNone(gap["features"]["term_spread"]["value"])
        self.assertIsNone(gap["features"]["term_spread"]["change"])
        self.assertIsNone(gap["features"]["term_spread"]["previous_day"])
        self.assertIsNone(gap["alert_level"])
        self.assertEqual(gap["triggers"], [])
        self.assertIn("missing_rr25_change", gap["quality_flags"])
        s["rows"] = [r for r in s["rows"] if r["side"] == "C"]
        sparse = assess(s, hist)
        self.assertIsNone(sparse["features"]["rr25_change"]["value"])
        self.assertIsNone(sparse["features"]["term_spread"]["value"])
        self.assertIsNone(sparse["alert_level"])
        self.assertEqual(sparse["triggers"], [])
        for flag in ("missing_rr25_change", "missing_term_spread"):
            self.assertIn(flag, sparse["quality_flags"])

    def test_one_missing_metric_masks_three_level_wing(self):
        s = copy.deepcopy(self.today)
        for row in s["rows"]:
            if row["side"] == "C" and row["delta"] == .25:
                row["iv"] += .1
        s["rows"][0]["vega"] = None
        out = assess(s, self.history)
        self.assertEqual(out["features"]["rr25_change"]["level"], 3)
        self.assertIsNone(out["features"]["concentration"]["level"])
        self.assertIsNone(out["alert_level"])
        self.assertEqual(out["triggers"], [])
        self.assertEqual(out["quality_flags"], ["missing_concentration"])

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
