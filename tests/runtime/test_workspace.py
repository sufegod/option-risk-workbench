"""用隔离临时库和明确标注的测试行情核对工作台输入、浏览、归档与回放。"""
from datetime import date
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from riskapp.app import app
from riskapp.integrations.mcp.business_tools import assess_market
from riskapp.integrations.mcp.contracts import ToolRequest
from riskapp.runtime.workbench.inputs import freeze, Selection, verify_frozen
from riskapp.market.snapshots import save_snapshot, load_snapshot, list_snapshots
from riskapp.simulation.scenarios import simulated_day

LEFT = {"market":"real", "portfolio":"P02"}


class DeskRoutes(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {"RISKAPP_DATA_DIR":str(root), "RISK_DB_PATH":str(root/"tasks.sqlite3")}))
        self.http = self.enterContext(TestClient(app))
        self.worker = self.enterContext(patch("riskapp.runtime.workbench.tasks.execute_task"))
        self.enterContext(patch("riskapp.runtime.workbench.tasks.check_analysis_tools"))
        self.enterContext(patch("riskapp.runtime.workbench.tasks.provider_status",return_value={"configured":True}))
        # 只在本测试的临时目录模拟行情接口，故意不提供历史，核对降级处理。
        doc = simulated_day(date(2026,11,13),42.7,"normal")
        self.mock_id = save_snapshot(doc)
        doc.update(source="real", provider="【模拟测试】临时行情")
        self.ref = save_snapshot(doc)
        self.base = load_snapshot(self.ref)
        self.body = dict(data_id=self.ref,provider="deepseek",workbench=LEFT)

    def test_clear_and_freeze(self):
        def preview(cfg):
            r = self.http.post("/api/desk/preview",json={"data_id":self.ref, **cfg})
            self.assertEqual(r.status_code,200,r.text[:90])
            return r.json()["risk"]
        initial = preview({})
        left = preview(LEFT)
        other = preview({**LEFT,"portfolio":"P03"})
        self.assertEqual(initial,preview({}))
        self.assertEqual(initial["features"],left["features"])
        self.assertIsNone(left["scenario"])
        self.assertIsNone(other["scenario"])
        self.assertEqual(left["features"], other["features"])
        self.assertIsNone(left["alert_level"])
        self.assertEqual(self.http.get("/api/tasks").json(),[])
        first, choice = freeze(self.base,Selection(**LEFT))
        self.assertEqual(first,freeze(self.base,Selection(**LEFT))[0])
        frozen = load_snapshot(first)
        self.assertEqual(verify_frozen(frozen),self.base)
        self.assertEqual([s["data_id"] for s in list_snapshots(source="real")],[self.ref])
        self.assertNotIn(first,[s["data_id"] for s in self.http.get("/api/samples").json()])
        self.assertEqual(self.http.post("/api/tasks",json={**self.body,"data_id":first}).status_code,422)
        resp = self.http.post("/api/tasks",json=self.body)
        self.assertEqual(resp.status_code,202,resp.text)
        self.worker.assert_awaited_once()
        self.assertEqual(self.worker.await_args.kwargs["data_id"],first)
        self.assertEqual(self.worker.await_args.kwargs["workbench"],choice)
        r = assess_market(ToolRequest(trace_id=resp.json()["trace_id"],source="real",as_of=self.base["as_of"],
                                      tool="risk__assess_market",data_id=first,arguments={"mode":"comprehensive"}))
        for key in ("features","alert_level","triggers","scenario","portfolio","workbench"):
            self.assertEqual(r.payload[key],left[key])
        self.assertEqual(load_snapshot(self.ref),self.base)
        with self.assertRaises(ValueError):
            verify_frozen({**frozen,"spot":3.5})

    def test_invalid_submissions(self):
        for cfg in ({"scenario":"S01"},{"scenario":"S09"},{"scenario":"S02","strength":"high"},
                    {"scenario":"S04"},{"strength":"strong"},{"portfolio":"P09"},{"source":"real"},
                    {"quantities":[1,2]}, {**LEFT,"quantities":[True]*6},{**LEFT,"quantities":[0]*6},
                    {**LEFT,"quantities":[1]*5},{**LEFT,"quantities":[-20000]*6},
                    {**LEFT,"percentile":1}, {**LEFT,"base_data_id":self.ref}):
            with self.subTest(cfg=cfg):
                self.assertEqual(self.http.post("/api/tasks",json={**self.body,"workbench":cfg}).status_code,422)
                self.assertEqual(self.http.post("/api/desk/preview",json={"data_id":self.ref, **cfg}).status_code,422)
        self.assertEqual(self.http.post("/api/tasks",json={**self.body,"data_id":self.mock_id}).status_code,422)
        for url, body in (("/api/tasks",self.body),("/api/desk/preview",dict(data_id=self.ref,**LEFT))):
            self.assertEqual(self.http.post(url,json=body,headers={"Origin":"https://other.invalid"}).status_code,403)
        self.worker.assert_not_called()

    def test_active_browse_filters_and_bounds(self):
        entries = [{"as_of":d,"indicator":k,"level":l,"direction":v} for d,k,l,v in (
            ("2024-01-04","rr25_change",3,"put_wing"),("2024-01-03","rr25_change",2,"call_wing"),
            ("2024-01-02","term_spread",3,"inverted"))]
        with patch("riskapp.analysis.cases.index._read_events",return_value=entries):
            query = "/api/desk/cases"
            get = lambda **params: self.http.get(query,params=params)
            self.assertEqual(get(limit=1,offset=1).json()["items"],[entries[1]])
            self.assertEqual(get(start="2024-01-03",end="2024-01-03").json()["items"],[entries[1]])
            self.assertEqual(get(indicator="rr25_change",direction="put_wing",level=3).json()["items"],[entries[0]])
            self.assertEqual(get(level=1).json()["total"],0)
            for bad in ({"start":"2024-01-02","end":"2024-01-01"},{"direction":"fake"},
                        {"level":4},{"limit":101},{"offset":-1},{"indicator":"bad"}):
                self.assertEqual(get(**bad).status_code,422)
        self.worker.assert_not_called()
