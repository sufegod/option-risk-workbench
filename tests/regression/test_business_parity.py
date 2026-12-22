"""目录迁移后从原始快照复演。模型调用与网关传输替换为本地受控响应。"""
import asyncio
import unittest

from riskapp.reports.archive import data_root
from tools.validation import compare_business as check


class ComparisonTests(unittest.TestCase):
    def test_differences_include_precision_and_missing_values(self):
        a = {"风险": {"样例": {"等级": 0, "持仓": None}}}
        b = {"风险": {"样例": {"等级": 0.0}}}
        self.assertEqual(check.compare(a, a), [])
        self.assertEqual(check.compare(a, b), ["风险 样例 差异字段 持仓、等级"])


class BusinessParityTests(unittest.TestCase):
    def test_market_grades_positions_and_cases(self):
        root = data_root()
        if not all((root / part).is_file() for part in (
            "scenarios_v4.json", "market/live_dates.json", "study_v5/history_calendar.json"
        )):
            self.skipTest("本机未提供固定样例所需的行情目录。")
        rows = check.business_samples()
        # 与迁移前 0.22.0 的同份输入独立对照，五个等级依次为 IV、RR25、期限、曲率、截面集中度。
        expected = {
            "2024-08-06/P02": ([3, 0, 0, 0, 0], (4540000, -34050000, -4266000), "matched", 1),
            "2024-10-10/P05": ([3, 3, 3, 0, 0], (71000, -3810000, 994000), "matched", 3),
            "2025-11-28/无持仓": ([0, None, 0, 0, 0], (None, None, None), "no_alert", 0),
            "2026-11-30/P01": ([0, 2, 0, 0, 0], (-3100, -84900, 31400), "matched", 2),
            "2026-12-17/P01": ([0, None, 0, 0, 2], (-6400, -140600, 45000), "matched", 3),
            "2026-12-18/P05": ([0, None, 0, 2, 2], (9000, -27884000, 1536500), "matched", 3),
            "S06/P05": ([0, 0, 0, 0, 3], (0, -5096000, -487142.5), "not_requested", 0),
        }
        keys = ["iv_deviation", "rr25_change", "term_spread", "curvature", "concentration"]
        self.assertEqual(set(rows), set(expected))
        for name, (levels, positions, state, count) in expected.items():
            with self.subTest(sample=name):
                row = rows[name]
                self.assertEqual([row["指标"][k]["level"] for k in keys], levels)
                high = max(v for v in levels if v is not None)
                self.assertEqual(row["等级"], high)
                self.assertEqual(row["触发"], [k for k, v in zip(keys, levels, strict=True) if high and v == high])
                self.assertEqual(row["参评数"], 5 - levels.count(None))
                self.assertEqual(row["缺项"], ["rr25_change"] if None in levels else [])
                for field, amount in zip(("delta", "gamma", "vega"), positions, strict=True):
                    self.assertAlmostEqual(row["持仓"][field], amount)
                self.assertEqual((row["案例"]["状态"], len(row["案例"]["匹配"])), (state, count))
        self.assertEqual(rows["S06/P05"]["持仓"]["scenario_pnl"], 0)
        self.assertEqual(rows["2026-12-18/P05"]["关联"], {"curvature": 0, "concentration": 4})
        self.assertEqual(rows["2026-12-17/P01"]["关联"], {"concentration": 0})

    def test_qa_replay_on_two_archives(self):
        if not all((data_root() / "reports" / key / "report.json").is_file() for key in check._ARCHIVES.values()):
            self.skipTest("本机缺少 2026-12-17、2026-12-18 固定问答归档。")
        rows = asyncio.run(check.qa_samples())
        self.assertEqual(set(rows), set(check.QUESTIONS))
        linked = rows["关联后查历史"]
        self.assertEqual(linked["模型阶段"], ["plan", "replan", "explain"])
        self.assertEqual(linked["执行"], ["read", "history"])
        self.assertEqual(linked["综合预警独立对照"], [9, 3])
        for name in ("点名统计", "关联后查历史"):
            req, = rows[name]["调用"]
            self.assertEqual(req["工具"], "case__history_stats")
            self.assertEqual(req["预警天数及事件数"], [7, 2])
            self.assertEqual(req["参数"], {"metrics": ["concentration"], "operation": "alerts",
                                         "period": "sessions", "count": 20})
        for name, book, gamma in [
            ("全仓排序试算", [-50, -50, -200, -200, 150, 150, 100, 100], [-27884000, -16523500]),
            ("全仓对照", [10, 10, -20, -10, 10, 5], [-140600, -92000]),
        ]:
            self.assertEqual(rows[name]["执行"], ["rank", "scenario"])
            req, = rows[name]["调用"]
            self.assertEqual(req["工具"], "risk__scenario_compare")
            self.assertEqual(req["参数"]["quantities"], [book])
            self.assertEqual(req["全仓净Gamma"], gamma)
        self.assertEqual(rows["直接回答"]["执行"], [])
        self.assertEqual(rows["空区域"]["执行"], ["rank"])
        self.assertEqual(rows["空区域"]["停止"], "no_evidence")
        self.assertEqual(rows["空区域"]["调用"], [])
        self.assertEqual(rows["工具拒绝"]["停止"], "partial")
        self.assertIn("重合", rows["工具拒绝"]["回答"])
        self.assertNotIn("7 天", rows["工具拒绝"]["回答"])
