"""M42 分项引用和局部回退，使用隔离样本和模拟模型，不请求外部服务。"""
import json
from copy import deepcopy
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, patch

from riskapp.integrations.mcp.business_tools import _validate_reading
from riskapp.integrations.mcp.types import GatewayError
from riskapp.integrations.models.client import generate_report_text
from riskapp.reports.interpretation import prepare_reading
from riskapp.reports.archive import as_markdown
from tests.reports.test_narrative import generate, example
from tools.support.report_samples import as_document
from tests.reports.test_impact import two_terms


def inputs():
    r, c = two_terms(gamma=0.5)
    r["features"]["rr25_change"].update(level=None, percentile=None)
    r["missing_indicators"] = [{"name": "rr25_change", "code": "insufficient_baseline",
                                "reason": "有效历史观测不足。", "details": []}]
    r["valid_indicator_count"] = 4
    return r, c


def result(risk, case, **blocks):
    return generate(risk, case, summary="预警反映的是相对历史基线的偏离。",
                    market="单日变动与历史偏离对应的比较区间不同。", portfolio=blocks)[0]


IMPACT = {"ref": "linked_vega", "text": "全仓净 Vega 为正，但关联持仓净 Vega 为负。"}
TERM = {"ref": "spread_vega", "text": "近端和远端波动率若反向变化，合计净额会掩盖各期限的风险。"}


