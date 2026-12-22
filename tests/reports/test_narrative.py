"""阅读版业务证据、分段约束、归档和降级。运行不依赖真实行情、云模型或已有任务。"""

import json
import unittest
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock

from riskapp.reports import interpretation as reading
from riskapp.runtime.workbench.inputs import Selection
from riskapp.simulation.workspace import preview_simulation
from riskapp.agent.executor import execute_task, ExecutionError, CASE, REPORT
from riskapp.integrations.models.client import ModelAccessError
from riskapp.reports.archive import as_markdown
from riskapp.runtime.records.tracing import TraceStore
from tools.support.agent_fakes import FixedGateway, fixed_planner


def example(sid="S02", pid="P02"):
    data = preview_simulation(
        Selection(
            market="simulated", scenario=sid, strength="strong" if sid == "S02" else "standard", portfolio=pid
        )
    )
    return data["risk"], data["case"]


def generate(risk, case, **fields):
    body, e = reading.prepare_reading(risk, case, "模拟分析", ["曲面分析依据"])
    return reading.assemble(risk, case, body, e, json.dumps(fields)), e


class ReadingTests(unittest.TestCase):
    def setUp(self):
        self.r, self.case = example()

    def test_multi_sentence_numeric_references_and_redaction(self):
        note = (
            "偏斜变化衡量的是相对强弱，不能直接代替单份合约的隐含波动率变化。"
            "应先拆开认购与认沽两侧观察，再看各自对偏斜变化的贡献。"
            "本次[认沽变化]，而[认购变化]。标准化节点和局部行权价的异常同时出现，"
            "可以对照两者的期限和方向，但不宜把两次报警解读为相互独立的风险。"
            "这一差异也解释了为什么仍需检查相邻报价，而不能只看偏斜的符号。"
        )
        self.assertGreater(len(note), 130)
        a, e = generate(
            self.r,
            self.case,
            summary="本次为[评级]，异常集中在认沽端。",
            market=note,
            watch="核对虚值认沽报价。",
            portfolio="[持仓]认沽空头对波动率上行敏感。",
        )
        self.assertEqual(a["generation"], "model")
        self.assertIn("3 级（危险）", a["summary"])
        self.assertIn("上升 12.01 个百分点", a["sections"][0]["text"])
        self.assertIn("不能只看偏斜的符号", a["sections"][0]["text"])
        self.assertEqual(a["fallback_sections"], [])
        raw = json.dumps(e, ensure_ascii=False)
        self.assertNotIn("quantity", raw)
        self.assertNotIn("contract_id", raw)
        self.assertNotIn(self.r["portfolio"]["positions"][0]["contract_id"], raw)
        self.assertNotIn("285,583", raw)
        self.assertEqual(e["专业口径"], ["曲面分析依据"])

    def test_reject_fabrications_and_keep_good_section(self):
        for item in (
            "上调至[评级]。",
            "风险降至一级。",
            "评级变为 0 级。",
            "本次异常分位99.99%。",
            "综合评级为正常，无须核查。",
            "市场处于关注级别。",
            "市场极为平稳，各项指标均在正常区间。",
            "认沽端大幅下降。",
            "RR25明显上升。",
            "RR25明显转负。",
            "RR25日变化为认购IV减认沽IV。",
            "期限利差走阔，主要来自 25Δ 认购波动率抬升。",
            "假设保护腿存在。",
            "组合预算充足。",
            "组合出现盈利。",
            "净 Vega 为正。",
            "本次是真实市场。",
            "已实现盈利。",
            "建议立即平仓。",
            "明日必将反转。",
            "主因是政策利空。",
            "净 Delta 抵销了净 Vega。",
            "核对[第六项]。",
            "<script>测试</script>",
        ):
            with self.subTest(note=item):
                a, _ = generate(self.r, self.case, market=item, summary="应分开比较相邻行权价的报价。")
                self.assertEqual(a["model_sections"], ["summary"])
                self.assertEqual(a["generation"], "mixed")
                self.assertNotIn(item, a["sections"][0]["text"])

    def test_missing_not_zero_secondary_and_ties(self):
        a, _ = generate(self.r, self.case)
        for k in self.r["triggers"]:
            self.assertIn(reading.FEATURE_NAMES[k], a["summary"])
        self.assertIn("并列", a["summary"])
        self.r.update(alert_level=None, quality_flags=["missing_rr25_change"], triggers=[])
        self.r["features"]["rr25_change"] = {"level": None, "value": None, "percentile": None}
        a, _ = generate(self.r, self.case, summary="全部正常。", market="RR25 走强。")
        self.assertEqual(a["generation"], "local")
        self.assertIn("暂不可评估", a["summary"])
        self.assertIn("3 级", a["summary"])
        self.assertIn("缺少有效观测", a["summary"])
        self.assertIn("补齐", a["sections"][-1]["text"])
        for claim in ("无风险。", "市场无任何风险。", "不存在市场风险。", "风险全无。"):
            bad, _ = generate(self.r, self.case, summary=claim)
            self.assertEqual(bad["generation"], "local")
            self.assertNotIn(claim, bad["summary"])

    def test_no_position_and_zero(self):
        r, c = example("S01", None)
        a, e = generate(r, c, summary="持仓没有风险。", market="已触发预警。", portfolio="写入持仓。")
        self.assertIn("0 级", a["summary"])
        self.assertEqual(a["generation"], "local")
        self.assertNotIn("portfolio", e["需要字段"])
        self.assertIn("未导入", a["sections"][1]["text"])
        self.assertEqual([s["id"] for s in a["sections"]], ["market", "portfolio"])

    def test_cases_status_range_and_guard(self):
        self.r.pop("simulation")
        self.r.update(source="real", portfolio={})
        for state in ("no_match", "unavailable", "no_alert", "unevaluable", "not_requested"):
            case = {"status": state, "matches": []}
            a, _ = generate(self.r, case, cases="上次出现过类似情况。")
            self.assertNotIn("cases", [s["id"] for s in a["sections"]])
            self.assertNotIn("上次出现过类似情况", str(a))
            self.assertNotIn("cases", a["model_sections"])
        case = {
            "status": "matched",
            "matches": [
                dict(
                    as_of="2025-11-02",
                    start="2025-11-01",
                    end="2025-11-03",
                    indicator="rr25_change",
                    value=-0.015,
                    level=1,
                    percentile=0.92,
                )
            ],
        }
        a, _ = generate(self.r, case, cases="回看历史上从未出现过类似情况。")
        self.assertNotIn("2025-11-01", str(a))
        self.assertNotIn("cases", [s["id"] for s in a["sections"]])
        self.assertNotIn("cases", a["model_sections"])

    def test_fine_precision_and_units(self):
        self.assertIn("不足", reading._driver("term_spread", dict(value=0.000002))[0])
        self.assertEqual(reading.percent(0.9499999), "略低于 95%")
        self.assertEqual(reading.percent(0.95), "95.00%")
        self.assertNotIn("K/S", reading.region("≤45D / 0.97≤K/S≤1.03"))

    def test_standard_node_and_individual_option_opposite(self):
        r = self.r
        r.pop("simulation")
        r.update(source="real", alert_level=2, triggers=["rr25_change"])
        p = r["portfolio"]
        leg = next(x for x in p["positions"] if x["side"] == "P")
        p.update(positions=[leg], scenario_pnl=None, status="持仓涉及异常区域", buckets=[])
        leg.update(previous_iv=0.181, base_iv=0.18)
        for k, f in r["features"].items():
            f["level"] = 2 if k == "rr25_change" else 0
        rr = r["features"]["rr25_change"]
        rr.update(value=-0.0383, percentile=0.9848)
        rr["location"].update(
            put_contracts=[leg["contract_id"]],
            previous_put_iv=0.18,
            put_iv=0.1816,
            previous_call_iv=0.1752,
            call_iv=0.1385,
            previous_rr25=-0.0048,
            current_rr25=-0.0431,
        )
        case = {"status": "no_match", "matches": []}
        a, e = generate(r, case, market="本次不是认沽绝对水平抬升。", portfolio="合约与标准化节点同向。")
        self.assertEqual(a["generation"], "local")
        self.assertIn("变化方向相反", a["sections"][1]["text"])
        self.assertEqual(e["组合"]["合约与同侧标准节点变动方向"], "反向")
        self.assertNotIn("285,583", str(a))
        self.assertIn("3.67", a["sections"][0]["text"])
        self.assertIn("0.16", a["sections"][0]["text"])
        self.assertIn("3.83", a["summary"])


