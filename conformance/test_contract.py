"""Shared examples derived from current NeuroMap behavior."""

import copy
import json
from pathlib import Path
import unittest

from validate import ContractValidator, ROOT


HERE = Path(__file__).resolve().parent


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def apply_changes(data, changes):
    for change in changes:
        parent = data
        for key in change["path"][:-1]:
            parent = parent[key]
        key = change["path"][-1]
        if change["action"] == "remove":
            del parent[key]
        elif change["action"] == "set":
            parent[key] = copy.deepcopy(change["value"])
        else:
            raise ValueError(f"Unknown fixture action {change['action']}")
    return data


class ContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.validator = ContractValidator()

    def test_existing_probe_cases(self):
        base = read_json(HERE / "fixtures" / "office.exchange.json")
        for case in read_json(HERE / "cases.json"):
            with self.subTest(case=case["name"]):
                data = apply_changes(copy.deepcopy(base), case["changes"])
                issues = self.validator.check_exchange(data["request"], data["response"])
                self.assertEqual(sorted({issue.code for issue in issues}), sorted(case["expected_errors"]), issues)

    def test_existing_mcp_defaults_and_required_parameters(self):
        self.assertEqual(self.validator.check_tool_input("describe_region", {}), [])
        self.assertEqual(self.validator.check_tool_input("describe_region", {"region_id": "R1", "level": "LoD0"}), [])
        self.assertEqual(self.validator.check_tool_input("expand", {"target": "desk"}), [])
        self.assertTrue(self.validator.check_tool_input("expand", {}))
        properties = self.validator.tool_schemas["describe_region"]["properties"]
        self.assertEqual(properties["level"]["default"], "LoD2")
        self.assertEqual(properties["max_instances"]["default"], 20000)

    def test_specification_version_does_not_change_wire_version(self):
        version = (ROOT / "spec" / "VERSION").read_text(encoding="utf-8").strip()
        catalog = read_json(ROOT / "schemas" / "mcp-tools.json")
        self.assertEqual(catalog["specification_version"], version)
        for schema in self.validator.schemas.values():
            self.assertIn(f":{version}:", schema["$id"])
        fixture = read_json(HERE / "fixtures" / "office.exchange.json")
        self.assertEqual(fixture["request"]["schema_version"], 1)
        self.assertNotIn("protocol_version", fixture["request"])

    def test_tool_catalog_reference_and_baseline_cover_the_same_interfaces(self):
        catalog = read_json(ROOT / "schemas" / "mcp-tools.json")
        baseline = read_json(ROOT / "spec" / "BASELINE.json")
        names = [tool["name"] for tool in catalog["tools"]]
        self.assertEqual(len(names), len(set(names)))
        self.assertEqual(catalog["tool_count"], len(names))
        self.assertEqual(baseline["tool_count"], len(names))
        self.assertEqual(set(catalog["origins"]), set(names))
        reference = (ROOT / "spec" / "MCP-TOOLS.md").read_text(encoding="utf-8")
        documented = {line.removeprefix("## ") for line in reference.splitlines() if line.startswith("## ")}
        self.assertEqual(documented, set(names))

    def test_nonfinite_data_is_rejected(self):
        data = read_json(HERE / "fixtures" / "office.exchange.json")["response"]
        data["groups"][0]["instances"][0][0] = float("nan")
        self.assertIn("nonfinite_number", {issue.code for issue in self.validator.check_probe_response(data)})


if __name__ == "__main__":
    unittest.main()
