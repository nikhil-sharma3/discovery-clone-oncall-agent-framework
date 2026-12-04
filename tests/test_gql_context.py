import unittest
from typing import get_args
from unittest.mock import Mock, patch

from pydantic import ValidationError

from src.agents.agent_context import AgentRole
from src.agents.agent_routing_config import SERVICE_AGENT_PROMPTS
from src.agents.agent_team import AgentTeam
from src.agents.tools.gql_context import create_gql_context_tools
from src.agents.tools.hive_schema import create_hive_schema_tools


class GqlContextTests(unittest.TestCase):
    def test_every_topic_is_available_with_small_selected_reads(self):
        tool = create_gql_context_tools()[0]
        topic_schema = tool.args_schema.model_json_schema()["properties"]["topics"][
            "items"
        ]
        for topic in topic_schema["enum"]:
            output = tool.invoke({"topics": [topic]})
            self.assertIn("Topic: " + topic, output)
            self.assertLess(len(output), 6000)
        self.assertEqual(
            tool.invoke({"topics": ["hive_schema", "hive_schema"]}).count(
                "Topic: hive_schema"
            ),
            1,
        )
        with self.assertRaises(ValidationError):
            tool.invoke({"topics": ["../.env"]})
        with self.assertRaises(ValidationError):
            tool.invoke({"topics": topic_schema["enum"]})

    def test_only_gql_preloads_overview_and_all_peers_can_read_topics(self):
        marker = "GQL Router architecture context"
        self.assertIn(marker, SERVICE_AGENT_PROMPTS["gql_router"])
        self.assertIn("read_hive_schema", SERVICE_AGENT_PROMPTS["gql_router"])
        for role in get_args(AgentRole):
            if role != "gql_router":
                self.assertNotIn(marker, SERVICE_AGENT_PROMPTS[role])
            with (
                patch("src.agents.agent_team.load_api_tools", return_value=[]),
                patch("src.agents.agent_team.create_native_sql_tools", return_value=[]),
            ):
                hive = create_hive_schema_tools(Mock())[0]
                tools = AgentTeam._build_direct_tools(
                    role, None, None, None, None, [], hive_tools=[hive]
                )
                self.assertTrue(
                    {"read_gql_context", "read_hive_schema"}.issubset(
                        {t.name for t in tools}
                    )
                )

    def test_context_separates_schema_source_from_live_loaded_state(self):
        tool = create_gql_context_tools()[0]
        schema = tool.invoke({"topics": ["hive_schema"]})
        self.assertIn("not evidence that a", SERVICE_AGENT_PROMPTS["gql_router"])
        self.assertIn("boot-download-supergraph.sh", schema)
        deployment = tool.invoke({"topics": ["deployment"]})
        self.assertIn("apollo-rust-gateway", deployment)
        self.assertIn("0861f94", deployment)
        self.assertIn("3aba782", deployment)
        plugins = tool.invoke({"topics": ["custom_plugins"]})
        self.assertIn("PR #203", plugins)
        self.assertIn("RESPONSE_CACHING", plugins)
        self.assertIn("x-hs-gql-cache-keys", plugins)
