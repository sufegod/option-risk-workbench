"""全仓比例试算。独立内存数据，与原方案相同的逐笔预设计算。"""
import unittest
from copy import deepcopy

from riskapp.runtime.workbench import inputs as desk
from riskapp.simulation import workspace as desk_sim
from riskapp.simulation import positions as sim_positions
from riskapp.qa.calculations.scenario import scenario_demand, scenario_plan
from riskapp.qa.planning.scope import scenario_issue

_S5 = "回到 S02 中度，如果把原持仓全部减少 25%，模拟损益是多少？"
_ORIGINAL = [-300, -800, -600, -400, 300, 100]
_KEEP75 = [-225, -600, -450, -300, 225, 75]
_KEEP25 = [-75, -200, -150, -100, 75, 25]
_MEDIUM = [{"scenario": "S02", "strength": "medium"}]


def _snapshot(quantities=None):
    return desk_sim._make(desk.Selection(market="simulated", scenario="S02", strength="medium",
                                          portfolio="P02", quantities=quantities))


def _prior(plan):
    return [{"status": "answered", "usage": {"analysis": {"scenario": plan}}}]


class RatioTests(unittest.TestCase):
    def setUp(self):
        snap = _snapshot()
        self.report = {"simulation": snap["simulation"], "portfolio": sim_positions.evaluate_positions(snap)}

    def plan(self, q, history=None):
        context = history or []
        plan = scenario_plan(q, "", context, self.report)
        self.assertTrue(plan and "clarify" not in plan, plan)
        asked = scenario_demand(q, "", context, self.report)
        self.assertEqual(scenario_issue(asked, asked, plan), "")
        return plan

    def test_reduce_by_and_reduce_to_in_original_multiturn(self):
        previous = self.plan("只看 S02 重度，全仓减半后还超限多少元？")
        for q, expected, pnl in ((_S5, _KEEP75, -4962.01), (_S5.replace("减少", "减至"), _KEEP25, -1654.00)):
            with self.subTest(q=q):
                before = deepcopy(self.report)
                plan = self.plan(q, _prior(previous))
                self.assertEqual(self.report, before)
                self.assertEqual(plan["quantities"], [expected])
                self.assertEqual(plan["scenarios"], _MEDIUM)
                self.assertEqual(scenario_demand(q, "", [], self.report)["portfolio_mode"], "adjust")
                book = sim_positions.evaluate_positions(_snapshot(plan["quantities"][0]))
                self.assertEqual(round(book["scenario_pnl"], 2), pnl)

    def test_normalization_and_strict_whole_contracts(self):
        for q in ("全部持仓减仓２５％", "全仓减至75%", "原持仓等比例减少 25.00%", "组合整体减到75%"):
            with self.subTest(q=q):
                self.assertEqual(self.plan(q)["quantities"], [_KEEP75])
        self.assertEqual(self.plan("全仓减少 50%")["quantities"], self.plan("全仓减半")["quantities"])
        for amount in ("0", "100", "110", "-10"):
            self.assertIn("clarify", scenario_plan(_S5.replace("25", amount), "", [], self.report))
        for amount in ("12.5", "25.01"):
            self.assertIn("整数张", scenario_plan(_S5.replace("25", amount), "", [], self.report)["clarify"])
        self.report["portfolio"]["positions"][0]["quantity"] = -301
        self.assertIn("整数张", scenario_plan(_S5, "", [], self.report)["clarify"])

    def test_quotes_partial_unclear_and_conflicting_requests(self):
        for text in ("1 月持仓全部减少 25%", "30 天认沽减至 25%", "仅把空头仓位减少 50%",
                     "第 1 腿持仓减少 25%", "SIM261213P2760 的持仓减少 25%", "全仓减至 20% 或 25%",
                     "全仓减半再减少 25%", "原仓不变，全仓减少 25%", "全仓减少 25% 并保存",
                     "不导入持仓又全仓减至25%", "上次的持仓全部减少25%", "减少25%", "全仓减少百分之二十五",
                     "原持仓按75%计算", "原仓位调为25%", "原持仓减少25", "原持仓减少25个百分点"):
            with self.subTest(text=text):
                plan = scenario_plan("如果在 S02 重度下" + text, "全部持仓", [], self.report)
                self.assertIn("clarify", plan)
                self.assertNotIn("quantities", plan)
        self.report["portfolio"] = {"positions": []}
        self.assertIn("clarify", scenario_plan(_S5, "", [], self.report))

    def test_no_market_change_as_position_change(self):
        for text in ("持仓 IV 减少25%", "IV 降低 25%", "全仓 Vega 减少25%", "波动率减至25%"):
            with self.subTest(text=text):
                plan = scenario_plan("如果在 S02 中度下" + text, "", [], self.report)
                self.assertIn("clarify", plan)
        q = "对比 S02 轻度和中度的市场等级"
        self.assertEqual(scenario_plan(q, "全部持仓减至 25%", [], self.report)["quantities"], [])
        self.assertTrue(self.plan("全仓减少25%，再叠加 IV 自定义冲击")["unsupported_shock"])
        for q in ("RR25 下降 −1.8%，为什么", "30 天 RR25 分位缩小25%吗", "组合的损失下降25%了吗？",
                  "原持仓不变，限额下降 25% 呢？"):
            self.assertIsNone(scenario_plan(q, "", [], self.report), q)

    def test_adjustment_is_not_dropped_even_if_another_signal_says_original(self):
        asked = scenario_demand(_S5, "", [], self.report)
        actual = self.plan(_S5)
        for mode in ("adjust", "unchanged", "unspecified"):
            with self.subTest(mode=mode):
                demand = dict(asked, portfolio_mode=mode)
                self.assertTrue(scenario_issue(demand, asked, dict(actual, quantities=[])))
        self.assertEqual(scenario_issue(asked, asked, dict(actual, loss_limit=100000.0, limit_source="report")), "")

    def test_preserve_or_reset_position_when_switching_market(self):
        history = _prior(self.plan(_S5))
        carry = self.plan("沿用上轮调整后的持仓，改成 S02 重度呢？", history)
        self.assertEqual(carry["quantities"], [_KEEP75])
        self.assertEqual(carry["scenarios"], [{"scenario": "S02", "strength": "strong"}])
        reset = self.plan("保持原仓不变，只看 S02 重度", history)
        self.assertEqual(reset["quantities"], [])
        self.assertEqual(reset["scenarios"], carry["scenarios"])
        self.assertEqual([leg["quantity"] for leg in self.report["portfolio"]["positions"]], _ORIGINAL)