class ReadingChecks(TestCase):
    def test_implicit_metric_after_connective_checks_each_named_group(self):
        r, c = inputs()
        for text in ("近端净 Vega 为负，但全仓为正。", "全仓净 Vega 为正，但关联持仓小于零。",
                     "全仓净 Vega 为正，而 15 天持仓方向为负。", "关联持仓净 Vega 为负，40 天则大于零。",
                     "全仓净 Vega 为正，且近端方向为负。", "关联持仓净 Vega 为负，远端为正。"):
            with self.subTest(text=text):
                self.assertIn("portfolio", generate(r, c, portfolio=text)[0]["model_sections"])
        for text in ("近端净 Vega 为负，但全仓为负。", "全仓净 Vega 为正，但关联持仓为正。",
                     "全仓净 Vega 为正，而 15 天持仓方向为正。", "全仓净 Vega 为正，40 天则小于零。",
                     "关联持仓净 Vega 为负，但全仓方向为负。", "全仓净 Vega 为正，其他持仓为正。",
                     "关联持仓净 Gamma 与净 Vega 均为负，但全仓为正。", "全仓净额为正。",
                     "全仓净 Vega 为正，99 天也为正。", "全仓净 Vega 为正，关联持仓其实为正。"):
            with self.subTest(text=text):
                response = result(r, c, impact=dict(IMPACT, text=text), term=TERM)
                self.assertEqual([row["status"] for row in response["portfolio_checks"]], ["local", "model"])
                self.assertNotIn(text, json.dumps(response, ensure_ascii=False))

    def test_local_and_whole_directions_include_negations_and_all_named_greeks(self):
        r, c = inputs()  # 关联 Gamma 与全仓同向，Vega 则相反。
        for text in ("关联持仓净 Vega 与全仓不一致。", "关联持仓净 Gamma 与全仓并非相反。",
                     "关联持仓净 Gamma 与全仓同向，而净 Vega 与全仓反向。",
                     "关联持仓净 Vega 为负，全仓净 Vega 为正，两者方向相反。",
                     "关联持仓的波动率敞口与全仓方向相反。"):
            with self.subTest(text=text):
                self.assertIn("portfolio", generate(r, c, portfolio=text)[0]["model_sections"])
        for text in ("关联持仓净 Gamma 和净 Vega 与全仓同向。", "关联持仓净 Vega 与全仓并非相反。",
                     "关联持仓净 Gamma 与全仓同向，净 Vega 也同向。", "局部敞口与全仓同向。",
                     "关联持仓净 Gamma 与全仓不一致。", "关联持仓净 Gamma 和净 Vega 与全仓相反。",
                     "关联持仓净 Vega 与全仓并不相反。", "关联持仓净 Vega 与全仓方向一致。"):
            with self.subTest(text=text):
                a = result(r, c, impact=dict(IMPACT, text=text), term=TERM)
                self.assertEqual(a["portfolio_checks"][0]["reason"], "敏感度方向比较不符")
        same, c = example("S06", "P05")
        for text in ("预警区内局部敞口与全仓同向。", "预警区域内的净 Gamma、净 Vega 与全仓方向一致。"):
            with self.subTest(text=text):
                self.assertIn("portfolio", generate(same, c, portfolio=text)[0]["model_sections"])
        wrong = "预警区内局部敞口与全仓反向。"
        self.assertNotIn("portfolio", generate(same, c, portfolio=wrong)[0]["model_sections"])

    def test_correct_subjects_ellipsis_and_partial_scope(self):
        r, c = inputs()
        for text in ("从全仓看，净 Vega 为正。", "全仓净 Vega 为正，净 Gamma 为负。",
                     "若近端净 Vega 为负、远端为正，近端 IV 上升且远端下降时，两端都可能承压。",
                     "关联持仓净 Vega 的方向与全部持仓相反。", "组合所有持仓均已匹配。"):
            with self.subTest(text=text):
                self.assertIn("portfolio", generate(r, c, portfolio=text)[0]["model_sections"])
        for text in ("全仓 Vega 净敞口为负。", "全仓净 Vega 方向为负。", "全仓净 Vega 小于零。",
                     "近端净 Vega 为负、远端为负。", "关联持仓净 Vega 的方向与全部持仓一致。",
                     "关联持仓净 Delta 为正。", "所有指标均正常。", "RR25 偏斜走强。"):
            with self.subTest(text=text):
                self.assertNotIn("portfolio", generate(r, c, portfolio=text)[0]["model_sections"])

    def test_only_bad_block_falls_back_and_draft_is_never_stored(self):
        r, c = inputs()
        correct = dict(TERM, text="若近端 IV 上升且远端下降，两组持仓可能同时承压。")
        self.assertEqual(result(r, c, impact=IMPACT, term=correct)["generation"], "model")
        for block, reason in (
            (dict(TERM, ref="linked_vega"), "证据引用不符"),
            (dict(TERM, text="近端净 Vega 为正。未发送的错误草稿。"), "净敏感度方向不符"),
            (dict(TERM, text="若近端 IV 下降、远端 IV 上升，两组持仓同时承压。"), "承压条件与敞口不符"),
            (dict(TERM, text="近端 RR25 显著下降。"), "该段含未参评指标或越界概括"),
            (dict(TERM, text="近端敞口占比达 90%。"), "存在未绑定到证据的数值"),
        ):
            with self.subTest(reason=reason):
                a = result(r, c, impact=IMPACT, term=block)
                self.assertEqual(a["generation"], "mixed")
                self.assertEqual(a["fallback_sections"], [])
                self.assertEqual(a["model_sections"], ["summary", "market", "portfolio"])
                rows = a["portfolio_checks"]
                self.assertEqual([row["status"] for row in rows], ["model", "local"])
                self.assertEqual(rows[1]["reason"], reason)
                self.assertIn(IMPACT["text"], a["sections"][1]["text"])
                self.assertNotIn(block["text"], json.dumps(a, ensure_ascii=False))
                self.assertIn("同时承压", a["sections"][1]["text"])
                self.assertNotIn("short-id", json.dumps(rows, ensure_ascii=False))

    def test_archive_rechecks_evidence_and_generation(self):
        r, c = inputs()
        a = result(r, c, impact=IMPACT, term=TERM)
        self.assertEqual(a["generation"], "model")
        for change in ({"evidence": ["杜撰依据"]}, {"reason": "模型草稿"}, {"status": "local"}):
            supplied = as_document(r, c, deepcopy(a))
            supplied["analysis"]["reading"] = supplied["reading"]
            _validate_reading(supplied, r)
            supplied["reading"]["portfolio_checks"][0].update(change)
            with self.assertRaises(GatewayError):
                _validate_reading(supplied, r)
        rejected = result(r, c, impact={}, term={})
        self.assertEqual(rejected["fallback_sections"], ["portfolio"])
        self.assertNotIn("portfolio", rejected["model_sections"])

    def test_unchanged_iv_is_not_a_simulated_loss(self):
        r, c = example("S06", "P05")
        good = {"ref": "linked_gamma", "text": "区域内的头寸仍对标的价格变动敏感。"}
        bad = {"ref": "unchanged_iv", "text": "本次情景中波动率上升导致组合损失。"}
        a = result(r, c, impact=good, contract=bad)
        self.assertEqual(a["portfolio_checks"][-1]["reason"], "与情景冲击不符")
        self.assertIn(good["text"], a["sections"][1]["text"])
        r.update(trace_id="sample", provider="测试", evidence_ref="local")
        md = as_markdown(as_document(r, c, a))
        self.assertIn("情景影响", md)
        self.assertNotIn(bad["text"], md)
        valid = dict(bad, text="情景未改变合约的隐含波动率，因此一阶估算没有出现损失。")
        wrong = dict(good, text="持仓合约均直接参与了指标计算。")
        a = result(r, c, impact=wrong, contract=valid)
        self.assertEqual(a["portfolio_checks"][0]["reason"], "缺少已核实的持仓关联")
        self.assertIn(valid["text"], a["sections"][1]["text"])

    def test_intraday_observation_and_hypothetical_shock_are_separate(self):
        r, c = two_terms(far=-1)
        wrong = {"ref": "own_iv", "text": "该合约自身 IV 较前日上升。"}
        valid = dict(wrong, text="若合约自身 IV 上升，空头估值将承压。")
        self.assertEqual(result(r, c, contract=wrong)["portfolio_checks"][-1]["reason"], "合约自身变动方向不符")
        self.assertIn(valid["text"], result(r, c, contract=valid)["sections"][1]["text"])

    def test_absent_degraded_or_unlinked(self):
        for r, c in (two_terms(gamma=None), example("S01", None)):
            a, e = generate(r, c, portfolio=dict(impact=IMPACT))
            self.assertNotIn("持仓解读依据", e)
            self.assertNotIn("portfolio_checks", a)
        r, c = two_terms(linked=False)
        rejected = result(r, c, impact=IMPACT, term=TERM)
        self.assertEqual(rejected["portfolio_checks"][0]["reason"], "证据引用不符")
        self.assertNotIn(IMPACT["text"], rejected["sections"][1]["text"])
        self.assertIn(TERM["text"], rejected["sections"][1]["text"])


class PromptChecks(IsolatedAsyncioTestCase):
    async def test_one_call_short_references_and_no_raw_position_ids(self):
        r, c = inputs()
        _, e = prepare_reading(r, c, {}, [])
        with patch("riskapp.integrations.models.client._complete", new_callable=AsyncMock) as call:
            await generate_report_text("gemini", evidence=e)
        call.assert_awaited_once()
        _, prompt, evidence = call.await_args.args
        self.assertIn('"impact": {"ref": "linked_vega"', prompt)
        self.assertIn('"term": {"ref": "spread_vega"', prompt)
        self.assertNotIn("short-id", json.dumps(evidence, ensure_ascii=False))
