"""Q10、Q11 只读试算。独立模拟数据在内存构造，正式报告只用作逐笔对照。"""
import json
import os
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

from riskapp.runtime.workbench import inputs as desk
from riskapp.analysis.portfolio_risk import assessment as desk_quant
from riskapp.simulation import workspace as desk_sim
from riskapp.market import snapshots as market
from riskapp.analysis.market_risk import assessment as quant
from riskapp.simulation import market as sim_market
from riskapp.agent import skill_loader as skill_catalog
from riskapp.qa.calculations.scenario import (
    scenario_compare,
    scenario_demand,
    scenario_plan,
    scenario_result_issue,
    validate_scenario_params,
    validate_scenario_result,
)

_ROOT = Path(__file__).resolve().parents[2]
_REFERENCE = (_ROOT / "var/reports/d3075056475631a89b044a3d4c2b4a2e2a032b90f0fb894992d5b358f0eb8f3f"
              / "report.json")


_Q8 = "对比S02轻度、中度和重度三种情景，市场预警等级和组合模拟损益分别是多少？"
_Q9 = "如果全部持仓减半，同时将S02调整为重度，与只减仓、只改变冲击强度相比，结果有什么区别？"
_Q10 = "如果不导入持仓，再对比这三种冲击强度呢？"


def _prior(plan, status="answered"):
    return [{"status": status, "usage": {"analysis": {"scenario": plan}}}]


class ScenarioTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.history = {f"h{i}": doc for i, doc in enumerate(sim_market.generated_history())}
        cls.snapshot = desk_sim._make(desk.Selection(market="simulated", scenario="S02", strength="medium",
                                                      portfolio="P02"))
        cls.snapshot.update(data_id="frozen", history_ids=list(cls.history))
        cls.days, cls.events = quant._prepare_baseline(cls.snapshot, list(cls.history.values()))
        cls.report = cls.assess(cls.snapshot)

    @classmethod
    def assess(cls, snap):
        result = quant._assess_current(snap, cls.days, cls.events, "comprehensive", False)
        result.pop("_history_events")
        return result

    def setUp(self):
        self.enterContext(patch.object(market, "save_snapshot", side_effect=AssertionError))
        self.enterContext(patch.object(market, "list_snapshots", side_effect=AssertionError))
        self.enterContext(patch.object(desk_sim, "_refs_key", side_effect=AssertionError))
        self.enterContext(patch.object(desk, "real_refs", side_effect=AssertionError))

    def run_sim(self, question, previous=None, snapshot=None):
        snap = snapshot or self.snapshot
        report = self.assess(snap) if snapshot else self.report
        before = deepcopy((snap, report))
        history = previous if isinstance(previous, list) else _prior(previous)
        params = scenario_plan(question, "", history, report)
        self.assertTrue(params and "clarify" not in params, params)
        with patch.object(market, "load_snapshot", side_effect={**self.history, "frozen": snap}.__getitem__):
            out = scenario_compare(report, params)
        self.assertEqual((snap, report), before)
        for table in out["tables"]:
            self.assertTrue(all(len(row) == len(table["columns"]) for row in table["rows"]))
        json.dumps(out, allow_nan=False)
        self.assertEqual(scenario_result_issue(report, params, out), "")
        return params, out

    @unittest.skipUnless(_REFERENCE.exists(), "本机没有验收标准中的 P01 正式参考归档")
    def test_reference_real_follow_up_and_unsupported_shock(self):
        self.enterContext(patch.dict(os.environ, {"RISKAPP_DATA_DIR": str(_ROOT / "var")}))
        report = json.loads(_REFERENCE.read_bytes())
        before = deepcopy(report)
        first = scenario_plan("1 月两份空头各减半呢？", "", [], report)
        self.assertEqual(first["quantities"], [[10, 10, -10, -10, 10, 10]])
        out = scenario_compare(report, first)
        self.assertTrue(validate_scenario_result(report, first, out))
        self.assertEqual(out["charts"][0]["values"], [31400, 80200])
        self.assertEqual(out["tables"][0]["rows"][1][2:4], [48800, 177800])
        self.assertEqual([row[2] for row in out["tables"][1]["rows"][:3]], [7100, -97600, 121900])
        second = scenario_plan("3 月也减半呢？", "", _prior(first), report)
        both = scenario_compare(report, second)
        self.assertTrue(validate_scenario_result(report, second, both))
        self.assertEqual(both["charts"][0]["values"], [31400, 19250, -29550])
        self.assertEqual(both["charts"][0]["values"], [row[1] for row in both["tables"][0]["rows"]])
        self.assertEqual(scenario_plan("一月空头减半，三月也减半呢？", "", [], report), second)
        self.assertEqual(scenario_plan("那只把3月减半", "", _prior(first), report)["quantities"],
                         second["quantities"][1:])
        third = scenario_plan("再叠加近端 IV 自定义冲击呢？", "", _prior(second), report)
        trial = scenario_compare(report, third)
        self.assertIn("不支持叠加", trial["summary"])
        self.assertEqual(trial["tables"], both["tables"])
        self.assertIn("不能换算", trial["limitations"][0])
        self.assertNotIn("元", trial["summary"])
        self.assertIn("clarify", scenario_plan("叠加近端 IV 冲击", "", [], report))
        with self.assertRaises(ValueError):
            scenario_compare(report, {"scenarios": [{"scenario": "S04", "strength": "light"}]})
        self.assertEqual(report, before)
        self.assertEqual(report, json.loads(_REFERENCE.read_bytes()))

    def test_real_frozen_match_and_invalid_position(self):
        snap = {**self.snapshot, "source": "real", "data_id": "base"}
        for key in ("history_ids", "simulation", "scenario", "positions"):
            del snap[key]
        choice = desk.Selection(portfolio="P01").normalize("base")
        frozen = dict(snap, workbench=choice, history_ids=[], data_id="frozen")
        report = desk_quant.evaluate(snap, [], choice)
        report.update(data_id="frozen")
        before = deepcopy(report)
        query = "30 天两份空头各减至 10 张，再叠加 IV 冲击"
        plan = scenario_plan(query, "", [], report)
        with (patch.object(market, "load_snapshot", return_value=frozen),
              patch.object(desk, "load_snapshot", side_effect={"base": snap}.__getitem__)):
            actual = scenario_compare(report, plan)
            self.assertTrue(validate_scenario_result(report, plan, actual))
            self.assertTrue(plan["unsupported_shock"])
            expected = desk_quant.evaluate(snap, [], dict(choice, quantities=plan["quantities"][0]))
            self.assertEqual(actual["charts"][0]["values"][1], round(expected["portfolio"]["vega"], 2))
            self.assertTrue(validate_scenario_result(report, plan, actual))
            wrong = deepcopy(actual)
            wrong["tables"][2]["rows"][0][3] = -999
            self.assertIn("张数不一致", scenario_result_issue(report, plan, wrong))
            self.assertEqual(report, before)
            for field, value in (("strike", 42), ("expiry", "2026-12-12"), ("side", "C"), ("contract_id", "x")):
                with (self.subTest(field=field), patch.dict(report["portfolio"]["positions"][0], {field: value}),
                      self.assertRaisesRegex(ValueError, "不一致")):
                    scenario_compare(report, plan)
            with self.assertRaises(ValueError):
                scenario_compare(report, {"quantities": [[1]]})

    def test_sim_strong_and_no_portfolio(self):
        plan, out = self.run_sim("比较 S02 的轻、中、重度")
        self.assertEqual(out["charts"][0]["values"], [1, 2, 3])
        self.assertEqual(out["tables"][2]["rows"][2][2], -285583.50)
        self.assertIn("-285,583.50 元", out["summary"])
        _, empty = self.run_sim("那不导入持仓呢？", plan)
        self.assertEqual(empty["tables"], out["tables"][:2])
        self.assertNotIn("元", empty["summary"])
        snap = desk_sim._make(desk.Selection(market="simulated", scenario="S02", strength="medium"))
        snap.update(data_id="frozen", history_ids=list(self.history))
        _, blank = self.run_sim("对比三档强度", snapshot=snap)
        self.assertEqual(blank["tables"], empty["tables"])
        self.assertIn("未导入持仓", blank["summary"])

    def test_original_three_turns(self):
        history = []
        for question, count in ((_Q8, 3), (_Q9, 1), (_Q10, 3)):
            demand = scenario_demand(question, "", history, self.report)
            self.assertEqual((demand["dimension"], demand["requested_count"]), ("strength", count))
            params, out = self.run_sim(question, history)
            self.assertEqual(len(params["scenarios"]), count)
            if question == _Q9:
                self.assertEqual([r[2] for r in out["tables"][2]["rows"]],
                                 [-6616.02, -3308.01, -285583.50, -142791.75])
                wrong = deepcopy(out)
                wrong["records"][1]["books"][1] = deepcopy(wrong["records"][1]["books"][0])
                self.assertFalse(validate_scenario_result(self.report, params, wrong))
            if question == _Q10:
                self.assertEqual(scenario_plan(question.replace("三种冲击强度", "三个档位"),
                                               "", history, self.report), params)
                self.assertTrue(params["without_portfolio"])
                self.assertEqual(params["quantities"], [])
                self.assertEqual(out["charts"][0]["values"], [1, 2, 3])
                self.assertEqual(len(out["tables"]), 2)
                self.assertNotIn("元", out["summary"])
                self.assertTrue(all(r["requested"] and not r["books"] for r in out["records"]))
                self.assertTrue(out["records"][1]["baseline"])
            history.extend(_prior(params))

    def test_comparison_identity(self):
        plan, out = self.run_sim("只比较轻度与重度")
        self.assertEqual([s["strength"] for s in plan["scenarios"]], ["light", "strong"])
        self.assertTrue(out["records"][0]["baseline"])
        self.assertFalse(out["records"][0]["requested"])
        for field, value in (("scenario", "S03"), ("strength", "medium"), ("requested", False)):
            wrong = deepcopy(out)
            wrong["records"][1][field] = value
            self.assertFalse(validate_scenario_result(self.report, plan, wrong))
        missing = deepcopy(out)
        del missing["records"][1]
        self.assertIn("S02 轻度", scenario_result_issue(self.report, plan, missing))
        for table in out["tables"]:
            with patch.dict(table, rows=[table["rows"][0]] * len(table["rows"])):
                self.assertFalse(validate_scenario_result(self.report, plan, out))
        duplicate = deepcopy(out)
        duplicate["records"].append(deepcopy(out["records"][1]))
        self.assertFalse(validate_scenario_result(self.report, plan, duplicate))

    def test_dimension_and_boundaries(self):
        three = scenario_plan(_Q8, "", [], self.report)
        other = scenario_plan("S02、S03、S04 的重度", "", [], self.report)
        self.assertEqual([s["scenario"] for s in other["scenarios"]], ["S02", "S03", "S04"])
        history = _prior(three) + _prior(other)
        self.assertIn("clarify", scenario_plan(_Q10, "", history, self.report))
        self.assertIn("clarify", scenario_plan("这三种呢？", "", history, self.report))
        self.assertEqual(scenario_plan("刚才那组", "", history, self.report), other)
        self.assertEqual(scenario_plan("只比较S02的轻度与重度", "", history, self.report)["scenarios"],
                         three["scenarios"][::2])
        self.assertIn("clarify", scenario_plan("S01 轻中重三档", "", [], self.report))
        for context in ([], _prior(three) + _prior(other, "failed"),
                        _prior(three) + _prior(None),
                        _prior(other) + _prior(None) + _prior(None),
                        [dict(_prior(other)[0], data_id="another")]):
            self.assertIn("clarify", scenario_plan("刚才那组", "", context, self.report))

    def test_count_and_shorthand(self):
        three = scenario_plan(_Q8, "", [], self.report)
        for question in ("S02轻度和重", "S02轻和重呢？", "S02情景轻、重", "只看轻度与重度"):
            with self.subTest(question=question):
                plan = scenario_plan(question, "", [], self.report)
                self.assertEqual(plan["scenarios"], three["scenarios"][::2])
        self.assertEqual(scenario_plan("对比S02情景的轻中重三种冲击强度", "", [], self.report), three)
        history = _prior(three) + _prior(scenario_plan(_Q9, "", [], self.report))
        for question in ("无持仓，三种冲击强度", "如果不导入持仓，再对比这三种呢？"):
            plan = scenario_plan(question, "", history, self.report)
            self.assertEqual(plan, dict(three, without_portfolio=True))

    def test_nearest_market_and_exclusions(self):
        first = _prior(scenario_plan("比较 S03 三个档位", "", [], self.report))
        asked = [{"scenario": "S03", "strength": s} for s in ["light", "strong"]]
        for q in ("那只看轻度和重度呢？", "接着只看轻度与重度", "S03排除中度，只看轻度和重度",
                  "只看S03轻度与重度，不看中度。"):
            self.assertEqual(scenario_plan(q, "", first, self.report)["scenarios"], asked)
        for q in ("S03 不看中度", "S03 对比轻度和重度，不要重度"):
            self.assertIn("clarify", scenario_plan(q, "", first, self.report))
        bad = {"status": "answered", "question": "比较 S01 三档", "usage": {"analysis": {}}}
        self.assertIn("clarify", scenario_plan("刚才那组呢？", "", first + [bad], self.report))
        self.assertIn("clarify", scenario_plan("那只看轻度和重度呢？", "", first + [bad], self.report))

    def test_sim_adjustment_and_joint_shock(self):
        with patch.object(quant, "_prepare_baseline", side_effect=AssertionError):
            _, adjusted = self.run_sim("只改持仓，第 5 腿改为 1400 张")
        self.assertEqual(adjusted["charts"][0]["values"], [2])
        self.assertEqual(adjusted["tables"][1]["rows"][0][1:],
                         [self.report["features"][k]["value"] for k in quant.FEATURES])
        _, both = self.run_sim("第五笔由300张改为1400张，同时将 S02 改为重度呢？")
        rows = both["tables"][2]["rows"]
        self.assertEqual(len(rows), 4)
        self.assertEqual(rows[:2], adjusted["tables"][2]["rows"])
        self.assertEqual(rows[2][2], -285583.5)
        expected = self.assess(desk_sim._make(desk.Selection(market="simulated", scenario="S02", strength="strong",
                                                              portfolio="P02",
                                                              quantities=[-300, -800, -600, -400, 1400, 100])))
        self.assertEqual(rows[3][2], round(expected["portfolio"]["scenario_pnl"], 2))
        self.assertAlmostEqual(rows[3][4], rows[3][2] - rows[1][2], delta=.01)
        self.assertEqual(both["tables"][-1]["rows"][4][-2:], [300, 1400])

    def test_invalid_or_ambiguous_requests(self):
        for question in ("30天空头减到10张", "第 20 腿减半", "第 1 腿改为 10001 张", "第 2 腿减仓 1000 张",
                         "S04 自定义 IV 冲击上涨 3 个百分点", "换成 S06 重度", "第一笔改为 30 张并保存",
                         "36天持仓减半", "把近月持仓减半", "第一笔改为 0.5 张", "99 月减半"):
            with self.subTest(question=question):
                result = scenario_plan(question, "", [], self.report)
                self.assertTrue(result and "clarify" in result, result)
        for question in ("为什么 RR25 是 2 级？", "这次模拟的损益怎么算的？", "这个冲击单位对吗？",
                         "假设 12 月持仓的 IV 都上升，明年 3 月持仓的 IV 都下降，这两组会同时承压吗？今天真的出现了吗？"):
            self.assertIsNone(scenario_plan(question, "把全部持仓减半并保存", [], self.report))
        first = scenario_plan("30 天认沽空头减半", "", [], self.report)
        self.assertEqual(first["quantities"], [[-300, -400, -300, -400, 300, 100]])
        self.assertIn("clarify", scenario_plan("再减半", "", _prior(first, "failed"), self.report))
        self.assertEqual(scenario_plan("这两笔减半", "30 天认沽空头", [], self.report), first)
        odd = deepcopy(self.report)
        odd["portfolio"]["positions"][0]["quantity"] = -301
        self.assertIn("整数", scenario_plan("第一笔减半", "", [], odd)["clarify"])

    def test_qualifiers_do_not_change_or_drop_the_requested_market(self):
        for q in ("30天认沽IV减半", "改成近端 IV 重度冲击", "60天和90天持仓减半",
                  "2026-12-14 的全部持仓减半", "S02 重度再叠加 IV +1"):
            with self.subTest(q=q):
                self.assertIn("clarify", scenario_plan(q, "", [], self.report))
        qty = scenario_plan("30 天空头减半，波动率加 2 个百分点", "", [], self.report)
        self.assertTrue(qty["unsupported_shock"])
        self.assertEqual(qty["quantities"], [[-300, -400, -300, -400, 300, 100]])
        multiple = scenario_plan("比较 S02 和 S04 的重度", "", [], self.report)
        self.assertEqual(multiple["scenarios"], [{"scenario": sid, "strength": "strong"} for sid in ("S02", "S04")])
        both = scenario_plan("冲击切换至 S04 重度，30 天两份空头减半", "", [], self.report)
        self.assertEqual(both["scenarios"], [{"scenario": "S04", "strength": "strong"}])
        self.assertEqual(both["quantities"], qty["quantities"])
        self.assertEqual(scenario_plan("只改持仓呢？", "", _prior(both), self.report)["scenarios"], [])

    def test_parameters_and_frozen_inputs(self):
        for params in ({"formula": "1+2"}, {"path": "report.json", "without_portfolio": True}, {},
                       {"quantities": [[True]]}, {"quantities": [[.5]]}, {"quantities": [[10001]]},
                       {"scenarios": [{"scenario": "S06", "strength": "strong"}]},
                       {"scenarios": [{"scenario": "S04", "strength": "standard"}]},
                       {"scenarios": [{"scenario": "S07", "strength": "medium", "bump": .12}]}):
            with self.subTest(params=params), self.assertRaises(ValueError):
                validate_scenario_params(params)
        plan = scenario_plan("改为重度", "", [], self.report)
        for field, value in (("history_ids", []), ("vega_iv_step", .01), ("positions", [])):
            with (self.subTest(field=field), patch.object(market, "load_snapshot",
                                                         return_value={**self.snapshot, field: value}),
                  self.assertRaises(ValueError)):
                scenario_compare(self.report, plan)
        with patch.object(market, "load_snapshot", return_value=self.snapshot), self.assertRaises(ValueError):
            scenario_compare({**self.report, "rule_version": "old"}, plan)
        skill = skill_catalog._parse_skill((_ROOT / "skills/qa/scenario_analysis/SKILL.md").read_text(encoding="utf8"))
        self.assertEqual(skill.name, "scenario_analysis")
        self.assertEqual(skill.tools, ["risk__scenario_compare"])
