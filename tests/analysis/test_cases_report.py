import json
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from riskapp.integrations.mcp.business_tools import assess_market, get_iv_surface, history_for, save_report, search_cases
from riskapp.integrations.mcp.types import GatewayError
from riskapp.market.snapshots import load_snapshot
from riskapp.analysis.market_risk.assessment import assess
from riskapp.reports.archive import assessment_for, store_assessment
from riskapp.simulation.scenarios import prepare_scenarios
from tools.validation.check_case_order import check_case_order
from tools.regression.check_t05 import SCENARIOS, check_case_rules, request, run_scenario


class CasesAndReportsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        workspace = TemporaryDirectory()
        cls.addClassCleanup(workspace.cleanup)
        cls.root = Path(workspace.name)
        env = patch.dict(os.environ, {"RISKAPP_DATA_DIR": workspace.name})
        env.start()
        cls.addClassCleanup(env.stop)
        cls.refs = prepare_scenarios()

    def test_scenarios_and_report_files(self):
        for name in SCENARIOS:
            with self.subTest(name):
                evidence = run_scenario(name, self.refs[name], "unittest")
                doc = json.loads((self.root / evidence["report_json"]).read_bytes())
                self.assertEqual(doc["evidence_ref"], evidence["evidence_ref"])
                self.assertEqual(doc["case"]["matches"], evidence["case_matches"])
                self.assertEqual(doc["source"], "simulated")
                self.assertTrue((self.root / evidence["report_md"]).is_file())

    def test_cases_filter_merge_rank_and_cap(self):
        result = check_case_rules()
        self.assertEqual([r["as_of"] for r in result["matches"]],
                         ["2026-01-06", "2026-01-12", "2026-01-08"])
        self.assertTrue(all(c["direction"] == "put_wing" for c in result["matches"]))

    def test_case_ties_multiple_triggers_weekend_merge_and_cap(self):
        evidence = check_case_order()
        self.assertTrue(evidence["same_after_reordering"])

    def test_foreign_trace_or_changed_reference_is_rejected(self):
        snap = load_snapshot(self.refs["left"])
        risk = assess_market(request(snap, "task-a", "risk__assess_market")).payload
        report = {"risk": risk, "case": {"status": "no_match", "matches": []},
                  "narrative": "测试。", "model": "test"}
        for tool, handler, args in (("case__search_cases", search_cases, {"risk": risk}),
                                    ("report__save_report", save_report, report)):
            with self.subTest(tool=tool), self.assertRaises(GatewayError):
                handler(request(snap, "task-b", tool, args))
            with self.subTest(tool=tool, ref="different"), self.assertRaises(GatewayError):
                handler(request(load_snapshot(self.refs["right"]), "task-a", tool, args))
        with self.assertRaises(GatewayError):
            get_iv_surface(request(snap, "task-a", "market__get_iv_surface").model_copy(update={"source": "real"}))

    def test_case_status_agrees_with_evidence_and_grade(self):
        def report(snap, trace, risk, status, matches):
            args = {"risk": risk, "case": {"status": status, "matches": matches},
                    "narrative": "测试。", "model": "test"}
            return save_report(request(snap, trace, "report__save_report", args)).payload

        # 每个可接受状态写独立归档；错误状态须由案例证据校验拒绝。
        for scenario, correct, invalid in [
            ("term", "matched", ["no_match", "no_alert", "unevaluable"]),
            ("normal", "no_alert", ["matched", "no_match", "unevaluable", "unavailable"]),
            ("missing", "matched", ["unevaluable", "no_match", "no_alert"]),
        ]:
            with self.subTest(scenario=scenario):
                snap = load_snapshot(self.refs[scenario])
                trace = f"case-status-{scenario}"
                risk_request = request(snap, trace, "risk__assess_market")
                risk = assess_market(risk_request).payload
                matches = search_cases(request(snap, trace, "case__search_cases", {"risk": risk})).payload["matches"]
                self.assertEqual(bool(matches), correct == "matched")
                for status in invalid:
                    with self.subTest(status=status), self.assertRaisesRegex(GatewayError, "案例"):
                        report(snap, trace, risk, status, [])
                if matches:
                    for altered in ([], [{**matches[0], "distance": 1.0}, *matches[1:]]):
                        with self.assertRaisesRegex(GatewayError, "案例"):
                            report(snap, trace, risk, "matched", altered)
                accepted = report(snap, trace, risk, correct, matches)
                self.assertEqual(accepted["report"]["case"], {"status": correct, "matches": matches})
                if scenario == "missing":
                    doc = accepted["report"]
                    self.assertEqual((doc["alert_level"], doc["valid_indicator_count"]), (3, 4))
                    self.assertEqual(doc["missing_indicators"][0]["name"], "concentration")
                    note = doc["limitations"]
                    self.assertIn("Gamma", note["text"])
                    md = (self.root / accepted["report_path"]).with_suffix(".md").read_text(encoding="utf-8")
                    self.assertTrue(md.rstrip().endswith(note["text"].replace("\n", "\n\n")))
                self.assertEqual(accepted, report(snap, trace, risk, correct, matches))

    def test_no_match_outage_and_unrequested_report(self):
        snap = load_snapshot(self.refs["term"])
        source_request = request(snap, "case-template", "risk__assess_market")
        risk = assess_market(source_request).payload
        record = assessment_for(source_request, risk)
        for status in ("no_match", "unavailable", "not_requested"):
            with self.subTest(status=status):
                trace = "case-" + status
                # 无匹配的对照任务使用空历史事件集；宕机/未请求使用有相似事件的原历史。
                override = {"history_events": []} if status == "no_match" else {}
                ref = store_assessment({**record, **override, "trace_id": trace})
                args = {"risk": {"evidence_ref": ref}, "case": {"status": status, "matches": [{}]},
                        "model": "test", "narrative": "测试。"}
                with self.assertRaisesRegex(GatewayError, "案例"):
                    save_report(request(snap, trace, "report__save_report", args))
                args["case"]["matches"] = []
                archived = save_report(request(snap, trace, "report__save_report", args)).payload
                self.assertEqual(archived["report"]["case"], args["case"])
                self.assertEqual(archived["report"]["alert_level"], risk["alert_level"])

    def test_historical_event_replays_at_its_own_date(self):
        snap = load_snapshot(self.refs["term"])
        risk_req = request(snap, "case-past", "risk__assess_market")
        risk = assess_market(risk_req).payload
        cases = search_cases(request(snap, "case-past", "case__search_cases", {"risk": risk})).payload["matches"]
        event = cases[0]
        historical_snapshot = load_snapshot(event["data_id"])
        history = history_for(snap)
        replay = assess(historical_snapshot, [h for h in history if h["as_of"] < event["as_of"]])
        key = event["indicator"]
        self.assertEqual(replay["alert_level"], event["level"])
        self.assertEqual(replay["features"][key]["direction"], event["direction"])
        self.assertEqual(replay["features"][key]["percentile"], event["percentile"])
        self.assertEqual(replay["features"][key]["value"], event["value"])
        self.assertLess(replay["baseline"]["end"], event["as_of"])
        self.assertEqual(len(assessment_for(risk_req, risk)["history_days"]), len(history))

    def test_future_same_day_and_foreign_source_cannot_affect_grade(self):
        snap = load_snapshot(self.refs["left"])
        history = history_for(snap)
        ref = assess(snap, history)
        altered = {**snap, "rows": []}
        extras = [{**altered, "as_of": "2030-01-01"}, altered,
                  {**altered, "source": "real", "as_of": "2020-01-01"}]
        self.assertEqual(assess(snap, history + extras), ref)
        with self.assertRaises(GatewayError):
            history_for({**snap, "history_ids": [snap["data_id"]]})


if __name__ == "__main__":
    unittest.main()
