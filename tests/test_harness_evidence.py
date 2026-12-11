import json
import unittest
from types import SimpleNamespace

from src.agents.harness_evidence import compact_harness_evidence
from src.agents.verification_runtime import format_evidence
from src.integrations.read_only_mcp_client import _render_result


class HarnessEvidence(unittest.TestCase):
    def test_mcp_structured_and_text_copies_produce_one_json_document(self):
        payload = {
            "executionId": "run383",
            "inputSetYaml": "tag: actual-image",
            "inputSetTemplateYaml": "tag: <+input>",
        }
        response = SimpleNamespace(
            structuredContent=payload,
            isError=False,
            content=[SimpleNamespace(text=json.dumps(payload, indent=2))],
        )
        rendered = _render_result(response)
        self.assertEqual(json.loads(rendered), payload)
        self.assertIn("actual-image", compact_harness_evidence("harness_get", rendered))

    def test_legacy_duplicate_json_retains_late_targets_and_resolved_inputs(self):
        payload = {"executionId": "run383", "inputSetYaml": "tag: actual-image"}
        text = json.dumps(payload) + "\n" + json.dumps(payload, indent=2)
        self.assertIn("actual-image", compact_harness_evidence("harness_get", text))
        self.assertIsNone(
            compact_harness_evidence("harness_get", text + '\n{"error":"failed"}')
        )

    def test_distinct_text_and_errors_are_not_silently_discarded(self):
        response = SimpleNamespace(
            structuredContent={"partial": True},
            isError=True,
            content=[SimpleNamespace(text="Warning: incomplete data")],
        )
        result = _render_result(response)
        self.assertIn("MCP tool reported an error", result)
        self.assertIn("Warning: incomplete data", result)

    def test_resolved_inputs_survive_large_placeholder_template(self):
        inputs = "pipeline:\n  tag: 2026.11.04-12.42.22-605e57873\n  StartDeploymentFrom: preprod"
        output = {
            "executionId": "run383",
            "inputSetYaml": inputs,
            "inputSetTemplateYaml": "<+input>" * 10000,
        }
        result = format_evidence(
            [
                {
                    "tool": "harness_get",
                    "input": {"resource_type": "execution_inputs"},
                    "output": json.dumps(output),
                }
            ]
        )
        self.assertIn("605e57873", result)
        self.assertIn("preprod", result)
        self.assertNotIn("<+input>", result)

    def test_late_parallel_targets_survive_without_changing_run_status(self):
        stages = [{"name": f"dev-{i}", "status": "Skipped"} for i in range(30)]
        stages.append(
            {
                "identifier": "parallel",
                "steps": [
                    {"name": "prod-sgp cell-0", "status": "Success"},
                    {"name": "prod-eu cell-x", "status": "Expired"},
                ],
            }
        )
        payload = {
            "execution": {
                "execution": {"id": "run383", "status": "Expired"},
                "stages": stages,
                "openInHarness": "https://example/run383",
            }
        }
        result = json.loads(
            compact_harness_evidence("harness_diagnose", json.dumps(payload))
        )
        self.assertEqual(result["execution"]["status"], "Expired")
        self.assertEqual(result["stages"][-1]["steps"][0]["status"], "Success")
        evidence = format_evidence(
            [{"tool": "harness_diagnose", "output": json.dumps(payload)}]
        )
        self.assertIn("prod-sgp cell-0", evidence)
        self.assertIn("prod-eu cell-x", evidence)
        self.assertNotIn("middle omitted", evidence)

    def test_older_target_finding_is_not_lost_after_later_investigation(self):
        calls = [
            {
                "tool": "harness_get",
                "input": {"resource_id": "old-dev"},
                "output": json.dumps(
                    {"executionId": "old-dev", "inputSetYaml": "tag: last-dev-image"}
                ),
            }
        ]
        calls += [
            {
                "tool": "harness_get",
                "input": {"resource_id": str(i)},
                "output": "other target metadata",
            }
            for i in range(30)
        ]
        self.assertIn("last-dev-image", format_evidence(calls))

    def test_unrecognized_or_invalid_results_are_not_reinterpreted(self):
        for output in ("authentication failed", "{}", "[]", '{"error":"unavailable"}'):
            self.assertIsNone(compact_harness_evidence("harness_get", output))
        self.assertIsNone(
            compact_harness_evidence(
                "github_get_file_contents", '{"inputSetYaml":"not harness"}'
            )
        )
