import unittest
from pathlib import Path
from typing import get_args
from unittest.mock import patch

from pydantic import ValidationError

from src.agents.agent_context import AgentRole
from src.agents.agent_routing_config import SERVICE_AGENT_PROMPTS
from src.agents.agent_team import AgentTeam
from src.agents.tools.layout_context import create_layout_context_tools
from src.agents.tools.remote_mcp_tools import (
    OPERATIONAL_REFERENCE_REPOSITORIES,
    SERVICE_REPOSITORIES,
)
from src.integrations.read_only_mcp_client import _validate_scope
from src.llm.tool_call_runtime import _dedup_result


class LayoutContextTests(unittest.TestCase):
    def setUp(self):
        self.tool = create_layout_context_tools()[0]

    def test_selected_topics_do_not_load_other_references(self):
        result = self.tool.invoke(
            {"topics": ["portals", "datastores_revamp", "portals"]}
        )
        self.assertEqual(result.count("Topic: portals"), 1)
        self.assertIn("postgres_config.enabled", result)
        self.assertIn("Formerly Content Ops Dashboard", result)
        self.assertNotIn("Topic: nginx_cache", result)
        self.assertIn("not current runtime evidence", result)

    def test_no_unknown_paths_or_whole_catalogue_reads(self):
        for topics in ([], ["../../.env"], ["unregistered"], ["nginx_cache"] * 4):
            with self.assertRaises(ValidationError):
                self.tool.invoke({"topics": topics})

    def test_every_advertised_topic_is_bundled_and_bounded(self):
        topics = self.tool.args_schema.model_json_schema()["properties"]["topics"][
            "items"
        ]["enum"]
        for topic in topics:
            result = self.tool.invoke({"topics": [topic]})
            self.assertIn("Topic: " + topic, result)
            self.assertGreater(len(result), 800)
            self.assertLess(len(result), 6500)

    def test_only_layout_loads_overview_and_other_service_agents_can_read_topics(self):
        overview = (
            Path(__file__).resolve().parents[1] / "src/agents/context/layout_service.md"
        ).read_text()
        self.assertIn(overview, SERVICE_AGENT_PROMPTS["layout_service"])
        for role in get_args(AgentRole):
            if role != "layout_service":
                self.assertNotIn(overview, SERVICE_AGENT_PROMPTS[role])
            with (
                patch("src.agents.agent_team.create_native_sql_tools", return_value=[]),
                patch("src.agents.agent_team.load_api_tools", return_value=[]),
            ):
                tools = AgentTeam._build_direct_tools(role, None, None, None, None, [])
            self.assertIn("read_layout_context", {tool.name for tool in tools})

    def test_repository_access_includes_proxy_and_shared_retool_sources(self):
        for role in ("layout_service", "core", "deployment"):
            allowed = set(SERVICE_REPOSITORIES[role]) | set(
                OPERATIONAL_REFERENCE_REPOSITORIES
            )
            for repo, path in (
                (
                    "hs-core-layout-service-nginx",
                    "nginx/prod/templates/layout_service_nginx.conf.template",
                ),
                (
                    "retool-applications",
                    "apps/hs-core/Hotstar Page Portal (HoPP) (Formerly Content Ops Dashboard)/functions.rsx",
                ),
            ):
                self.assertIsNone(
                    _validate_scope(
                        "github",
                        "get_file_contents",
                        {
                            "owner": "hotstar",
                            "repo": repo,
                            "path": path,
                        },
                        allowed,
                    )
                )

    def test_new_agent_receives_cached_reference_content(self):
        args, state, log, cache = {"topics": ["nginx_cache"]}, {}, [], {}
        key, output = _dedup_result(self.tool, args, state, log, cache)
        self.assertIsNotNone(key)
        self.assertIsNone(output)
        state["_read_tool_cache"][key] = "Nginx reference"
        self.assertEqual(
            _dedup_result(self.tool, args, state, log, cache)[1], "Nginx reference"
        )
        self.assertIn(
            "cached result", _dedup_result(self.tool, args, state, log, cache)[1]
        )
