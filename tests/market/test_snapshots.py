import copy
import os
import tempfile
import unittest
from datetime import date
from unittest.mock import patch

from riskapp.market.snapshots import (_calendar_expiry, _normalize_row, _provider_expiry, _resolve_expiry, _storage, build_document,
                            list_snapshots, load_snapshot, save_snapshot)


def example(code="510050C2201A02950", name="50ETF购1月2912A", iv=0.287):
    return {"合约编码": "10003709", "合约交易代码": code, "合约简称": name,
            "隐含波动率": iv, "Delta": 0.946, "Gamma": 0.479, "Vega": 0.087,
            "Theta": -0.287, "Rho": 0.164}


class MarketTests(unittest.TestCase):
    def test_adjustment_uses_historical_name_and_preserves_missing(self):
        row = _normalize_row(example(iv=0), None, None)
        self.assertEqual(row["strike"], 2.912)
        self.assertIsNone(row["multiplier"])
        self.assertIsNone(row["iv"])
        self.assertEqual(row["iv_raw"], 0.0)
        self.assertIsNone(row["open_interest"])
        ex_date = _normalize_row(example("510050C2312A02400", "XD50ETF购12月2362A"), None, None)
        self.assertEqual(ex_date["strike"], 2.362)
        self.assertIsNone(ex_date["multiplier"])
        standard = _normalize_row(example("510050C2201M02950", "50ETF购1月2950"), None, None)
        self.assertEqual((standard["strike"], standard["multiplier"]), (2.95, 10000))
        self.assertEqual((standard["theta"], standard["rho"]), (-0.287, 0.164))
        doc = build_document("2022-01-04", "simulated", [standard, dict(standard, theta=None)],
                             None, None, "模拟字段测试")
        self.assertEqual(doc["quality"]["missing_counts"]["theta"], 1)
        self.assertEqual(doc["quality"]["missing_counts"]["rho"], 0)
        for key in ("delta", "gamma", "vega", "theta", "rho"):
            self.assertIn("模拟", doc["units"][key])
            self.assertNotIn("接口原值", doc["units"][key])

    def test_expiry_rolls_to_first_trading_day(self):
        cal = tuple(map(date.fromisoformat, ["2024-06-25", "2024-06-27", "2024-06-28"]))
        self.assertEqual(_calendar_expiry(2024, 6, cal), "2024-06-27")
        self.assertIsNone(_calendar_expiry(2024, 7, cal))

    def test_expiry_beyond_calendar_uses_only_valid_provider_result(self):
        cal = (date(2026, 12, 31),)
        for value, expected in [
            ("2027-03-24", ("2027-03-24", "akshare_option_sse_expire_day_sina")),
            (None, (None, None)),
        ]:
            with patch("riskapp.market.snapshots._provider_expiry", return_value=value):
                self.assertEqual(_resolve_expiry(2027, 3, cal), expected)

    def test_expiry_ssl_error_returns_null_date_and_basis(self):
        from requests.exceptions import SSLError
        with patch("riskapp.market.snapshots._provider_expiry", side_effect=SSLError("测试断连")):
            self.assertEqual(_resolve_expiry(2027, 3, (date(2026, 12, 31),)), (None, None))

    def test_expiry_mismatched_month_and_missing_provider_value_return_null(self):
        import pandas as pd
        for invalid in ("2027-06-23", None):
            _provider_expiry.cache_clear()
            with patch("akshare.option_sse_expire_day_sina", return_value=pd.DataFrame({"到期日": [invalid]})):
                self.assertEqual(_resolve_expiry(2027, 3, (date(2026, 12, 31),)), (None, None))
        _provider_expiry.cache_clear()

    def test_snapshot_ids_integrity_and_filter(self):
        row = _normalize_row(example(), None, None)
        doc = build_document("2022-01-04", "simulated", [row], None, None, "测试固定样例")
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, RISKAPP_DATA_DIR=directory):
            first = save_snapshot(doc)
            self.assertEqual(save_snapshot(doc), first)
            changed = copy.deepcopy(doc)
            changed["rows"][0]["gamma"] = 0.6
            second = save_snapshot(changed)
            self.assertNotEqual(first, second)
            self.assertEqual(load_snapshot(first)["rows"][0]["gamma"], 0.479)
            self.assertEqual(len(list_snapshots("2022-01-04", "simulated")), 2)
            self.assertEqual(list_snapshots("2022-01-04", "real"), [])
            (_storage() / f"{first}.json").write_bytes(b"broken")
            with self.assertRaises(ValueError):
                load_snapshot(first)
            with self.assertRaises(ValueError):
                load_snapshot("../invalid")
