"""真实交易日与独立模拟场景的互斥、隔离、量化一致性及服务边界。"""
from copy import deepcopy
from datetime import date
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import unquote

from fastapi.testclient import TestClient

from riskapp.simulation import workspace as desk_sim
from riskapp.analysis.portfolio_risk import assessment as desk_quant
from riskapp.simulation import market as sim_market
from riskapp.app import app
from riskapp.integrations.mcp.business_tools import assess_market, save_report, search_cases
from riskapp.integrations.mcp.contracts import ToolRequest
from riskapp.runtime.workbench.inputs import Selection
from riskapp.integrations.mcp.types import GatewayError
from riskapp.market.snapshots import list_snapshots, load_snapshot, save_snapshot
from riskapp.reports.interpretation import assemble, prepare_reading
from riskapp.reports.archive import report_directory
from riskapp.simulation.scenarios import simulated_day

LEFT = dict(market="simulated", scenario="S02", strength="strong", portfolio="P02")


class ExclusiveMarkets(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = Path(cls.enterClassContext(tempfile.TemporaryDirectory()))
        cls.enterClassContext(patch.dict(os.environ, {"RISKAPP_DATA_DIR": str(cls.root)}))
        # 仅在测试目录模拟真实路由，严禁写入正式行情或任务库。
        doc = simulated_day(date(2026, 11, 13), .61 * 70, "normal")
        doc.update(source="real", provider="【模拟测试】真实源替身")
        cls.ref = save_snapshot(doc)

    def setUp(self):
        self.enterContext(patch.dict(os.environ, {"RISK_DB_PATH": str(self.root / (self._testMethodName + ".sqlite3"))}))
        self.http = self.enterContext(TestClient(app))
        self.worker = self.enterContext(patch("riskapp.runtime.workbench.tasks.execute_task"))
        self.enterContext(patch("riskapp.runtime.workbench.tasks.check_analysis_tools"))
        self.enterContext(patch("riskapp.runtime.workbench.tasks.provider_status", return_value={"configured": True}))

    def preview(self, spec):
        r = self.http.post("/api/desk/preview", json=spec)
        self.assertEqual(r.status_code, 200, r.text[:200])
        return r.json()

    def test_a_catalog_all_inputs_and_read_only(self):
        before = set((self.root/"market").rglob("*.json"))
        catalog = self.http.get("/api/desk/catalog").json()
        self.assertEqual([x["id"] for x in catalog["scenarios"]], [f"S0{i}" for i in range(1, 9)])
        books = [p["id"] for p in catalog["portfolios"]]
        self.assertEqual(books, [f"P0{i}" for i in range(1, 9)])
        count = 0
        for scene in catalog["scenarios"]:
            sid = scene["id"]
            self.assertEqual(scene["strengths"], ["standard"] if sid in ("S01", "S06") else ["light","medium","strong"])
            for strength in scene["strengths"]:
                source = dict(market="simulated", scenario=sid, strength=strength)
                blank = self.preview(source)
                base = blank["risk"]
                self.assertIsNone(base["portfolio"]["scenario_pnl"])
                self.assertNotIn("budget", base["portfolio"])
                self.assertFalse(base["portfolio"]["positions"])
                self.assertNotIn("history_ids", blank["snapshot"])
                self.assertNotIn("workbench", base)
                self.assertEqual(base["source"], "simulated")
                self.assertIn("【模拟市场】", base["simulation"]["label"])
                self.assertEqual(base["baseline"]["count"], 500)
                self.assertEqual(blank["case"]["status"], "not_requested")
                if sid == "S01":
                    self.assertEqual(base["alert_level"], 0)
                if sid == "S02":
                    self.assertEqual(base["alert_level"], {"light":1,"medium":2,"strong":3}[strength])
                for pid in books:
                    result = self.preview(dict(source, portfolio=pid))
                    risk = result["risk"]
                    self.assertEqual(result["snapshot"]["rows"], blank["snapshot"]["rows"])
                    for key in ("features","alert_level","triggers","baseline","quality_flags"):
                        self.assertEqual(risk[key], base[key])
                    self.assertIn("【模拟持仓】", risk["simulation"]["label"])
                    self.assertIsNotNone(risk["portfolio"]["scenario_pnl"])
                    self.assertEqual(result["case"], blank["case"])
                    count += 1
        self.assertEqual(count, 160)
        self.assertEqual(before, set((self.root/"market").rglob("*.json")))
        self.assertEqual(self.http.get("/api/tasks").json(), [])
        self.worker.assert_not_called()

    def test_conflicting_inputs_blocked_before_task(self):
        for ref, spec in ((self.ref, LEFT), (None, {"market":"real"}), (self.ref, {"scenario":"S02", "strength":"strong"}),
                          (self.ref, {"market":"real","strength":"standard"}), (None, {"market":"simulated","scenario":"S01"}),
                          (None, {"market":"simulated"}), (None, dict(LEFT, scenario="S01")),
                          (None, dict(LEFT, scenario="S09")), (None, dict(LEFT, scenario="S06")),
                          (None, dict(LEFT, quantities=[True]*6)), (None, dict(LEFT, as_of="2026-11-13")),
                          (None, dict(LEFT, portfolio=None, quantities=[1]*6)), (None, dict(LEFT, quantities=[0]*6))):
            with self.subTest(ref=ref, spec=spec):
                for endpoint, body in (("/api/desk/preview", dict(spec, data_id=ref)),
                                       ("/api/tasks", dict(provider="deepseek", data_id=ref, workbench=spec))):
                    self.assertEqual(self.http.post(endpoint, json=body).status_code, 422)
        self.worker.assert_not_called()

    def test_real_preview_read_only_and_legacy_replay(self):
        # 由旧数据结构重建历史归档。当前路由不提供构建旧叠加参数的入口。
        source = load_snapshot(self.ref)
        source.pop("data_id")
        settings = dict(base_data_id=self.ref, version="desk-v1", scenario="S02", strength="strong",
                        portfolio="P02", quantities=None)
        old = save_snapshot(dict(source, workbench=settings, history_ids=[]))
        past = save_snapshot(dict(source, as_of="2021-12-30"))
        simulated = save_snapshot(dict(source, source="simulated"))
        trace_id = "historical-desk-task"
        inputs = dict(data_id=old, as_of=source["as_of"], source="real", workbench=settings)
        result = {"risk":{"workbench":settings, "alert_level":3, "scenario":{"id":"S02"},
                          "portfolio":{"degraded":False}}}
        directory = report_directory(trace_id)
        directory.mkdir(parents=True)
        doc = directory / "report.json"
        doc.write_text(json.dumps(result["risk"]), encoding="utf-8")
        (directory / "report.md").write_text("【模拟叠加】S02 历史样例", encoding="utf-8")
        app.state.traces.start_task(trace_id, inputs, "deepseek")
        app.state.traces.finish_task(trace_id, "completed", report_path=doc.relative_to(self.root).as_posix(), result=result)
        url = "/api/tasks/" + trace_id
        def files():
            return {p.relative_to(self.root):p.read_bytes() for folder in ("market","reports")
                    for p in (self.root/folder).rglob("*") if p.is_file()}
        before = files()
        real = self.preview({"data_id":self.ref,"portfolio":"P02"})["risk"]
        self.assertIsNone(real["workbench"]["strength"])
        self.assertIsNone(real["scenario"])
        self.assertEqual(self.preview({"data_id":self.ref})["risk"]["portfolio"]["positions"],[])
        for ref in (old, past, simulated):
            self.assertEqual(self.http.post("/api/desk/preview",json={"data_id":ref}).status_code,422)
            body = {"provider":"kimi","data_id":ref,"workbench":{"market":"real"}}
            self.assertEqual(self.http.post("/api/tasks",json=body).status_code,422)
        self.assertEqual(self.http.post("/api/tasks",json={"provider":"kimi","data_id":old}).status_code,422)
        self.assertEqual(self.http.get(url).json()["inputs"],inputs)
        self.assertEqual(self.http.get(url + "/report.json").json(),result["risk"])
        replay = self.http.get(url + "/report.md")
        self.assertIn("【模拟叠加】",unquote(replay.headers["content-disposition"]))
        self.assertIn("S02 历史样例",replay.content.decode())
        self.assertEqual(files(),before)
        self.assertEqual(len(self.http.get("/api/tasks").json()),1)
        self.worker.assert_not_called()

    def test_freeze_isolation_budget_and_case(self):
        before = self.preview(LEFT)
        default = next(b["quantities"] for b in desk_sim.catalog()["portfolios"] if b["id"]=="P02")
        self.assertEqual(self.preview(dict(LEFT, quantities=default)), before)
        edited = {**LEFT, "quantities":[-300,-800,-600,-400,1400,100]}
        self.assertEqual(before["risk"]["portfolio"]["status"], "breach")
        self.assertAlmostEqual(before["risk"]["portfolio"]["scenario_pnl"], -285583.50, places=2)
        alt = self.preview(edited)
        self.assertEqual(alt["risk"]["portfolio"]["status"], "normal")
        self.assertEqual(alt["risk"]["features"], before["risk"]["features"])
        self.preview({"market":"real", "portfolio":"P02", "data_id":self.ref})
        self.assertEqual(before, self.preview(LEFT))
        index_before = list_snapshots()
        for spec in (edited, {**LEFT, "portfolio":None}):
            submitted = self.http.post("/api/tasks", json={"provider":"deepseek","workbench":spec})
            self.assertEqual(submitted.status_code, 202)
            job = self.http.get("/api/tasks/" + submitted.json()["trace_id"]).json()
            inp = job["inputs"]
            self.assertEqual(inp["source"], "simulated")
            self.assertNotIn("workbench", inp)
            ref = inp["data_id"]
            self.assertEqual(ref, desk_sim.freeze_simulation(Selection(**spec))[0])
            doc = load_snapshot(ref)
            self.assertEqual(doc["simulation"], inp["simulation"])
            self.assertTrue(all(i.startswith("mkt-simulated-") for i in doc["history_ids"]))
            self.assertNotIn(ref, {s["data_id"] for s in list_snapshots()})
            self.assertEqual(list_snapshots(),index_before)
            self.assertEqual([x["data_id"] for x in list_snapshots(source="real")], [self.ref])
            self.assertEqual(self.http.post("/api/tasks",json={"provider":"deepseek","data_id":ref}).status_code,422)
            req = ToolRequest(trace_id=job["trace_id"], as_of=doc["as_of"], data_id=ref, source="simulated",
                              tool="risk__assess_market")
            with self.assertRaises(GatewayError):
                assess_market(req.model_copy(update={"arguments":{"mode":"portfolio"}}))
            r = assess_market(req).payload
            expected = self.preview(spec)["risk"]
            for key in ("features","alert_level","triggers","simulation","portfolio","baseline"):
                self.assertEqual(expected[key], r[key])
            with self.assertRaises(GatewayError):
                search_cases(req.model_copy(update={"tool":"case__search_cases", "arguments":{"risk":r}}))
            with self.assertRaises(GatewayError):
                save_report(req.model_copy(update={"tool":"report__save_report", "arguments":{
                    "risk":r, "case":{"status":"no_match","matches":[]}}}))
            case = {"status":"not_requested", "matches":[]}
            body, evidence = prepare_reading(r,case,"综合分析",{})
            reading = assemble(r,case,body,evidence,"{}")
            analysis = dict(intent="综合分析", provider="test", requested_model="test", tokens=0, latency_ms=0,
                            model_calls=[], skills=[], skill_reasons={}, reading=reading)
            args = dict(risk=r,case=case,narrative=reading["summary"],analysis=analysis,model="test")
            def archive(**changes):
                return save_report(req.model_copy(update={"tool":"report__save_report",
                                                           "arguments":{**args,**changes}}))
            with self.assertRaisesRegex(GatewayError, "禁止引用"):
                archive(case=dict(case,matches=[{"as_of":"2024-01-04"}]))
            with self.assertRaises(GatewayError):
                archive(analysis={})
            with self.assertRaises(GatewayError):
                archive(narrative="不一致的正文")
            self.assertFalse(report_directory(req.trace_id).exists())
            saved = archive().payload
            path = self.root / saved["report_path"]
            payload = json.loads(path.read_bytes())
            self.assertEqual(payload,saved["report"])
            self.assertEqual(payload["data_id"],ref)
            self.assertEqual(payload["case"],case)
            self.assertEqual(payload["reading"]["summary"],payload["narrative"])
            self.assertNotIn("reading",payload["analysis"])
            md = path.with_suffix(".md").read_text(encoding="utf-8")
            self.assertIn("【模拟市场】",md)
            self.assertIn(payload["narrative"],md)
            self.assertIn(ref,md)
        self.assertEqual(self.worker.await_count, 2)

    def test_history_rejection_and_cache_copy(self):
        source = Selection(**LEFT)
        a = desk_sim.preview_simulation(source)
        b = deepcopy(a)
        a["risk"]["features"]["rr25_change"]["location"]["previous_call_contracts"].clear()
        self.assertEqual(desk_sim.preview_simulation(source),b)
        hist = list(sim_market.generated_history())
        desk_sim.check_history(hist)
        for item in (dict(hist[-1], source="real"), dict(hist[-1], underlying="other"),
                     dict(hist[-1], as_of="2026-11-13"), hist[1], dict(hist[0],as_of="2001-01-03")):
            with self.assertRaises(ValueError):
                desk_sim.check_history([*hist[:-1],item])

    def test_same_contract_prior_iv(self):
        a = load_snapshot(self.ref)
        dates = ("2026-11-11", "2026-11-12", "2026-11-13")
        prior = deepcopy(a)
        prior.update(as_of=dates[1],data_id="prior")
        choice = Selection(portfolio="P02").normalize(self.ref)
        def first():
            return desk_quant.evaluate(a,[prior], choice)["portfolio"]["positions"][0]
        with patch("riskapp.analysis.market_risk.baseline.available_calendar", return_value=dates):
            leg = first()
            self.assertEqual(leg["previous_day"], dates[1])
            self.assertEqual(leg["previous_iv"], leg["base_iv"])
            row = next(x for x in prior["rows"] if x["contract_id"]==leg["contract_id"])
            for key, value in (("expiry","2027-02-01"),("version","A"),("strike",3.4),("iv",None)):
                with patch.dict(row,{key:value}):
                    self.assertIsNone(first()["previous_iv"])
            prior["as_of"]=dates[0]
            self.assertIsNone(first()["previous_iv"])
