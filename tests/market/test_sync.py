"""开页同步、数据边界与发布失败回归。使用隔离目录和受控行情，不访问网络。"""
import asyncio
import os
import tempfile
import threading
import time
import unittest
from concurrent.futures import Future
from datetime import UTC, date, datetime
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from riskapp.market import live_data as live_market
from riskapp.market import synchronization as market_sync
from riskapp.market import data_source as sync_source
from riskapp.market.snapshots import list_snapshots
from riskapp.market.underlying import underlying_close
from riskapp.runtime.workbench.tasks import router

URL = "/api/market-sync"
HEADERS = {"X-Workbench-Action": "sync"}
DAYS = ["2026-12-01", "2026-12-02", "2026-12-03"]


def quote(day, price):
    return {"source": "real", "as_of": day, "underlying": "510050", "provider": "测试",
            "spot": price, "quality": {"fixture": True}, "units": {"iv": "小数"},
            "rows": [{"contract_id": "fixture"}]}


class OpenSyncTests(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, RISKAPP_DATA_DIR=root, RISKAPP_MARKET_SYNC="1"))
        self.end = self.enterContext(patch.object(market_sync, "closed_through", return_value=date(2026, 12, 3)))
        self.calendar = self.enterContext(patch.object(sync_source, "trading_days", return_value=DAYS))
        self.prices = self.enterContext(patch.object(sync_source, "close_prices", return_value=dict.fromkeys(DAYS, 3.)))
        self.download = self.enterContext(patch.object(sync_source, "market_document", side_effect=quote))
        app = FastAPI()
        app.include_router(router)
        self.state = app.state
        self.state.configuration_lock = asyncio.Lock()
        self.state.workers = set()
        self.job = self.state.market_sync = market_sync.MarketSync()
        self.client = self.enterContext(TestClient(app, base_url="http://127.0.0.1:8765"))

    def start(self):
        return self.client.post(URL, headers=HEADERS, json={}).raise_for_status().json()

    def wait(self, *states):
        for _ in range(200):
            snapshot = self.client.get(URL).raise_for_status().json()
            if snapshot["state"] in states:
                return snapshot
            time.sleep(.015)
        self.fail(snapshot)

    def test_no_automatic_calls_from_reads_or_untrusted_input(self):
        self.assertEqual(self.client.get("/api/samples").headers["x-market-sync"], "1")
        self.assertEqual(self.client.get(URL).json()["state"], "idle")
        self.assertEqual(self.client.post(URL).status_code, 403)
        for key, value in (("Origin", "https://other.example"), ("Host", "bad.example")):
            self.assertEqual(self.client.post(URL, headers={**HEADERS, key: value}).status_code, 403)
        self.assertEqual(self.client.post(URL, headers=HEADERS, json={"date": DAYS[0]}).status_code, 422)
        self.assertEqual(self.client.post(URL + "?to=2030", headers=HEADERS).status_code, 422)
        with patch.dict(os.environ, RISKAPP_MARKET_SYNC="0"):
            self.assertNotIn("x-market-sync", self.client.get("/api/samples").headers)
            self.assertEqual(self.start()["state"], "disabled")
        self.calendar.assert_not_called()

    def test_parallel_tabs_active_task_and_restart(self):
        wait = threading.Event()
        busy = Future()
        self.state.workers.add(busy)
        self.download.side_effect = lambda day, price: wait.wait(2) and quote(day, price)
        try:
            self.start()
            self.wait("syncing")
            for _ in range(3):
                self.assertEqual(self.start()["state"], "syncing")
            wait.set()
            self.wait("publishing")
            self.assertFalse(list_snapshots())
            self.assertEqual(self.client.get("/api/samples").json(), [])
            self.assertFalse(live_market.is_public_day(DAYS[0], None))
        finally:
            wait.set()
            busy.set_result(True)
        self.assertEqual(self.wait("updated")["added"], 3)
        self.assertEqual(self.download.call_count, 3)
        self.prices.assert_called_once()
        self.assertEqual(underlying_close(DAYS[-1]), 3.)
        self.assertEqual([d["as_of"] for d in self.client.get("/api/samples").json()], DAYS[::-1])
        self.state.market_sync = market_sync.MarketSync()
        self.start()
        self.assertEqual(self.wait("current")["latest"], DAYS[-1])
        self.calendar.assert_called_once_with(DAYS[0], DAYS[-1])

    def test_gap_does_not_advance_over_missing_day_and_retries_from_gap(self):
        def pending(day, price):
            if day == DAYS[1]:
                raise sync_source.PendingData()
            return quote(day, price)
        self.download.side_effect = pending
        self.start()
        status = self.wait("pending")
        self.assertGreater(status["retry_after"], 0)
        self.assertEqual(live_market.live_dates(), tuple(DAYS[:1]))
        self.assertEqual(self.start()["state"], "pending")
        self.assertEqual(self.download.call_count, 2)
        self.job.retry_at = 0
        self.calendar.return_value = DAYS[1:]
        self.download.side_effect = quote
        self.start()
        self.assertEqual(self.wait("updated")["added"], 2)
        self.calendar.assert_called_with(DAYS[1], DAYS[-1])
        self.assertEqual(live_market.live_dates(), tuple(DAYS))

    def test_missing_close_or_weekend_does_not_fetch_options(self):
        self.prices.return_value = {DAYS[-1]: 2.8}
        self.start()
        self.wait("pending")
        self.job.retry_at = 0
        self.calendar.return_value = []
        self.start()
        self.wait("current")
        self.download.assert_not_called()
        self.assertFalse(live_market.live_dates())

    def test_network_failure_mid_batch_and_recovery(self):
        self.download.side_effect = [quote(DAYS[0], 3.), TimeoutError("private details")]
        self.start()
        self.assertNotIn("private", str(self.wait("failed")))
        self.assertFalse(list_snapshots())
        self.job.retry_at = 0
        self.download.side_effect = quote
        self.start()
        self.assertEqual(self.wait("updated")["added"], 3)
        self.assertEqual(len(list_snapshots()), 3)

    def test_replace_failure_keeps_previous_manifest_and_corruption_does_not_overwrite(self):
        live_market.commit((), [live_market.stage(DAYS[0], 3., quote(DAYS[0], 3.))])
        path = live_market.manifest_path()
        old = path.read_bytes()
        staged = live_market.stage(DAYS[1], 3., quote(DAYS[1], 3.))
        with patch.object(os, "replace", side_effect=PermissionError()), self.assertRaises(PermissionError):
            live_market.commit(live_market.published(), [staged])
        self.assertEqual(path.read_bytes(), old)
        self.assertFalse(live_market.is_public_day(DAYS[1], staged["data_id"]))
        path.write_bytes(b"{}")
        self.start()
        self.wait("failed")
        self.assertEqual(path.read_bytes(), b"{}")
        self.assertEqual(live_market.live_dates(), ())
        self.calendar.assert_not_called()

    def test_unverifiable_data_and_conflicting_writer(self):
        for change in ({"spot": 3.1}, {"source": "simulated"}, {"as_of": DAYS[1]}, {"workbench": {}}):
            with self.assertRaises(ValueError):
                live_market.stage(DAYS[0], 3., {**quote(DAYS[0], 3.), **change})
        with market_sync._writer():
            self.start()
            self.wait("failed")
        self.calendar.assert_not_called()
        self.assertFalse(live_market.live_dates())

    def test_no_quotes_after_last_eligible_day_or_on_retry(self):
        self.end.return_value = date(2026, 11, 30)
        for _ in range(2):
            self.start()
            self.assertEqual(self.wait("current")["added"], 0)
        self.calendar.assert_not_called()
        self.prices.assert_not_called()
        self.download.assert_not_called()

    def test_out_of_bounds_calendar_cannot_request_today(self):
        self.calendar.return_value = DAYS + ["2026-12-04"]
        self.start()
        self.wait("failed")
        self.prices.assert_not_called()

    def test_nontrading_gap_is_current(self):
        self.calendar.return_value = []
        self.start()
        self.wait("current")
        self.prices.assert_not_called()


