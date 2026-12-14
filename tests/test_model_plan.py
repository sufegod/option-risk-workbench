import json
import unittest

from riskapp.models import validate_plan


class PlanValidationTests(unittest.TestCase):
    catalog = [
        {"name": name, "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False}}
        for name in ("risk__assess_market", "case__search_cases")
    ]

    def parse(self, *steps, required=()):
        raw = {"steps": [{"tool": name, "arguments": args, "run_if": when} for name, args, when in steps]}
        return validate_plan(json.dumps(raw), self.catalog, required)

    def test_valid_risk_then_conditional_case(self):
        self.assertEqual(len(self.parse(("risk__assess_market", {}, "always"),
                                        ("case__search_cases", {}, "on_alert")).steps), 2)

    def test_unknown_tools_bad_parameters_and_bad_conditions(self):
        for step in [("unknown", {}, "always"), ("risk__assess_market", {"bad": 1}, "always"),
                     ("case__search_cases", {}, "always"), ("case__search_cases", {}, "on_alert"),
                     ("risk__assess_market", {}, "on_alert"), ("risk__assess_market", {}, "sometimes")]:
            with self.subTest(step=step), self.assertRaises(ValueError):
                self.parse(step)

    def test_omitted_required_tool(self):
        with self.assertRaises(ValueError):
            self.parse(("risk__assess_market", {}, "always"), required=["case__search_cases"])
