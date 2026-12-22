"""全期覆盖检查：缺日、缺字段、单日多个快照版本。"""
import csv
import json
import os
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

from riskapp.market.coverage import FIELDS, audit_coverage, coverage, selected_refs
from riskapp.market.snapshots import build_document, save_snapshot


class StudyCoverageTests(unittest.TestCase):
    def test_unrated_interrupts_runs_and_ties_do_not_duplicate_days(self):
        from riskapp.market.coverage import risk_statistics
        events = [{"as_of": str(i), "alert_level": grade,
                   "triggers": ["iv_deviation", "rr25_change"] if grade else []}
                  for i, grade in enumerate((0, 1, 3, None, 3, 0))]
        out = risk_statistics(events)
        self.assertEqual((out["alert_days"], out["rated_days"], out["unrated_days"]), (3, 5, 1))
        self.assertEqual((out["multiple_days"], out["longest_alert_run"]), (3, 2))
        self.assertEqual(out["alerts_per_rated"], .6)
        self.assertEqual(out["trigger_days"]["rr25_change"], 3)

    def test_version_and_source_filter_and_missing_day(self):
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, {"RISKAPP_DATA_DIR": root}):
            row = {key: None for key in FIELDS}
            row.update(contract_id="10000001", side="C", version="M", expiry_month="2022-02",
                       strike=3.0, delta=0.5, iv_raw=0, iv=None, multiplier=10000)
            day = "2022-01-04"
            snap = build_document(day, "real", [row], 3.2, "测试数据", "测试接口")
            latest = save_snapshot(snap)
            # 晚写入的早期格式也不能覆盖已验证的完整版本。
            del snap["quality"]["missing_counts"]["theta"]
            save_snapshot(snap)
            save_snapshot(build_document(day, "simulated", [row], 3.2, "测试", "测试接口"))
            found = selected_refs()
            self.assertEqual(found, {day: latest})
            lost = "2022-01-05"
            output = coverage([day, lost], found, {lost: "源端无数据"})
            self.assertEqual(output["missing_days"], [lost])
            self.assertEqual(output["covered_days"], 1)
            self.assertEqual(output["fields"]["iv"], {"valid": 0, "missing": 1})
            self.assertEqual(output["fields"]["delta"], {"valid": 1, "missing": 0})
            self.assertEqual(output["invalid_nonpositive_iv"], 1)
            data = Path(root) / "study_v5"
            self.assertEqual(json.loads((data / "coverage.json").read_bytes()), output)
            with (data / "coverage.csv").open(encoding="utf-8", newline="") as file:
                lines = list(csv.DictReader(file))
            self.assertEqual([r["status"] for r in lines], ["covered", "missing"])
            self.assertEqual(lines[1]["error"], "源端无数据")
            self.assertEqual(lines[1]["iv_valid"], "")
            with patch("riskapp.market.coverage.study_days", return_value=[day, lost]):
                self.assertEqual(audit_coverage()["contracts"], 1)
                output["fields"]["iv"]["valid"] = 1
                (data / "coverage.json").write_text(json.dumps(output), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "iv"):
                    audit_coverage()

    def test_failed_recovery_probe_stops_before_next_day_and_preserves_existing(self):
        from tools.regression.check_t08 import collect_days
        days = ["2022-01-04", "2022-01-05", "2022-01-06"]
        refs = {days[0]: "existing"}
        errors = {}
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, {"RISKAPP_DATA_DIR": root}), \
             patch("tools.regression.check_t08.trading_calendar", return_value=(date(2022, 1, 5),)), \
             patch("tools.regression.check_t08.collect_real", side_effect=OSError("接口未恢复")) as fetch:
            collect_days(days, refs, errors)
            self.assertEqual(fetch.call_count, 1)
            self.assertEqual(fetch.call_args.args[0], days[1])
            self.assertEqual(refs, {days[0]: "existing"})
            self.assertEqual(errors, {days[1]: "OSError: 接口未恢复"})