class CloseTimeTests(unittest.TestCase):
    def test_shanghai_previous_day(self):
        for instant, through in (("2026-12-18T06:59", 17), ("2026-12-18T07:00", 17),
                                 ("2026-12-18T15:59", 17), ("2026-12-18T16:00", 18)):
            self.assertEqual(market_sync.closed_through(datetime.fromisoformat(instant).replace(tzinfo=UTC)),
                             date(2026, 12, through))

    def test_weekend_and_holiday_calendar(self):
        calendar = tuple(date.fromisoformat(day) for day in
                         ("2026-09-30", "2026-10-09", "2026-12-17", "2026-12-18", "2026-12-21"))
        with patch.object(sync_source, "_calendar", return_value=calendar):
            for now, eligible in (("2026-10-09", "2026-09-30"), ("2026-12-18", "2026-12-17"),
                                  ("2026-12-19", "2026-12-18"), ("2026-12-21", "2026-12-18")):
                upper = market_sync.closed_through(datetime.fromisoformat(now + "T09:30+00:00"))
                self.assertEqual(sync_source.trading_days("2026-09-30", upper.isoformat())[-1], eligible)

    def test_insufficient_calendar_is_not_a_holiday(self):
        end = date(2026, 12, 17)
        with patch.object(sync_source, "_extended_calendar", return_value=(date(2026, 12, 16),)) as source:
            with self.assertRaises(sync_source.PendingData):
                sync_source._covering_calendar(end)
            source.cache_clear.assert_called()
