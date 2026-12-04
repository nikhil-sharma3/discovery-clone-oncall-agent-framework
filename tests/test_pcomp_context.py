import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import get_args
from unittest.mock import patch

from pydantic import ValidationError

from src.agents.agent_context import AgentRole
from src.agents.agent_routing_config import SERVICE_AGENT_PROMPTS
from src.agents.agent_team import AgentTeam
from src.agents.tools.pcomp_context import create_pcomp_context_tools
from src.llm.tool_call_runtime import _dedup_result


class PcompContextTests(unittest.TestCase):
    def setUp(self):
        self.tool = create_pcomp_context_tools()[0]

    def test_only_selected_topics_are_returned_once(self):
        text = self.tool.invoke(
            {"topics": ["lazy_spaces", "lazy_spaces", "dynamic_layout"]}
        )
        self.assertEqual(text.count("Topic: lazy_spaces"), 1)
        self.assertIn("ResolveSpaceID", text)
        self.assertIn("ResolveWidgetsInSpaceResponse", text)
        self.assertNotIn("Topic: fleets_deployment", text)
        self.assertIn("not current runtime evidence", text)

    def test_schema_blocks_unknown_paths_and_full_catalogue_reads(self):
        for topics in ([], ["../../.env"], ["unregistered"], ["page_flow"] * 4):
            with self.assertRaises(ValidationError):
                self.tool.invoke({"topics": topics})

    def test_all_advertised_references_are_bundled_and_bounded(self):
        topics = self.tool.args_schema.model_json_schema()["properties"]["topics"][
            "items"
        ]["enum"]
        for topic in topics:
            result = self.tool.invoke({"topics": [topic]})
            self.assertIn("Topic: " + topic, result)
            self.assertGreater(len(result), 800)
            self.assertLess(len(result), 6000)

    def test_only_pcomp_loads_the_overview_but_core_can_retrieve_details(self):
        overview = (
            Path(__file__).resolve().parents[1] / "src/agents/context/pcomp.md"
        ).read_text()
        self.assertIn(overview, SERVICE_AGENT_PROMPTS["pcomp"])
        for role in get_args(AgentRole):
            if role != "pcomp":
                self.assertNotIn(overview, SERVICE_AGENT_PROMPTS[role])
            with (
                patch("src.agents.agent_team.create_native_sql_tools", return_value=[]),
                patch("src.agents.agent_team.load_api_tools", return_value=[]),
            ):
                tools = AgentTeam._build_direct_tools(role, None, None, None, None, [])
            self.assertIn("read_pcomp_context", {tool.name for tool in tools})

    def test_deployment_prompt_requires_full_sgp_fleet_and_cell_coverage(self):
        prompt = SERVICE_AGENT_PROMPTS["deployment"]
        self.assertIn("15 expected rows", prompt)
        self.assertIn("page-compositor-gql-fleet-watch", prompt)
        self.assertIn("page-compositor-gql-fleet-ads", prompt)
        self.assertIn("-cell-0", prompt)
        self.assertIn("-cell-x", prompt)
        self.assertIn("single sampled image", prompt)

    def test_cached_context_is_delivered_to_a_new_agent(self):
        tool = SimpleNamespace(name="read_pcomp_context")
        state, log = {}, []
        args = {"topics": ["page_flow"]}
        key, cached = _dedup_result(tool, args, state, log, {})
        self.assertIsNotNone(key)
        self.assertIsNone(cached)
        state["_read_tool_cache"][key] = "page flow reference"
        agent_cache = {}
        self.assertEqual(
            _dedup_result(tool, args, state, log, agent_cache)[1], "page flow reference"
        )
        self.assertIn(
            "cached result", _dedup_result(tool, args, state, log, agent_cache)[1]
        )
