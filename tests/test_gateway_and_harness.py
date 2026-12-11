import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from src.agents.tool_selection import select_mcp_tool_names
from src.agents.tools.remote_mcp_tools import (
    _compact_harness_schema,
    _normalize_harness_arguments,
)
from src.integrations.read_only_mcp_client import _validate_scope
from src.llm.gateway_responses_model import GatewayResponsesModel, normalize_tool_names


class GatewayAndHarness(unittest.TestCase):
    def test_execution_diagnosis_routes_execution_id_to_options(self):
        args = {
            "resource_type": "execution",
            "resource_id": "run383",
            "options": {"summary": True, "include_logs": False},
        }
        actual = _normalize_harness_arguments("diagnose", args)
        self.assertEqual(actual["options"]["execution_id"], "run383")
        self.assertNotIn("execution_id", args["options"])
        explicit = {**args, "options": {"execution_id": "explicit"}}
        self.assertEqual(_normalize_harness_arguments("diagnose", explicit), explicit)
        connector = {"resource_type": "connector", "resource_id": "conn"}
        self.assertEqual(_normalize_harness_arguments("diagnose", connector), connector)

    def test_prefixed_alias_only_resolves_to_advertised_tool(self):
        items = [
            SimpleNamespace(type="function_call", name=n, call_id="original")
            for n in [
                "harness-harness_search",
                "github-get_file_contents",
                "harness-harness_delete",
                "harness-harness_get",
            ]
        ]
        normalize_tool_names(items, {"harness_search", "github_get_file_contents"})
        self.assertEqual(
            [i.name for i in items],
            [
                "harness_search",
                "github_get_file_contents",
                "harness-harness_delete",
                "harness-harness_get",
            ],
        )
        self.assertTrue(all(i.call_id == "original" for i in items))

    def test_model_adapter_preserves_usage_and_response_identity(self):
        result = SimpleNamespace(
            output=[
                SimpleNamespace(type="function_call", name="harness-harness_search")
            ],
            raw_usage={"total_tokens": 22},
            response_id="response",
        )
        model = GatewayResponsesModel.__new__(GatewayResponsesModel)
        with patch(
            "agents.models.openai_responses.OpenAIResponsesModel.get_response",
            new=AsyncMock(return_value=result),
        ):
            response = asyncio.run(
                model.get_response(tools=[SimpleNamespace(name="harness_search")])
            )
        self.assertIs(response, result)
        self.assertEqual(response.output[0].name, "harness_search")
        self.assertEqual(response.raw_usage, {"total_tokens": 22})

    def test_deferred_harness_tools_keep_exact_remote_name_resolution(self):
        names = {
            "harness_" + name
            for name in [
                "get",
                "list",
                "search",
                "describe",
                "schema",
                "hd_schema",
                "status",
                "diagnose",
            ]
        }
        selected = select_mcp_tool_names(
            "Why did the PComp Harness pipeline fail in QA?", list(names)
        )
        self.assertEqual(selected, set())
        call = SimpleNamespace(type="function_call", name="harness-harness_describe")
        normalize_tool_names([call], names)
        self.assertEqual(call.name, "harness_describe")

    def test_catalogue_compaction_does_not_change_scope_enums_or_source_schema(self):
        schema = {
            "type": "object",
            "properties": {
                "resource_type": {"type": "string", "enum": ["deploy", "environment"]},
                "resource_scope": {
                    "type": "string",
                    "enum": ["account", "org", "project"],
                },
            },
        }
        slim = _compact_harness_schema(schema)
        self.assertNotIn("enum", slim["properties"]["resource_type"])
        self.assertEqual(
            slim["properties"]["resource_scope"]["enum"], ["account", "org", "project"]
        )
        self.assertIn("enum", schema["properties"]["resource_type"])

    def test_unscoped_project_search_points_to_pipeline_repo(self):
        error = _validate_scope(
            "harness",
            "harness-harness_search",
            {"resource_types": ["service", "deploy", "execution"], "query": "pcomp"},
            set(),
        )
        self.assertIn("harness-ng-projects", error)
        self.assertIsNone(
            _validate_scope(
                "harness",
                "harness-harness_search",
                {
                    "resource_types": ["deploy"],
                    "org_id": "hotstar",
                    "project_id": "bff",
                },
                set(),
            )
        )

    def test_metadata_description_needs_no_project_scope(self):
        self.assertIsNone(
            _validate_scope(
                "harness", "harness_describe", {"resource_type": "deploy"}, set()
            )
        )

    def test_account_discovery_and_project_urls_still_work(self):
        self.assertIsNone(
            _validate_scope(
                "harness",
                "harness_search",
                {"resource_types": ["project"], "resource_scope": "account"},
                set(),
            )
        )
        self.assertIsNone(
            _validate_scope(
                "harness",
                "harness_get",
                {"resource_type": "pipeline", "url": "https://app.harness.io/project"},
                set(),
            )
        )


if __name__ == "__main__":
    unittest.main()
