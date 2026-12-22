"""在隔离目录验证模拟接口与业务证据的绑定，全程不访问模型服务。"""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import unquote

from fastapi.testclient import TestClient

from riskapp.simulation import market as sim_market
from riskapp.simulation import regression as sim_regression
from riskapp.app import app
from riskapp.integrations.mcp.business_tools import assess_market, save_report
from riskapp.integrations.mcp.contracts import ToolRequest
from riskapp.integrations.mcp.types import GatewayError
from riskapp.market.snapshots import load_snapshot
from riskapp.reports.archive import report_directory
from riskapp.simulation.api import batch_lock


LEFT = {"scenario": "S02", "strength": "strong", "portfolio": "P02"}
HEDGED = {**LEFT, "quantities": [-300, -800, -600, -400, 1400, 100]}


class SimulationRoutes(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = Path(cls.enterClassContext(tempfile.TemporaryDirectory()))
        cls.enterClassContext(patch.dict(os.environ, {"RISKAPP_DATA_DIR": str(cls.root)}))
        # 首次安装只生成通用模拟历史，之后预览任何组合都不能创建新快照。
        sim_market.market_snapshot("S01")

    def setUp(self):
        self.enterContext(patch.dict(os.environ, {"RISK_DB_PATH": str(self.root / (self._testMethodName + ".sqlite3"))}))
        self.client = self.enterContext(TestClient(app))
        self.worker = self.enterContext(patch("riskapp.runtime.workbench.tasks.execute_task"))
        self.enterContext(patch("riskapp.runtime.workbench.tasks.check_analysis_tools"))
        self.enterContext(patch("riskapp.runtime.workbench.tasks.provider_status", return_value={"configured": True}))

    def post(self, operation, body, status=200, **kw):
        r = self.client.post("/api/simulation/" + operation, json=body, **kw)
        self.assertEqual(r.status_code, status, r.text[:250])
        return r.json()

    def freeze(self, body):
        return self.post("snapshot", body)["data_id"]

    def test_catalog_preview_hedging_and_no_writes(self):
        c = self.client.get("/api/simulation/catalog").json()
        self.assertEqual((c["source"], len(c["scenarios"]), len(c["portfolios"])), ("simulated", 9, 8))
        before = set((self.root / "market").rglob("*.json"))
        standard = self.post("preview", LEFT)
        custom = self.post("preview", HEDGED)
        self.assertTrue(custom["snapshot"]["simulation"]["custom"])
        self.assertNotIn("history_ids", custom["snapshot"])
        self.assertEqual(standard["snapshot"]["rows"], custom["snapshot"]["rows"])
        self.assertEqual(standard["portfolio"]["status"], "breach")
        self.assertEqual(custom["portfolio"]["status"], "normal")
        self.assertGreater(custom["portfolio"]["scenario_pnl"], standard["portfolio"]["scenario_pnl"])
        self.assertEqual(standard, self.post("preview", LEFT))
        self.assertEqual(before, set((self.root / "market").rglob("*.json")))
        self.assertEqual(self.client.get("/api/tasks").json(), [])
        self.worker.assert_not_called()

    def test_freeze_idempotent_and_frozen_input_used_by_task(self):
        fixed = self.freeze(LEFT)
        edited = self.freeze(HEDGED)
        self.assertEqual(fixed, self.freeze(LEFT))
        self.assertEqual(edited, self.freeze(HEDGED))
        self.assertNotEqual(fixed, edited)
        self.assertNotEqual(fixed, self.freeze({**LEFT, "portfolio": "P03"}))
        doc = self.client.get("/api/snapshots/" + edited).json()
        self.assertEqual(doc, load_snapshot(edited))
        self.assertEqual([p["quantity"] for p in doc["positions"]], HEDGED["quantities"])
        self.assertEqual(len(doc["history_ids"]), 650)
        self.assertIn("临时试算", doc["label"])
        self.assertTrue(all(x["data_id"] != edited for x in self.client.get("/api/samples").json()))
        body = {"provider": "deepseek", "data_id": edited}
        self.assertEqual(self.client.post("/api/tasks", json={**body, "simulation": {"custom": False}}).status_code, 422)
        self.assertEqual(self.client.post("/api/tasks", json=body).status_code, 202)
        self.client.get("/api/tasks")
        self.worker.assert_awaited_once()
        self.assertEqual(self.worker.await_args.kwargs["simulation"], doc["simulation"])

    def test_reject_cross_origin_and_invalid_overrides(self):
        self.assertEqual(self.client.post("/api/tasks", json={"provider": "deepseek", "data_id": self.freeze(LEFT)},
                                          headers={"Origin": "https://other.invalid"}).status_code, 403)
        for op, body in (("preview", LEFT), ("snapshot", LEFT), ("regression", {})):
            self.post(op, body, 403, headers={"Origin": "https://other.invalid"})
        for changes in ({"source": "real"}, {"scenario": "S10"}, {"portfolio": "P09"},
                        {"strength": "standard"}, {"scenario": "S01"}, {"budget": 1},
                        {"quantities": [0]*6}, {"quantities": [1]*5}, {"quantities": [True]*6},
                        {"quantities": ["1"]*6}, {"quantities": [10001]*6}, {"quantities": [1.25]*6},
                        {"portfolio": "P08", "quantities": HEDGED["quantities"]}):
            with self.subTest(changes=changes):
                for op in ("preview", "snapshot"):
                    self.post(op, {**LEFT, **changes}, 422)
        self.post("regression", HEDGED, 422)
        with batch_lock:
            self.post("regression", {}, 409)
        self.worker.assert_not_called()

    def test_regression_88_and_independent_expected_perturbation(self):
        baseline = self.post("regression", {})
        self.assertEqual([baseline[k] for k in ("total", "passed", "failed", "false_positives", "false_negatives")],
                         [88, 88, 0, 0, 0])
        self.assertEqual({r["actual"]["level"] for r in baseline["rows"]}, {0, 1, 2, 3})
        self.assertTrue(all(r["actual"]["level"] == 3 for r in baseline["rows"] if r["scenario"] == "S09"))
        self.assertEqual(len({(r["scenario"], r["strength"], r["portfolio"]) for r in baseline["rows"]}), 88)
        self.assertEqual(sum(r["degraded"] for r in baseline["rows"]), 8)
        changed = sim_regression.reference()
        changed["markets"]["S01"]["level"] = 1
        changed["markets"]["S02-strong"]["pnl_yuan"][1] = 0
        with patch.object(sim_regression, "reference", return_value=changed):
            failed = self.post("regression", {})
        self.assertEqual([r["actual"] for r in failed["rows"]], [r["actual"] for r in baseline["rows"]])
        self.assertEqual((failed["failed"], failed["false_negatives"], failed["false_positives"]), (9, 8, 1))
        self.assertEqual(self.client.get("/api/tasks").json(), [])
        self.worker.assert_not_called()

    def test_degraded_archive_and_cross_snapshot_rejection(self):
        body = {"scenario": "S09", "portfolio": "P01"}
        preview = self.post("preview", body)
        ref = self.freeze(body)
        self.assertIn("【降级数据】", preview["snapshot"]["label"])
        self.assertTrue(preview["portfolio"]["degraded"])
        self.assertIsNone(preview["portfolio"]["gamma"])
        request = ToolRequest(trace_id="m08-test", data_id=ref, as_of=preview["snapshot"]["as_of"],
                              source="simulated", tool="risk__assess_market")
        with self.assertRaises(GatewayError):
            assess_market(request.model_copy(update={"source": "real"}))
        risk = assess_market(request).payload
        self.assertEqual(risk["alert_level"], 3)
        self.assertEqual(risk["valid_indicator_count"], 4)
        self.assertEqual(risk["missing_indicators"][0]["name"], "concentration")
        self.assertTrue(risk["simulation"]["check"]["passed"])
        self.assertEqual(risk["quality_flags"], ["missing_concentration"])
        self.assertEqual(risk["portfolio"], preview["portfolio"])
        args = {"risk": risk, "case": {"status": "not_requested", "matches": []},
                "narrative": "【模拟】有效指标中最高等级为 3 级。", "model": "fixture"}
        request = request.model_copy(update={"tool": "report__save_report", "arguments": args})
        with self.assertRaises(GatewayError):
            save_report(request.model_copy(update={"data_id": self.freeze({**body, "portfolio": "P02"})}))
        archived = save_report(request).payload
        saved = archived["report"]
        folder = report_directory(request.trace_id)
        self.assertEqual(saved, json.loads((folder / "report.json").read_bytes()))
        md = (folder / "report.md").read_text(encoding="utf-8")
        for token in ("【模拟数据】", "【模拟持仓】", "【降级数据】", "S09", "P01", ref):
            self.assertIn(token, md)
        store = app.state.traces
        store.queue_task(request.trace_id, {"data_id": ref, "simulation": preview["snapshot"]["simulation"]}, "fixture")
        store.finish_task(request.trace_id, "completed", result={"risk": risk}, report_path=archived["report_path"])
        self.assertTrue(self.client.get("/api/tasks").json()[0]["degraded"])
        for extension in ("md", "json"):
            response = self.client.get(f"/api/tasks/{request.trace_id}/report.{extension}")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.content, (folder / f"report.{extension}").read_bytes())
            name = unquote(response.headers["content-disposition"])
            for marker in ("【模拟测试】", "【降级数据】", "S09", "P01"):
                self.assertIn(marker, name)
        self.worker.assert_not_called()
