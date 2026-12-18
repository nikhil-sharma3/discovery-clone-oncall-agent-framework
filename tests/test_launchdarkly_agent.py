import json
import unittest
from typing import get_args
from unittest.mock import MagicMock, patch

import requests
from pydantic import ValidationError

from src.agents.agent_context import AgentRole
from src.agents.agent_routing_config import AGENT_CATALOG, SERVICE_AGENT_PROMPTS
from src.agents.agent_team import AgentTeam
from src.agents.launchdarkly_projects import (
    SERVICE_PROJECTS,
    LaunchDarklyProject,
)
from src.agents.tools.launchdarkly_tools import (
    _selection_hint,
    create_launchdarkly_tools,
)
from src.agents.verification_runtime import format_evidence
from src.config import Config
from src.integrations.launchdarkly_read_client import ReadOnlyLaunchDarklyClient
from tests.config_support import settings_env

TOKEN = "test-service-secret-do-not-output"


def response(data=None, status=200):
    result = MagicMock()
    result.status_code = status
    result.iter_content.return_value = [json.dumps(data or {}).encode()]
    result.__enter__.return_value = result
    return result


def flag():
    return {
        "key": "app.config",
        "name": "App config",
        "_version": 123,
        "variations": [
            {"value": {"settings": {"enabled": True, "api_key": TOKEN}}},
            {"value": False},
        ],
        "environments": {
            "dev": {
                "on": True,
                "targets": [],
                "contextTargets": [],
                "fallthrough": {"variation": 0},
                "offVariation": 1,
                "prerequisites": [{"key": "gate", "variation": 0}],
                "rules": [
                    {
                        "clauses": [{"op": "segmentMatch", "values": ["platforms"]}],
                        "variation": 0,
                    }
                ],
            }
        },
    }


