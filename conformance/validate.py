"""Check the existing NeuroMap probe and MCP parameter contracts."""

import argparse
from dataclasses import dataclass
import json
import math
from pathlib import Path

from jsonschema import Draft202012Validator


ROOT = Path(__file__).resolve().parents[1]


@dataclass(frozen=True)
class Issue:
    code: str
    message: str


def nonfinite_numbers(value):
    if isinstance(value, float) and not math.isfinite(value):
        return [Issue("nonfinite_number", "JSON numbers must be finite")]
    children = value.values() if isinstance(value, dict) else value if isinstance(value, list) else []
    return [issue for child in children for issue in nonfinite_numbers(child)]


class ContractValidator:
    def __init__(self):
        self.schemas = {}
        for path in sorted((ROOT / "schemas").glob("*.schema.json")):
            schema = json.loads(path.read_text(encoding="utf-8"))
            Draft202012Validator.check_schema(schema)
            self.schemas[path.name] = schema
        catalog = json.loads((ROOT / "schemas" / "mcp-tools.json").read_text(encoding="utf-8"))
        self.tool_schemas = {tool["name"]: tool["inputSchema"] for tool in catalog["tools"]}

    def structural_issues(self, schema, document):
        issues = nonfinite_numbers(document)
        issues.extend(Issue("schema", f"{error.json_path}: {error.message}") for error in Draft202012Validator(schema).iter_errors(document))
        return issues

    def check_tool_input(self, name, arguments):
        return self.structural_issues(self.tool_schemas[name], arguments)

    def check_probe_response(self, response):
        issues = self.structural_issues(self.schemas["probe-response.schema.json"], response)
        if issues or response["status"] == "error":
            return issues
        if "groups" in response:
            groups = response["groups"]
            if sum(group["n"] for group in groups) != response["total_instances"]:
                issues.append(Issue("count_mismatch", "total_instances must equal the sum of group n values"))
            for group in groups:
                returned = len(group["instances"])
                if returned > group["n"] or (not response["truncated"] and returned != group["n"]):
                    issues.append(Issue("group_count_mismatch", f"Returned rows disagree with n for {group['short']}"))
                if response["truncated"] and group["n"] > 0 and returned == 0:
                    issues.append(Issue("empty_sampled_group", "The probe retains at least one row per nonempty group"))
            fraction = response["sample_fraction"]
            if (response["truncated"] and fraction >= 1) or (not response["truncated"] and fraction != 1):
                issues.append(Issue("sample_fraction_mismatch", "Sampling flag and target fraction disagree"))
        terrain = response.get("terrain", {})
        if terrain.get("present"):
            heights = terrain["heights"]
            if len(heights) != terrain["nrows"] or any(len(row) != terrain["ncols"] for row in heights):
                issues.append(Issue("terrain_shape_mismatch", "Height grid dimensions disagree with nrows/ncols"))
        return issues

    def check_exchange(self, request, response):
        issues = self.structural_issues(self.schemas["probe-request.schema.json"], request)
        issues.extend(self.check_probe_response(response))
        if issues:
            return issues
        if "request_id" in response and response["request_id"] != request["request_id"]:
            issues.append(Issue("request_id_mismatch", "Response request_id must match the bridge request"))
        if response["status"] == "ok" and response["region_id"] != (request["region_id"] or "R1"):
            issues.append(Issue("region_id_mismatch", "Response region_id differs from the probe request"))
        return issues


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("exchange", type=Path)
    args = parser.parse_args()
    try:
        data = json.loads(args.exchange.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or set(data) != {"request", "response"}:
            raise ValueError("Exchange must contain request and response")
        issues = ContractValidator().check_exchange(data["request"], data["response"])
    except (OSError, ValueError) as error:
        print(f"FAIL input: {error}")
        return 1
    for issue in issues:
        print(f"FAIL {issue.code}: {issue.message}")
    if not issues:
        print("PASS current NeuroMap probe contract")
    return int(bool(issues))


if __name__ == "__main__":
    raise SystemExit(main())
