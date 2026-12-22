"""M29 只在临时目录与内存中验证日历、收盘价和上交所合约数据。"""
import json
import os
import tempfile
import unittest
from datetime import date
from unittest.mock import patch

import akshare as ak
import httpx
import pandas as pd

from riskapp.market import data_source as source

DAY = "2026-12-17"
MONTHS = ("2612", "2701", "2703", "2706")


def _contracts():
    records = []
    series = [(m, "M") for m in MONTHS] + [("2612", "A")]
    for month, version in series:
        for side, name in (("C", "购"), ("P", "沽")):
            symbol = f"50ETF{name}{int(month[2:])}月"
            records.append({
                "TRADE_DATE": DAY, "SECURITY_ID": str(10000000 + len(records)),
                "CONTRACT_ID": f"510050{side}{month}{version}02700",
                "CONTRACT_SYMBOL": symbol + "2700" if version == "M" else f"XD{symbol}2603A",
                "IMPLC_VOLATLTY": "0.18", "DELTA_VALUE": "0.3" if side == "C" else "-0.7",
                "GAMMA_VALUE": "2", "VEGA_VALUE": "0.06", "THETA_VALUE": "-0.01", "RHO_VALUE": "0",
            })
    return records


def _response(records):
    return httpx.Response(200, json={"result": records}, request=httpx.Request("GET", source._SSE))


