"""M35 行情检查与补采。使用临时清单、内存 HTTP 和受控行情。"""
import asyncio
import os
import tempfile
import unittest
from datetime import date
from unittest.mock import call, patch

import httpx
from fastapi import FastAPI

from riskapp.market import live_data as live_market
from riskapp.market import synchronization as market_sync
from riskapp.market import data_source as sync_source
from riskapp.reports.archive import data_root
from riskapp.runtime.workbench.tasks import router

URL = "/api/market-sync"
BASE, FRI, MON, TUE = ("2026-12-17", "2026-12-18", "2026-12-21", "2026-12-22")


def quote(day, price):
    return {"source": "real", "as_of": day, "underlying": "510050", "provider": "隔离测试",
            "spot": price, "units": {"iv": "小数"}, "quality": {"fixture": True},
            "rows": [{"contract_id": "fixture"}]}


class SyncRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, RISKAPP_DATA_DIR=root, RISKAPP_MARKET_SYNC="1"))
        live_market.commit((), [live_market.stage(BASE, 3., quote(BASE, 3.))])
        self.end = self.enterContext(patch.object(market_sync, "closed_through", return_value=date.fromisoformat(MON)))
        self.calendar = self.enterContext(patch.object(
            sync_source, "trading_days", side_effect=lambda a, b: [d for d in (FRI, MON, TUE) if a <= d <= b]))
        self.prices = self.enterContext(patch.object(
            sync_source, "close_prices", return_value=dict.fromkeys((FRI, MON, TUE), 3.)))
        self.download = self.enterContext(patch.object(sync_source, "market_document", side_effect=quote))
        app = FastAPI()
        app.include_router(router)
        self.state = app.state
        self.state.configuration_lock = asyncio.Lock()
        self.state.workers = set()
        self.state.market_sync = market_sync.MarketSync()
        self.client = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8765"))

    async def status(self):
        return (await self.client.get(URL)).raise_for_status().json()

    async def start(self, trigger="open"):
        headers = {"X-Workbench-Action": "sync", "X-Sync-Trigger": trigger}
        return (await self.client.post(URL, headers=headers, json={})).raise_for_status().json()

    async def finish(self):
        await asyncio.wait_for(self.state.market_sync.task, 5)
        return await self.status()

    async def test_open_recover_and_late_tab_share_one_check(self):
        idle = await self.status()
        self.assertEqual((idle["state"], idle["through"], idle["latest"]), ("idle", MON, BASE))
        self.assertTrue(idle["needs_check"])
        self.assertIsNone(idle["checked_through"])
        with patch.dict(os.environ, RISKAPP_MARKET_SYNC="0"):
            self.assertFalse((await self.status())["needs_check"])
        self.calendar.assert_not_called()
        for snapshot in await asyncio.gather(self.start(), self.start("recover")):
            self.assertFalse(snapshot["needs_check"])
        done = await self.finish()
        self.assertEqual((done["state"], done["target"], done["latest"], done["checked_through"]),
                         ("updated", MON, MON, MON))
        self.assertFalse(done["needs_check"])
        await self.start("visible")
        await self.finish()
        self.calendar.assert_called_once_with(FRI, MON)
        self.prices.assert_called_once_with(FRI, MON)
        self.assertEqual(self.download.call_args_list, [call(FRI, 3.), call(MON, 3.)])
        rows = (await self.client.get("/api/samples")).raise_for_status().json()
        self.assertEqual([r["as_of"] for r in rows], [MON, FRI, BASE])

    async def test_weekend_target_and_midnight_during_check(self):
        # 周一打开时只能补到上周五，补采完成前若已跨日，不能误记为已核对周一。
        self.end.return_value = date(2026, 12, 20)

        def midnight(day, price):
            self.end.return_value = date.fromisoformat(MON)
            return quote(day, price)

        self.download.side_effect = midnight
        await self.start()
        done = await self.finish()
        self.assertEqual((done["target"], done["checked_through"], done["through"]), (FRI, "2026-12-20", MON))
        self.assertTrue(done["needs_check"])
        await self.start("visible")
        self.assertEqual((await self.finish())["latest"], MON)
        self.assertEqual(self.prices.call_args_list, [call(FRI, FRI), call(MON, MON)])

    async def test_empty_weekend_is_checked_once(self):
        self.end.return_value = date.fromisoformat(FRI)
        await self.start()
        await self.finish()
        self.end.return_value = date(2026, 12, 20)
        self.calendar.reset_mock()
        for trigger in ("visible", "recover"):
            await self.start(trigger)
            done = await self.finish()
            self.assertFalse(done["needs_check"])
            self.assertEqual((done["target"], done["checked_through"]), (FRI, "2026-12-20"))
        self.calendar.assert_called_once_with("2026-12-19", "2026-12-20")
        self.prices.assert_called_once_with(FRI, FRI)

    async def test_date_gap_cooldown_and_retry(self):
        self.prices.return_value = {MON: 3.}
        await self.start()
        pending = await self.finish()
        self.assertEqual((pending["state"], pending["blocked_day"], pending["latest"]), ("pending", FRI, BASE))
        self.assertTrue(pending["reason"])
        self.assertGreater(pending["retry_after"], 0)
        self.assertFalse(pending["needs_check"])
        self.assertEqual((await self.start("recover"))["state"], "pending")
        self.download.assert_not_called()
        self.state.market_sync.retry_at = 0
        self.assertTrue((await self.status())["needs_check"])
        self.prices.return_value[FRI] = 3.
        await self.start("retry")
        done = await self.finish()
        self.assertEqual(done["latest"], MON)
        self.assertFalse(done["blocked_day"])

    async def test_network_failure_does_not_leak_or_publish_half_a_batch(self):
        self.download.side_effect = [quote(FRI, 3.), TimeoutError("private-query-value")]
        await self.start()
        failed = await self.finish()
        self.assertEqual((failed["state"], failed["blocked_day"], failed["latest"]), ("failed", MON, BASE))
        self.assertTrue(failed["reason"])
        self.assertNotIn("private-query-value", str(failed))
        self.assertFalse(failed["needs_check"])
        self.assertEqual(live_market.live_dates(), (BASE,))

    async def test_local_log_uses_safe_triggers_dates_and_error_category(self):
        log = data_root() / "market_sync.log"
        await self.status()
        self.assertFalse(log.exists())
        self.download.side_effect = TimeoutError("provider-private-detail")
        await self.start("unexpected-header-value")
        await self.finish()
        self.state.market_sync.retry_at = 0
        self.download.side_effect = quote
        await self.start("retry")
        await self.finish()
        text = log.read_text(encoding="utf-8")
        self.assertNotIn("unexpected-header-value", text)
        self.assertNotIn("provider-private-detail", text)
        for field in ("trigger=open", "trigger=retry", f"through={MON}", f"target={MON}",
                      f"blocked={FRI}", "state=failed", "error=TimeoutError", "state=updated", "added=2"):
            self.assertIn(field, text)

    async def test_restart_and_restored_manifest_do_not_inherit_stale_success(self):
        manifest = live_market.manifest_path()
        old = manifest.read_bytes()
        await self.start()
        await self.finish()
        manifest.write_bytes(old)
        self.assertTrue((await self.status())["needs_check"])
        self.state.market_sync = market_sync.MarketSync()
        self.assertTrue((await self.status())["needs_check"])
        await self.start("recover")
        self.assertEqual((await self.finish())["latest"], MON)
