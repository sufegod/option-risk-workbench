"""仅在临时库中用模拟测试行情验证运行期交易日、冻结输入及案例。"""
import hashlib
import os
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from riskapp.analysis.cases import index as case_index
from riskapp.market import coverage
from riskapp.runtime.workbench import inputs as desk
from riskapp.runtime.workbench import api as desk_api
from riskapp.market import live_data as live_market
from riskapp.market import snapshots as market
from riskapp.qa.calculations import history as qa_history
from riskapp.analysis.market_risk import assessment as quant
from riskapp.reports.archive import canonical
from riskapp.simulation.scenarios import simulated_day

BASE = ("2026-11-27", coverage.LAST)
EXTRA = ("2026-12-01", "2026-12-02")


def document(day, scenario="normal"):
    stamp = date.fromisoformat(day)
    item = simulated_day(stamp, stamp.toordinal() / 10, scenario)
    item.update(source="real", provider="【模拟测试】临时行情")
    return item


def stage(day, scenario="normal"):
    doc = document(day, scenario)
    return live_market.stage(day, doc["spot"], doc)


class PublishedDates(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, {"RISKAPP_DATA_DIR": root}))
        self.folder = Path(root) / "study_v5"
        coverage.write_json(self.folder / "calendar.json", {
            "source": coverage.CALENDAR_SOURCE, "start": coverage.FIRST, "end": coverage.LAST, "days": BASE,
        })
        coverage.write_json(self.folder / "history_calendar.json", {"days": BASE})
        self.refs = {day: market.save_snapshot(document(day)) for day in BASE}

    def test_staged_unavailable_then_refresh_without_restarting(self):
        first, second = map(stage, EXTRA)
        other = stage(EXTRA[0], "term")
        base = market.load_snapshot(first["data_id"])
        self.assertEqual(quant.available_calendar(), BASE)
        self.assertEqual(case_index.real_refs(), self.refs)
        with self.assertRaises(ValueError):
            desk.base_and_history(base)
        live_market.commit((), [first])
        self.assertEqual(quant.available_calendar(), BASE + EXTRA[:1])
        self.assertEqual(case_index.real_refs()[EXTRA[0]], first["data_id"])
        with self.assertRaises(ValueError):
            desk.base_and_history(market.load_snapshot(other["data_id"]))
        selection = desk.Selection(portfolio="P02")
        frozen_id, _ = desk.freeze(base, selection)
        frozen = market.load_snapshot(frozen_id)
        self.assertEqual(frozen["history_ids"], list(self.refs.values()))
        live_market.commit(live_market.published(), [second])
        self.assertEqual(quant.available_calendar(), BASE + EXTRA)
        self.assertEqual(quant.study_calendar(), BASE)
        self.assertEqual(coverage.study_days(), list(BASE))
        self.assertEqual(coverage.selected_refs(include_warmup=True), self.refs)
        self.assertEqual(desk.freeze(base, selection)[0], frozen_id)
        self.assertEqual(desk.verify_frozen(frozen), base)
        next_day = market.load_snapshot(second["data_id"])
        self.assertEqual(desk.base_and_history(next_day), (*self.refs.values(), first["data_id"]))
        risk = desk.preview(next_day, selection)["risk"]
        self.assertEqual(risk["portfolio"]["id"], "P02")
        self.assertEqual(risk["baseline"]["end"], EXTRA[0])
        self.assertIsNotNone(risk["features"]["rr25_change"]["value"])

    def test_frozen_history_qa_excludes_report_day_and_future(self):
        params = {"period": "sessions", "count": 2, "operation": "trend", "metrics": ["rr25"]}

        def report(row):
            ref, config = desk.freeze(market.load_snapshot(row["data_id"]), desk.Selection())
            return {"data_id": ref, "as_of": row["as_of"], "source": "real", "workbench": config,
                        "rule_version": quant.RULE_VERSION}

        first, second = map(stage, EXTRA)
        live_market.commit((), [first])
        original = report(first)
        answer = qa_history.history_stats(original, params)
        self.assertEqual([r[0] for r in answer["daily"]], list(BASE))
        with self.assertRaises(ValueError):
            qa_history._window(EXTRA[1], params)
        live_market.commit(live_market.published(), [second])
        self.assertEqual(qa_history.history_stats(original, params), answer)
        current = report(second)
        result = qa_history.history_stats(current, params)
        self.assertEqual([r[0] for r in result["daily"]], [BASE[-1], EXTRA[0]])
        self.assertTrue(qa_history.validate_history_result(current, params, result))
        frozen = {EXTRA[1]: second["data_id"]}
        self.assertEqual(qa_history._supplement(frozen, EXTRA), 1)
        self.assertEqual(frozen[EXTRA[0]], first["data_id"])
        self.assertEqual(qa_history._supplement(self.refs.copy(), EXTRA), 0)

    def test_case_browse_appends_alerts_without_writing_study_index(self):
        # 用模拟交易日序列补足 500 日分位和最早历史观测的 60 日预热。
        end = date.fromisoformat(coverage.LAST)
        days = tuple((end - timedelta(days=i)).isoformat()
                     for i in reversed(range(quant.WINDOW + quant.IV_WINDOW)))
        coverage.write_json(self.folder / "history_calendar.json", {"days": days})
        refs = {d: d for d in days}
        self.enterContext(patch.object(case_index, "_study_refs", return_value=refs))
        self.enterContext(patch.object(case_index, "load_snapshot", side_effect=lambda ref:
                                      {**document(ref), "data_id": ref} if ref in refs else market.load_snapshot(ref)))
        archive = self.folder / case_index.INDEX_FILENAME
        coverage.write_json(archive, {"key": case_index.index_key(days, refs), "items": [],
                                      "digest": hashlib.sha256(canonical([])).hexdigest()})
        saved = archive.read_bytes()
        app = FastAPI()
        app.include_router(desk_api.router)
        http = self.enterContext(TestClient(app))

        def items(**params):
            response = http.get("/api/desk/cases", params=params)
            self.assertEqual(response.status_code, 200, response.text[:300])
            return response.json()["items"]

        first, second = (stage(day, scenario) for day, scenario in zip(EXTRA, ("kink", "term")))
        self.assertFalse(items())
        live_market.commit((), [first])
        initial = items()
        self.assertIn(("curvature", 3), [(r["indicator"], r["level"]) for r in initial])
        self.assertEqual({r["data_id"] for r in initial}, {first["data_id"]})
        live_market.commit(live_market.published(), [second])
        self.assertEqual(items(end=EXTRA[0]), initial)
        self.assertEqual(items()[0]["data_id"], second["data_id"])
        self.assertFalse(items(end=coverage.LAST))
        self.assertEqual(archive.read_bytes(), saved)