class Gateway(FixedGateway):
    def __init__(self, risk, tamper):
        value = deepcopy(risk)
        value.pop("data_id", None)
        value.pop("trace_id", None)
        value["evidence_ref"] = "simulated-test-evidence"
        super().__init__(risk["alert_level"], risk_override=value)
        self.tamper = tamper

    async def call(self, req):
        result = await super().call(req)
        if req.tool == REPORT:
            doc = result.payload["report"]
            doc["analysis"] = deepcopy(doc["analysis"])
            doc["reading"] = doc["analysis"].pop("reading")
            doc.setdefault("provider", "模拟回归")
            if self.tamper:
                doc["reading"]["summary"] = "篡改的报告"
        return result


class ReportFlow(unittest.IsolatedAsyncioTestCase):
    async def run_flow(self, narrator, tamper=False):
        r, _ = example()
        gateway = Gateway(r, tamper)
        with TemporaryDirectory() as tmp:
            t = await execute_task(
                trace_id="test-reading-001",
                store=TraceStore(Path(tmp) / "qa.sqlite3"),
                provider="deepseek",
                source="simulated",
                as_of=r["as_of"],
                simulation=r["simulation"],
                data_id="simulated-reading-test",
                planner=fixed_planner(),
                narrator=narrator,
                gateway=gateway,
            )
        self.assertNotIn(CASE, [v["tool"] for v in gateway.calls])
        self.assertEqual(narrator.await_count, 1)
        doc = t["result"]["report"]
        self.assertEqual(doc["reading"]["summary"], doc["narrative"])
        self.assertEqual(as_markdown(doc).count("\n## "), 7)
        self.assertNotIn("case_review", doc["analysis"]["skills"])
        self.assertEqual(len(doc["analysis"]["skills"]), len(narrator.await_args.kwargs["evidence"]["专业口径"]))
        self.assertIn("285,583.50", as_markdown(doc))
        return doc

    async def test_timeout_is_marked_and_no_fake_tokens(self):
        doc = await self.run_flow(AsyncMock(side_effect=TimeoutError()))
        self.assertIsNone(doc["analysis"]["tokens"])
        self.assertIn("采用本地解读的原因", as_markdown(doc))
        self.assertIn("报告解读超时", as_markdown(doc))
        self.assertIn("持仓风险分析使用本地解读", as_markdown(doc))

    async def test_unparseable_json_local(self):
        doc = await self.run_flow(AsyncMock(return_value=SimpleNamespace(text="非 JSON", total_tokens=10)))
        self.assertEqual(doc["reading"]["generation"], "local")
        self.assertIn("格式不可用", doc["reading"]["fallback_reason"])

    async def test_credentials_and_tamper_are_terminal(self):
        for msg in (
            "HTTP 403",
            "HTTP 401",
            "Unauthorized",
            "UNAUTHORIZED",
            "api key",
            "invalid_api_key",
            "鉴权失败",
            "Forbidden",
        ):
            with self.subTest(message=msg), self.assertRaisesRegex(ExecutionError, msg):
                await self.run_flow(AsyncMock(side_effect=ModelAccessError(msg)))
        with self.assertRaisesRegex(ExecutionError, "blocked"):
            await self.run_flow(AsyncMock(side_effect=ModelAccessError("blocked", status_code=401)))
        with self.assertRaisesRegex(ExecutionError, "reading"):
            await self.run_flow(AsyncMock(return_value=SimpleNamespace(text="{}", total_tokens=5)), True)


