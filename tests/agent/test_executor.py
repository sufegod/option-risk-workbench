import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from riskapp.agent.executor import CASE, MARKET, REPORT, RISK, _ground_narrative, _summary_evidence
from riskapp.runtime.records.tracing import TraceStore
from tools.support.agent_fakes import FixedGateway, scenario


class ExecutorTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = TraceStore(Path(tmp.name) / "trace.sqlite3")

    async def test_null_and_zero_skip_case(self):
        for name, level, case in (("null", None, "unevaluable"), ("zero", 0, "no_alert")):
            with self.subTest(name):
                row = await scenario(self.store, name, gateway=FixedGateway(level))
                self.assertEqual([c["tool"] for c in row["calls"]], [MARKET, RISK, REPORT])
                self.assertEqual(row["case"], case)
                self.assertIs(row["level"], level)
                self.assertTrue(row["reported"])
                if level is None:
                    self.assertIn("核心量化证据不足", row["events"][-1][3])

    async def test_case_missing_catalog_offline_no_match(self):
        for name,gw,case in (("disabled", FixedGateway(omit_case=True), "unavailable"),
                             ("offline", FixedGateway(case="offline"), "unavailable"),
                             ("empty", FixedGateway(case="empty"), "no_match")):
            with self.subTest(name):
                row = await scenario(self.store, name, gateway=gw)
                self.assertEqual(row["level"], 2)
                self.assertEqual(row["case"], case)
                self.assertTrue(row["reported"])
                if case == "unavailable":
                    self.assertIn("Case 服务不可用", row["events"][-1][3])

    async def test_cross_task_and_snapshot_rejected(self):
        for name,change in (("trace", {"trace_id":"another"}), ("source", {"source":"real"}),
                            ("snapshot", {"data_id":"snapshot-from-another-task"})):
            with self.subTest(name):
                row = await scenario(self.store, name, gateway=FixedGateway(mismatch=change))
                self.assertEqual(row["status"], "failed")
                self.assertFalse(row["reported"])

    async def test_invalid_plan_stops_before_first_call(self):
        for name, change in (("duplicate", lambda s: s.append(s[0])),
                             ("reorder", lambda s: s.reverse()),
                             ("foreign-ref", lambda s: s[0]["arguments"].update(data_id="foreign")),
                             ("unexpected-tool", lambda s: s[0].update(tool="market__inspect_service"))):
            with self.subTest(name):
                row = await scenario(self.store, name, change=change)
                self.assertEqual(row["status"], "failed")
                self.assertFalse(row["calls"])

    async def test_report_and_single_modes(self):
        for mode, expected in (("surface", [MARKET,RISK]),("portfolio",[MARKET,RISK]),("report",[MARKET,RISK,REPORT])):
            with self.subTest(mode):
                row = await scenario(self.store, mode, mode=mode)
                self.assertEqual(row["skills"], [mode])
                self.assertEqual([c["tool"] for c in row["calls"]], expected)

    async def test_authorization_denial_is_terminal(self):
        row = await scenario(self.store, "denied", gateway=FixedGateway(case="denied"))
        self.assertEqual(row["status"], "failed")
        self.assertFalse(row["reported"])
        self.assertEqual(row["calls"][-1]["tool"], CASE)

    def test_narrative_cannot_change_formal_level(self):
        summary = {"alert_level": 2, "summary": "左翼触发。"}
        self.assertEqual(_ground_narrative("本次正式预警等级为3级。", summary), "左翼触发。")
        self.assertEqual(_ground_narrative("本次正式预警等级为2级。", summary), "本次正式预警等级为2级。")

    def test_narrative_market_source_and_trigger_evidence(self):
        risk = {"source": "real", "as_of": "2022-06-06", "alert_level": 2, "triggers": ["rr25_change"],
                "quality_flags": [], "portfolio": {"positions": ["local-position"]}, "summary": "市场预警等级为 2 级。",
                "features": {"rr25_change": {"value": -.033, "unit": "IV 小数", "level": 2,
                                             "direction": "put_wing", "percentile": .95,
                                             "location": {"contracts": ["local-contract"]}}}}
        case = {"status": "matched", "matches": [{"data_id": "local-case"}]}
        evidence = _summary_evidence(risk, case)
        self.assertEqual(evidence["市场数据来源"], "真实市场")
        feature, = evidence["触发指标摘要"]
        self.assertEqual(feature, {"指标": "RR25 偏斜变化", "方向": "偏向认沽翼"})
        for private in ("local-position", "local-contract", "local-case"):
            self.assertNotIn(private, str(evidence))
        for source, label, wrong in [
            ("real", "真实市场", "根据模拟证据摘要，需要保留模拟标志。"),
            ("real", "真实市场", "A synthetic market dataset was used."),
            ("simulated", "模拟市场", "本次采用真实市场交易数据。"),
            ("simulated", "模拟市场", "The input consists of real market prices."),
        ]:
            current = {**risk, "source": source}
            with self.subTest(source=source, wrong=wrong):
                fallback = _ground_narrative(wrong, current)
                for text in ("2022-06-06", label, "2级", "RR25 偏斜变化", "-3.3 个 IV 百分点", "第95百分位"):
                    self.assertIn(text, fallback)
                self.assertNotIn(wrong, fallback)
                self.assertIn(label, _ground_narrative("偏斜变化触发。", current))
                valid = "RR25 偏斜变化表明认沽翼的相对定价发生调整。"
                self.assertEqual(_ground_narrative(valid, current), fallback + "\n\n模型解读：" + valid)
                for forbidden in (f"{label}风险等级为二级。", "依据证据摘要给出解释。", "分位为1.0。",
                                  "组合可能出现明显损益。", "波动率上升%。"):
                    self.assertEqual(_ground_narrative(forbidden, current), fallback)
        null = {**risk, "alert_level": None, "triggers": [], "quality_flags": ["missing_concentration"]}
        text = _ground_narrative("本次模拟证据完整。", null)
        self.assertIn("不可评估", text)
        self.assertIn("截面集中度缺少有效观测", text)
        self.assertEqual(null["quality_flags"], ["missing_concentration"])

    def test_term_trigger_distinguishes_daily_change_from_level(self):
        risk = {"source": "real", "as_of": "2022-06-06", "alert_level": 3, "triggers": ["term_spread"],
                "features": {"term_spread": {"value": .00030857, "change": .007233, "ranking_basis": "change",
                           "shape": "inverted", "direction": "slope_rise", "unit": "IV 小数", "percentile": 1.,
                           "inversion_percentile": .75, "change_percentile": 1., "level": 3}}}
        item, = _summary_evidence(risk, {"status": "no_match", "matches": []})["触发指标摘要"]
        self.assertEqual(item["期限分级依据"], "利差日变化")
        self.assertNotIn("value", item)
        old = "当日水平差为0.00030857，处于历史第1.0百分位。"
        text = _ground_narrative(old, risk)
        self.assertIn("按利差日变化定级", text)
        self.assertIn("水平差为 +0.03086 个 IV 百分点（倒挂水平定级分位：第75百分位）", text)
        self.assertIn("变化为 +0.7233 个 IV 百分点（变化幅度：第100百分位）", text)
        self.assertNotIn("1.0百分位", text)

    def test_all_tied_trigger_facts_keep_their_units(self):
        risk = {"source": "simulated", "as_of": "2026-11-13", "alert_level": 3, "quality_flags": [],
                "triggers": ["iv_deviation","curvature","concentration"],
                "features": {"iv_deviation": {"value": -4.5, "percentile": .99},
                             "curvature": {"value": .17849, "percentile": .99},
                             "concentration": {"value": .96228, "percentile": 1.0}}}
        text = _ground_narrative("数据里有3项。", risk)
        for phrase in ("-4.5 个稳健标准差", "17.849 个 IV 百分点", "96.228%", "第100百分位"):
            self.assertIn(phrase, text)
        self.assertNotIn("模型解读", text)
        self.assertNotIn("期限结构", text)

    async def test_report_records_used_sentence_or_timed_local_fallback(self):
        evidence = {"triggers": ["rr25_change"], "features": {"rr25_change": {
            "value": .012, "direction": "call_wing", "percentile": .95, "level": 2}}}
        for status, sentence in (("ok", "认购翼相对认沽翼出现重定价。"), ("fallback", "这表明市场处于第1百分位。")):
            with self.subTest(status=status):
                row = await scenario(self.store, "narrative-" + status, gateway=FixedGateway(risk_override=evidence),
                                     narrative=sentence)
                narrative = row["calls"][-1]["arguments"]["narrative"]
                self.assertIn("+1.2 个 IV 百分点", narrative)
                self.assertEqual("模型解读：" + sentence in narrative, status == "ok")
                event, = [e for e in self.store.events(row["trace_id"]) if e["event_type"] == "narrative"]
                self.assertEqual(event["status"], status)
                self.assertGreaterEqual(event["elapsed_ms"], 0)
