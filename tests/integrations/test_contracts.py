"""验证工具交接字段、来源和缺失等级的处理。"""

import json
import unittest
from pathlib import Path

from pydantic import ValidationError

from riskapp.integrations.mcp.contracts import ToolRequest, ToolResult


class ContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        sample = Path(__file__).resolve().parents[2] / "examples" / "contract.json"
        cls.sample = json.loads(sample.read_text(encoding="utf-8"))

    def test_sample_round_trip(self):
        request = ToolRequest.model_validate(self.sample["request"])
        result = ToolResult.model_validate(self.sample["result"])
        self.assertEqual(self.sample["request"], request.model_dump(mode="json"))
        self.assertEqual(self.sample["result"], result.model_dump(mode="json"))
        self.assertEqual((request.trace_id, request.data_id), (result.trace_id, result.data_id))

    def test_level_can_be_absent_or_explicitly_zero(self):
        payload = self.sample["result"].copy()
        del payload["alert_level"]
        self.assertIsNone(ToolResult.model_validate(payload).alert_level)
        for level in range(4):
            with self.subTest(level=level):
                self.assertEqual(ToolResult.model_validate(dict(payload, alert_level=level)).alert_level, level)

    def test_reject_invalid_level_and_source(self):
        for invalid in (-1, 4, True, "0"):
            with self.subTest(level=invalid), self.assertRaises(ValidationError):
                ToolResult.model_validate(dict(self.sample["result"], alert_level=invalid))
        with self.assertRaises(ValidationError):
            ToolRequest.model_validate(dict(self.sample["request"], source="unknown"))

    def test_input_reference_optional_output_reference_required(self):
        request = self.sample["request"].copy()
        request.pop("data_id")
        self.assertIsNone(ToolRequest.model_validate(request).data_id)
        result = self.sample["result"].copy()
        result.pop("data_id")
        with self.assertRaises(ValidationError):
            ToolResult.model_validate(result)

    def test_invalid_context_is_rejected(self):
        for field, value in (("summary", " "), ("trace_id", " "), ("data_id", ""),
                             ("tool", " "), ("as_of", "2026-19-43"), ("unexpected", True)):
            with self.subTest(field=field), self.assertRaises(ValidationError):
                ToolResult.model_validate({**self.sample["result"], field: value})