class DailySourceTests(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, RISKAPP_DATA_DIR=tmp))
        source.study_dir().mkdir()
        self.calendar = source.study_dir() / "expiry_calendar.json"
        self.calendar.write_text(json.dumps({
            "source": source.CALENDAR_SOURCE,
            "days": [DAY, "2026-12-18", "2026-12-21", "2026-12-23", "2026-12-31"],
        }), encoding="utf-8")
        source._extended_calendar.cache_clear()
        self.addCleanup(source._extended_calendar.cache_clear)
        self.http = self.enterContext(patch.object(httpx, "get", return_value=_response(_contracts())))
        self.refresh = self.enterContext(patch.object(ak, "calendar_trade_date_hist_sina"))
        self.closes = self.enterContext(patch.object(ak, "stock_zh_a_hist_tx"))
        known = {d[:7]: (d, "akshare_option_sse_expire_day_sina")
                 for d in ("2027-01-27", "2027-03-24", "2027-06-23")}
        self.enterContext(patch.object(source, "_known_expiries", return_value=known))
        self.resolve = self.enterContext(patch.object(source.market, "_resolve_expiry", return_value=(None, None)))

    def test_calendar_bounds_and_holiday(self):
        self.assertEqual(source.trading_days(DAY, "2026-12-21"), [DAY, "2026-12-18", "2026-12-21"])
        self.assertEqual(source.trading_days("2026-12-19", "2026-12-20"), [])
        self.assertEqual(source.trading_days("2026-12-21", DAY), [])
        self.refresh.assert_not_called()

    def test_calendar_extension_keeps_research_calendar(self):
        original = self.calendar.read_bytes()
        self.refresh.return_value = pd.DataFrame({"trade_date": [date(2026, 12, 31), date(2027, 1, 4)]})
        self.assertEqual(source.trading_days("2026-12-31", "2027-01-04"), ["2026-12-31", "2027-01-04"])
        self.assertEqual(self.calendar.read_bytes(), original)
        with self.assertRaises(source.PendingData):
            source.trading_days("2026-12-31", "2027-01-05")
        self.refresh.return_value = pd.DataFrame({"trade_date": [date(2027, 1, 5)]})
        with self.assertRaises(ValueError):
            source.trading_days("2026-12-31", "2027-01-05")

    def test_absent_local_calendar_only_fetches_once_per_batch(self):
        self.calendar.unlink()
        self.refresh.return_value = pd.DataFrame({"trade_date": [date.fromisoformat(DAY), date(2026, 12, 18)]})
        self.assertEqual(source.trading_days(DAY, "2026-12-18"), [DAY, "2026-12-18"])
        self.assertEqual(source.trading_days(DAY, DAY), [DAY])
        self.refresh.assert_called_once()
        self.refresh.return_value = pd.DataFrame({"trade_date": [date.fromisoformat(DAY), date(2027, 1, 4)]})
        self.assertEqual(source.trading_days("2027-01-04", "2027-01-04"), ["2027-01-04"])
        self.assertEqual(self.refresh.call_count, 2)

    def test_close_source_retains_missing_days(self):
        self.closes.return_value = pd.DataFrame({"date": [date.fromisoformat(DAY)], "close": ["2.841"]})
        self.assertEqual(source.close_prices(DAY, "2026-12-18"), {DAY: 2.841})
        self.closes.assert_called_once_with(
            symbol="sh510050", adjust="", start_date="20261217", end_date="20261218")

    def test_close_rejects_invalid_records(self):
        for rows in ([(DAY, 0)], [(DAY, float("nan"))], [(DAY, 1), (DAY, 2)], [("2026-12-18", 2)]):
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                self.closes.return_value = pd.DataFrame(rows, columns=["date", "close"])
                source.close_prices(DAY, DAY)
        self.closes.return_value = pd.DataFrame()
        with self.assertRaises(source.PendingData):
            source.close_prices(DAY, DAY)

    def test_close_request_restores_timeout_on_failure(self):
        original = ak.get_timeout()
        self.closes.side_effect = OSError()
        with self.assertRaises(OSError):
            source.close_prices(DAY, DAY)
        self.assertEqual(ak.get_timeout(), original)

    def test_build_only_and_preserve_adjustments_and_missing_values(self):
        records = _contracts()
        records[0]["IMPLC_VOLATLTY"] = 0
        records[1]["GAMMA_VALUE"] = "-"
        self.http.return_value = _response([{"CONTRACT_ID": "510300C2612M02700"}, *reversed(records)])
        doc = source.market_document(DAY, 2.841)
        self.assertEqual(self.http.call_args.kwargs["params"]["trade_date"], "20261217")
        self.assertEqual((doc["source"], doc["as_of"], doc["spot_basis"]), ("real", DAY, source.CLOSE_SOURCE))
        self.assertEqual(doc["quality"]["version_counts"], {"M": 8, "A": 2})
        self.assertEqual(doc["quality"]["iv_nonpositive_count"], 1)
        rows = doc["rows"]
        self.assertIsNone(rows[0]["iv"])
        self.assertIsNone(rows[1]["gamma"])
        self.assertEqual(rows[0]["expiry"], "2026-12-23")
        self.assertEqual(rows[2]["expiry"], "2027-01-27")
        self.assertEqual((rows[0]["strike"], rows[-1]["strike"]), (2.7, 2.603))
        self.assertIsNone(rows[-1]["multiplier"])
        self.assertFalse(source.market._storage().exists())
        self.resolve.assert_not_called()

    def test_invalid_day_or_spot_never_requests_options(self):
        for day, spot in (("2026-12-19", 2.841), (DAY, 0), (DAY, float("inf"))):
            with self.subTest(day=day, spot=spot), self.assertRaises(ValueError):
                source.market_document(day, spot)
        self.http.assert_not_called()

    def test_reject_wrong_day_malformed_or_duplicated_contracts(self):
        for field, value in (("TRADE_DATE", "2026-12-16"), ("SECURITY_ID", "10000000"),
                             ("CONTRACT_ID", "510050bad"), ("CONTRACT_ID", "510050C2612M02700"),
                             ("CONTRACT_SYMBOL", "无行权价")):
            with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                records = _contracts()
                records[-1][field] = value
                self.http.return_value = _response(records)
                source.market_document(DAY, 2.841)

    def test_no_partial_option_chain_or_absent_core_column(self):
        for records in ([], _contracts()[:7], [dict(row, IMPLC_VOLATLTY=0) for row in _contracts()],
                        [dict(row, GAMMA_VALUE=None) for row in _contracts()]):
            with self.subTest(count=len(records)), self.assertRaises(source.PendingData):
                self.http.return_value = _response(records)
                source.market_document(DAY, 2.841)

    def test_reject_unpaired_strike_even_if_all_maturities_have_both_sides(self):
        records = _contracts()
        records[0].update(CONTRACT_ID="510050C2612M02800", CONTRACT_SYMBOL="50ETF购12月2800")
        self.http.return_value = _response(records)
        with self.assertRaises(source.PendingData):
            source.market_document(DAY, 2.841)

    def test_unknown_expiry_delays_publication(self):
        with patch.object(source, "_known_expiries", return_value={}), self.assertRaises(source.PendingData):
            source.market_document(DAY, 2.841)
        self.resolve.assert_called_once()

    @patch("riskapp.market.data_source.time.sleep")
    def test_transport_retry_is_bounded(self, sleep):
        self.http.side_effect = httpx.ConnectTimeout("timeout")
        with self.assertRaises(httpx.ConnectTimeout):
            source.market_document(DAY, 2.841)
        self.assertEqual(self.http.call_count, 2)
        sleep.assert_called_once()