class StreamReports(unittest.IsolatedAsyncioTestCase):
    async def test_kimi_full_and_truncated(self):
        import httpx
        from unittest.mock import patch
        from riskapp.integrations.models.client import generate_report_text

        complete = True
        content = '{"market":"模拟测试文本。"}'

        async def intercept(transport, request):
            payload = json.loads(request.content)
            self.assertTrue(payload["stream"])
            self.assertTrue(payload["stream_options"]["include_usage"])
            self.assertEqual(payload["reasoning_effort"], "max")

            def frame(delta, finish=None):
                return {
                    "model": "test-actual",
                    "id": "fixture",
                    "object": "chat.completion.chunk",
                    "created": 1,
                    "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
                }

            rows = [
                frame({"role": "assistant", "content": ""}),
                frame({"content": content[:7]}),
                frame({"content": content[7:]}),
            ]
            if complete:
                rows += [
                    frame({}, "stop"),
                    dict(
                        frame({}),
                        choices=[],
                        usage={"prompt_tokens": 12, "completion_tokens": 6, "total_tokens": 18},
                    ),
                ]
            msg = "".join("data: " + json.dumps(row) + "\n\n" for row in rows) + "data: [DONE]\n\n"
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=msg.encode())

        with (
            patch("riskapp.integrations.models.client._key", return_value="fixture"),
            patch.object(httpx.AsyncHTTPTransport, "handle_async_request", intercept),
        ):
            evidence = {"格式": "reading-v1", "需要字段": ["market"]}
            reply = await generate_report_text("kimi", evidence=evidence)
            self.assertEqual(reply.text, content)
            self.assertEqual((reply.actual_model, reply.total_tokens), ("test-actual", 18))
            complete = False
            with self.assertRaisesRegex(ModelAccessError, "不完整"):
                await generate_report_text("kimi", evidence=evidence)
