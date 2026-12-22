"""用合成归档和模拟答复区分未过线、未参评以及无法核实的综合评级。"""

import json
import unittest
from copy import deepcopy

from riskapp.qa.records.validation import compose
from riskapp.qa.orchestrator import _evidence
from tools.support.report_samples import METRICS, report

QUESTION = "今天没有预警，是因为缺数据没评出来，还是各项指标都没过线？请用一句话回答。"


class SummaryTests(unittest.TestCase):
    def render(self, archive, text, question=QUESTION):
        payload, facts = _evidence(archive, question, "", [])
        cards = payload["证据卡"]
        self.assertIn("A", cards)
        reply = json.dumps([{"id": "A", "dir": cards["A"]["dir"], "t": text}]) if text else "{格式损坏"
        stats = {}
        answer = compose(reply, facts, cards, payload["答题类型"], stats=stats)
        return answer, stats

    def test_zero_level_synonyms_keep_original_sentence(self):
        archive = report()
        before = deepcopy(archive)
        text = "5 项指标全部参评，均未达到 90% 的预警线，综合为 0 级。"
        for question in (
            QUESTION,
            "为什么没报警？",
            "这次是缺数据没评出来，还是都没过线？",
            "今天的综合预警是几级？",
        ):
            with self.subTest(question=question):
                answer, stats = self.render(archive, text, question)
                self.assertEqual(answer, text)
                self.assertEqual(stats["kept"], 1)
        self.assertEqual(archive, before)

    def test_partial_coverage_preserves_counts_and_missing_name(self):
        archive = report(["rr25_change"])
        text = "5 项中有 4 项参评，均未达到 90% 的预警线，RR25 未参评，综合为 0 级。"
        payload, _ = _evidence(archive, QUESTION, "", [])
        self.assertIn("A", payload["证据卡"])
        self.assertIn("RR25", str(payload["证据卡"]["A"]))
        answer, stats = self.render(archive, text)
        self.assertEqual(answer, text)
        self.assertEqual(stats["kept"], 1)

    def test_missing_count_stays_a_count_when_followed_by_rr25(self):
        archive = report(["rr25_change"])
        text = "有 1 项未参评，缺的是 RR25 日变化。"
        self.assertEqual(self.render(archive, text)[0], text)
        self.assertEqual(self.render(archive, "1 日未参评。")[1]["replaced"], 1)
        history = [{"question": "今天全都参评了吗？", "answer": text}]
        follow, _ = _evidence(archive, "具体哪项没能参评，为什么？这会让报告无法评级吗？", "", history)
        self.assertEqual(set(follow["证据卡"]), {"A"})
        self.assertIn("样本不足", str(follow["证据卡"]))

    def test_wrong_grade_and_bad_format_both_explain_coverage(self):
        for missing, valid in (([], 5), (["rr25_change"], 4)):
            for text in ("综合等级为 3 级。", None):
                with self.subTest(valid=valid, text=text):
                    answer, stats = self.render(report(missing), text)
                    self.assertEqual(stats["fallback"], text is None)
                    self.assertEqual(stats["replaced"], int(text is not None))
                    self.assertNotRegex(answer, r"3\s*级|格式损坏")
                    self.assertRegex(answer, r"0\s*级")
                    self.assertRegex(answer, rf"{valid}\s*项")
                    self.assertRegex(answer, r"未达|未触|未过|低于|门槛|预警线|90%")
                    if missing:
                        self.assertIn("RR25", answer)

    def test_no_valid_metrics_cannot_be_reported_as_zero(self):
        for text in ("综合为 0 级。", None):
            with self.subTest(text=text):
                answer, stats = self.render(report(METRICS), text)
                self.assertEqual(stats["kept"], 0)
                self.assertNotRegex(answer, r"(为|是|定为)\s*0\s*级")
                self.assertRegex(answer, r"未评级|未能|无法|没有有效|无有效|无可用|不能评级")
                self.assertNotRegex(answer, r"均未(?:达|过|触)")

    def test_missing_archive_does_not_imply_zero_valid(self):
        archive = report()
        for key in ("alert_level", "features", "valid_indicator_count", "missing_indicators", "calibration"):
            del archive[key]
        answer, stats = self.render(archive, None)
        self.assertTrue(stats["fallback"])
        self.assertRegex(answer, r"缺|无法|不足|不全|不能")
        self.assertNotRegex(answer, r"90%|[05]\s*项|均未达|无有效指标|全部缺失")

    def test_partial_or_conflicting_archive_does_not_imply_complete_coverage(self):
        incomplete, wrong_count, wrong_grade, wrong_list = [report() for _ in range(4)]
        del incomplete["features"]["term_spread"]
        wrong_count["valid_indicator_count"] = 4
        wrong_grade["features"]["iv_deviation"]["percentile"] = 0.90
        wrong_list["missing_indicators"] = [{"name": "rr25_change"}]
        for archive in (incomplete, wrong_count, wrong_grade, wrong_list):
            answer, _ = self.render(archive, None)
            self.assertIn("无法核实", answer)
            self.assertNotRegex(answer, r"全部参评|均未达到|无有效指标")

    def test_threshold_follows_archive_and_is_never_assumed(self):
        archive = report()
        archive["calibration"]["percentiles"][0] = 0.88
        text = "5 项均未达到 88% 的预警线，综合为 0 级。"
        self.assertEqual(self.render(archive, text)[0], text)
        del archive["calibration"]["percentiles"]
        for reply in ("门槛为 90%。", None):
            with self.subTest(reply=reply):
                answer, stats = self.render(archive, reply)
                self.assertEqual(stats["kept"], 0)
                self.assertNotRegex(answer, "88%|90%")
                self.assertRegex(answer, r"0\s*级")

    def test_positive_level_at_exact_cutoff_still_uses_trigger(self):
        archive = report()
        archive["features"]["iv_deviation"].update(level=1, percentile=0.9, below_count=450)
        archive.update(alert_level=1, triggers=["iv_deviation"])
        payload, facts = _evidence(archive, "今天的综合预警是几级？", "", [])
        self.assertIn("IV", payload["证据卡"])
        answer = compose("格式损坏", facts, payload["证据卡"], payload["答题类型"])
        self.assertRegex(answer, r"1\s*级")
        self.assertIn("90%", answer)

    def test_specific_request_precedes_general_alert_words(self):
        archive = report()
        archive["portfolio"] = {
            "positions": [
                {
                    "contract_id": "12345678",
                    "expiry": "2026-03-25",
                    "quantity": 1,
                    "side": "C",
                    "iv": 0.17,
                    "previous_iv": 0.18,
                    "iv_change": -0.01,
                    "vega": 50,
                }
            ]
        }
        metric, _ = _evidence(archive, "RR25 为什么没报警？", "", [])
        self.assertIn("RR", metric["证据卡"])
        portfolio, _ = _evidence(archive, "市场没有预警，3 月的多头也没承压吧？", "", [])
        self.assertEqual(portfolio["答题类型"], "持仓")
        self.assertIn("12345678", str(portfolio["证据卡"]))
        source, _ = _evidence(archive, "这份没有预警的报告是哪个模型生成的？", "", [])
        self.assertIn("R", source["证据卡"])
        history = [{"question": "RR25 和期限结构为什么没有预警？", "answer": "两项均未达到门槛。"}]
        ambiguous, _ = _evidence(archive, "那它的分位用了多少个有效样本？", "", history)
        self.assertTrue(ambiguous.get("需澄清"))

    def test_one_counterexample_survives_missing_data_on_the_other_leg(self):
        archive = report()
        archive["portfolio"] = {
            "positions": [
                {
                    "contract_id": "12345678",
                    "expiry": "2026-03-25",
                    "quantity": -1,
                    "side": "P",
                    "iv": 0.18,
                    "previous_iv": 0.17,
                    "iv_change": 0.01,
                    "vega": -50,
                },
                {
                    "contract_id": "12345679",
                    "expiry": "2026-03-25",
                    "quantity": -1,
                    "side": "C",
                    "iv": 0.18,
                    "previous_iv": None,
                    "iv_change": None,
                    "vega": -50,
                },
            ]
        }
        payload, facts = _evidence(archive, "今天没有预警，3 月两笔空头应该都受益了吧？", "", [])
        items = [
            {"id": "L1", "dir": "承压", "t": "单看 IV 变化，认沽 12345678 已经承压。"},
            {"id": "L2", "dir": "未知", "t": "认购 12345679 缺前日 IV，无法判断。"},
        ]
        stats = {}
        answer = compose(json.dumps(items), facts, payload["证据卡"], payload["答题类型"], stats=stats)
        self.assertEqual(stats["kept"], 2)
        self.assertEqual(answer, "\n\n".join(item["t"] for item in items))