class LaunchDarklyAgentTests(unittest.TestCase):
    def test_fixed_fallthrough_selects_variation_and_redacted_value_in_one_read(self):
        data = flag()
        data["environments"]["dev"].update(
            prerequisites=[], rules=[], targets=[], contextTargets=[]
        )
        with patch(
            "src.integrations.launchdarkly_read_client.requests.get",
            return_value=response(data),
        ) as get:
            output = self.tools()["ld_get_flag"].invoke(
                {
                    "project": "seceng-gateway-prod",
                    "flag_key": "app.config",
                    "environment": "dev",
                }
            )
        selected = json.loads(output)["selection"]
        self.assertEqual(selected["status"], "determined")
        self.assertEqual(selected["variation_index"], 0)
        self.assertEqual(selected["reason"], "FALLTHROUGH")
        self.assertTrue(selected["value"]["settings"]["enabled"])
        self.assertNotIn(TOKEN, output)
        get.assert_called_once()

    def test_off_state_selects_false_value_before_prerequisites_and_rules(self):
        data = flag()
        data["environments"]["dev"]["on"] = False
        selected = _selection_hint(data, "dev")
        self.assertEqual(selected["reason"], "OFF")
        self.assertEqual(selected["variation_index"], 1)
        self.assertIs(selected["value"], False)

    def test_selected_index_stays_known_when_large_value_needs_a_subtree_read(self):
        data = flag()
        data["environments"]["dev"].update(
            prerequisites=[], rules=[], targets=[], contextTargets=[]
        )
        data["variations"][0]["value"] = {
            "platforms": [f"platform-{i}" for i in range(40)]
        }
        hint = _selection_hint(data, "dev")
        self.assertEqual(hint["status"], "determined")
        self.assertEqual(hint["variation_index"], 0)
        self.assertEqual(hint["value_path"], "/0/value")
        self.assertTrue(hint["omitted"])
        self.assertEqual(len(hint["value"]["platforms"]), 20)

    def test_context_dependent_targeting_is_left_for_agent_reasoning(self):
        for field, entries in (
            (
                "rules",
                [
                    {
                        "variation": 0,
                        "clauses": [
                            {"attribute": "region", "op": "in", "values": ["eu"]}
                        ],
                    }
                ],
            ),
            ("prerequisites", [{"key": "parent", "variation": 0}]),
            ("targets", [{"variation": 1, "values": ["a-context"]}]),
            (
                "contextTargets",
                [{"contextKind": "user", "variation": 0, "values": ["a-context"]}],
            ),
        ):
            with self.subTest(field=field):
                data = flag()
                data["environments"]["dev"].update(
                    prerequisites=[], rules=[], targets=[], contextTargets=[]
                )
                data["environments"]["dev"][field] = entries
                hint = _selection_hint(data, "dev")
                self.assertEqual(hint["status"], "infer_from_context")
                self.assertNotIn("variation_index", hint)

    def test_missing_targeting_and_rollout_or_invalid_index_are_not_invented(self):
        data = flag()
        self.assertEqual(_selection_hint(data, "absent")["status"], "needs_targeting")
        env = data["environments"]["dev"]
        env.update(prerequisites=[], rules=[], targets=[], contextTargets=[])
        del env["rules"]
        self.assertEqual(_selection_hint(data, "dev")["status"], "needs_targeting")
        env["rules"] = []
        env["fallthrough"] = {
            "rollout": {
                "variations": [
                    {"variation": 0, "weight": 50000},
                    {"variation": 1, "weight": 50000},
                ]
            }
        }
        self.assertEqual(_selection_hint(data, "dev")["status"], "infer_from_context")
        for index in (None, -1, 10, True):
            env["fallthrough"] = {"variation": index}
            self.assertEqual(_selection_hint(data, "dev")["status"], "needs_value")

    def test_project_registry_is_local_scoped_and_paged(self):
        with patch("src.integrations.launchdarkly_read_client.requests.get") as get:
            tools = self.tools()
            first = json.loads(tools["ld_list_projects"].invoke({"limit": 3}))
            second = json.loads(
                tools["ld_list_projects"].invoke({"limit": 50, "offset": 3})
            )
        get.assert_not_called()
        self.assertEqual(first["total_count"], len(SERVICE_PROJECTS))
        self.assertEqual(first["next_offset"], 3)
        self.assertIsNone(second["next_offset"])
        self.assertEqual(
            {item["key"] for item in first["data"] + second["data"]},
            set(SERVICE_PROJECTS),
        )
        self.assertEqual(set(get_args(LaunchDarklyProject)), set(SERVICE_PROJECTS))

    def test_all_project_tools_block_unapproved_project_before_network(self):
        tools = self.tools()
        cases = {
            "ld_list_environments": {},
            "ld_list_flags": {},
            "ld_get_flag": {"flag_key": "flag", "environment": "production"},
            "ld_get_segment": {"segment_key": "segment", "environment": "production"},
        }
        with patch("src.integrations.launchdarkly_read_client.requests.get") as get:
            for name, args in cases.items():
                for project in (
                    "seceng-iauth-prod",
                    "hs-core-pc-error-library-prod",
                    "some-other-team",
                ):
                    with self.subTest(tool=name, project=project):
                        with self.assertRaises(ValidationError):
                            tools[name].invoke({"project": project, **args})
                        self.assertIn(
                            "owner-approved", tools[name].func(project=project, **args)
                        )
                schema = tools[name].args_schema.model_json_schema()
                self.assertEqual(
                    set(schema["properties"]["project"]["enum"]), set(SERVICE_PROJECTS)
                )
        get.assert_not_called()

    def test_verification_keeps_selected_ld_rules_and_values(self):
        snapshot = {
            "source": "LaunchDarkly",
            "scope": "snapshot only",
            "data": {
                "padding": "x" * 900,
                "material_rule": "platform = kepler",
                "trailing": "y" * 900,
            },
        }
        evidence = format_evidence(
            [
                {
                    "tool": "ld_get_flag",
                    "input": {
                        "project": "seceng-gateway-prod",
                        "flag_key": "f",
                        "environment": "dev",
                    },
                    "output": json.dumps(snapshot),
                }
            ]
        )
        self.assertIn("platform = kepler", evidence)
        self.assertNotIn("middle omitted", evidence)

    def tools(self, client=None):
        return {
            t.name: t
            for t in create_launchdarkly_tools(
                client or ReadOnlyLaunchDarklyClient(TOKEN)
            )
        }

    def test_service_token_is_separate_from_sdk_key_and_not_in_repr(self):
        with settings_env(
            {"LAUNCHDARKLY_SERVICE_TOKEN": TOKEN, "LAUNCHDARKLY_SDK_KEY": "sdk-test"},
            clear=True,
        ):
            config = Config.load()
        self.assertEqual(config.launchdarkly_service_token, TOKEN)
        self.assertEqual(config.launchdarkly_sdk_key, "sdk-test")
        self.assertNotIn(TOKEN, repr(config))
        with settings_env({"LAUNCHDARKLY_PCOMP_SERVICE_TOKEN": TOKEN}, clear=True):
            self.assertEqual(Config.load().launchdarkly_service_token, TOKEN)

    def test_all_endpoints_use_only_fixed_origin_get_and_no_redirects(self):
        client = ReadOnlyLaunchDarklyClient(TOKEN)
        with patch(
            "src.integrations.launchdarkly_read_client.requests.get",
            return_value=response(),
        ) as get:
            client.list_projects()
            client.list_environments("other-project")
            client.list_flags("other-project", "proxy", "dev", 3, 2)
            client.get_flag("other-project", "flag-key", "dev")
            client.get_segment("other-project", "dev", "segment-key")
        self.assertEqual(get.call_count, 5)
        for call in get.call_args_list:
            self.assertTrue(
                call.args[0].startswith("https://app.launchdarkly.com/api/v2/")
            )
            self.assertEqual(call.kwargs["headers"]["Authorization"], TOKEN)
            self.assertFalse(call.kwargs["allow_redirects"])
            self.assertNotIn("data", call.kwargs)
            self.assertNotEqual(call.kwargs.get("verify", True), False)
        search = get.call_args_list[2].kwargs["params"]
        self.assertEqual(search["filter"], "query:proxy")
        self.assertEqual(search["env"], "dev")
        self.assertEqual(search["summary"], "true")

    def test_unrelated_projects_are_supported_when_token_allows(self):
        client = ReadOnlyLaunchDarklyClient(TOKEN)
        with patch(
            "src.integrations.launchdarkly_read_client.requests.get",
            return_value=response({"items": []}),
        ) as get:
            client.list_flags("a-relevant-dependency")
        self.assertIn("/flags/a-relevant-dependency", get.call_args.args[0])

    def test_no_arbitrary_path_or_filter_injection(self):
        client = ReadOnlyLaunchDarklyClient(TOKEN)
        with patch("src.integrations.launchdarkly_read_client.requests.get") as get:
            for bad in (
                "../tokens",
                "https://evil.example",
                "project/../../tokens",
                "..",
            ):
                with self.assertRaises(ValueError):
                    client.list_flags(bad)
            with self.assertRaises(ValueError):
                client.list_flags("p", query="x,state:archived")
            get.assert_not_called()

    def test_success_cache_and_failures_not_cached(self):
        client = ReadOnlyLaunchDarklyClient(TOKEN)
        with patch(
            "src.integrations.launchdarkly_read_client.requests.get",
            side_effect=[response(status=403), response({"items": []})],
        ) as get:
            with self.assertRaisesRegex(ValueError, "HTTP 403"):
                client.list_projects()
            first = client.list_projects()
            second = client.list_projects()
        self.assertIs(first, second)
        self.assertEqual(get.call_count, 2)

    def test_errors_do_not_echo_headers_or_response_secrets(self):
        for status in (301, 401, 403, 404, 429):
            tools = self.tools()
            with patch(
                "src.integrations.launchdarkly_read_client.requests.get",
                return_value=response({"message": TOKEN}, status),
            ):
                output = tools["ld_list_environments"].invoke(
                    {"project": "seceng-gateway-prod"}
                )
            self.assertIn("HTTP " + str(status), output)
            self.assertNotIn(TOKEN, output)
        for error in (
            requests.exceptions.SSLError(TOKEN),
            requests.exceptions.ConnectionError(TOKEN),
        ):
            with patch(
                "src.integrations.launchdarkly_read_client.requests.get",
                side_effect=error,
            ):
                output = self.tools()["ld_list_environments"].invoke(
                    {"project": "seceng-gateway-prod"}
                )
            self.assertTrue(output.startswith("Error:"))
            self.assertNotIn(TOKEN, output)

    def test_environment_sdk_credentials_are_never_returned(self):
        with patch(
            "src.integrations.launchdarkly_read_client.requests.get",
            return_value=response(
                {
                    "items": [
                        {
                            "key": "prod",
                            "name": "Production",
                            "apiKey": TOKEN,
                            "mobileKey": TOKEN,
                            "sdkKey": TOKEN,
                        }
                    ]
                }
            ),
        ):
            output = self.tools()["ld_list_environments"].invoke(
                {"project": "seceng-gateway-prod"}
            )
        self.assertIn("Production", output)
        self.assertNotIn(TOKEN, output)
        self.assertNotIn("apiKey", output)

    def test_listing_preserves_server_pagination_and_requested_limit(self):
        data = {
            "items": [{"key": f"f{i}", "name": f"Flag {i}"} for i in range(30)],
            "totalCount": 200,
        }
        with patch(
            "src.integrations.launchdarkly_read_client.requests.get",
            return_value=response(data),
        ):
            result = json.loads(
                self.tools()["ld_list_flags"].invoke(
                    {"project": "seceng-gateway-prod", "limit": 30, "offset": 60}
                )
            )
        self.assertEqual(len(result["data"]), 30)
        self.assertEqual(result["offset"], 60)
        self.assertEqual(result["next_offset"], 90)
        self.assertEqual(result["total_count"], 200)

    def test_targeting_retains_evaluation_gates_without_claiming_context_evaluation(
        self,
    ):
        with patch(
            "src.integrations.launchdarkly_read_client.requests.get",
            return_value=response(flag()),
        ):
            result = json.loads(
                self.tools()["ld_get_flag"].invoke(
                    {
                        "project": "seceng-gateway-prod",
                        "flag_key": "app.config",
                        "environment": "dev",
                    }
                )
            )
        self.assertTrue(result["data"]["on"])
        self.assertEqual(result["data"]["prerequisites"][0]["key"], "gate")
        self.assertEqual(result["data"]["rules"][0]["clauses"][0]["op"], "segmentMatch")
        self.assertIn("application consumption is a separate question", result["scope"])
        self.assertEqual(result["selection"]["status"], "infer_from_context")

    def test_large_json_flags_support_precise_subtree_reads_and_redaction(self):
        tools = self.tools()
        args = {
            "project": "seceng-gateway-prod",
            "flag_key": "app.config",
            "environment": "dev",
            "section": "variations",
        }
        with patch(
            "src.integrations.launchdarkly_read_client.requests.get",
            return_value=response(flag()),
        ):
            output = tools["ld_get_flag"].invoke(args)
            targeted = json.loads(
                tools["ld_get_flag"].invoke(
                    {**args, "path": "/0/value/settings/enabled"}
                )
            )
            denied = tools["ld_get_flag"].invoke(
                {**args, "path": "/0/value/settings/api_key"}
            )
            scalar = json.loads(
                tools["ld_get_flag"].invoke({**args, "path": "/1/value"})
            )
            invalid = tools["ld_get_flag"].invoke({**args, "path": "/-1"})
        self.assertNotIn(TOKEN, output)
        self.assertTrue(targeted["data"])
        self.assertIs(scalar["data"], False)
        self.assertIn("Credential fields", denied)
        self.assertIn("does not exist", invalid)

    def test_segment_lists_are_bounded_and_paged_explicitly(self):
        with patch(
            "src.integrations.launchdarkly_read_client.requests.get",
            return_value=response(
                {"key": "s", "included": [f"u{i}" for i in range(60)], "rules": []}
            ),
        ):
            result = json.loads(
                self.tools()["ld_get_segment"].invoke(
                    {
                        "project": "seceng-gateway-prod",
                        "environment": "dev",
                        "segment_key": "s",
                        "path": "/included",
                        "offset": 20,
                        "limit": 10,
                    }
                )
            )
        self.assertEqual(result["data"][0], "u20")
        self.assertEqual(result["next_offset"], 30)
        self.assertEqual(result["total_items"], 60)

    def test_agent_routing_and_team_access(self):
        self.assertIn("launchdarkly", get_args(AgentRole))
        self.assertIn("launchdarkly", AGENT_CATALOG)
        self.assertIn("hs-core-pc-error-lib", SERVICE_AGENT_PROMPTS["launchdarkly"])
        for role in get_args(AgentRole):
            with (
                patch("src.agents.agent_team.load_api_tools", return_value=[]),
                patch("src.agents.agent_team.create_native_sql_tools", return_value=[]),
            ):
                tools = AgentTeam._build_direct_tools(
                    role,
                    None,
                    None,
                    None,
                    None,
                    [],
                    launchdarkly_tools=list(self.tools().values()),
                )
            self.assertTrue(set(self.tools()).issubset({t.name for t in tools}))
        with self.assertRaises(ValidationError):
            self.tools()["ld_get_flag"].invoke(
                {
                    "project": "seceng-gateway-prod",
                    "flag_key": "x",
                    "environment": "dev",
                    "section": "update",
                }
            )
