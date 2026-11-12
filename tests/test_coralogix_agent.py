import unittest
from types import SimpleNamespace
from typing import get_args
from unittest.mock import Mock

from pydantic import ValidationError

from src.agents.agent_context import AgentRole
from src.agents.agent_router import AgentRouter
from src.agents.agent_team import AGENT_ROLES, AgentTeam
from src.agents.tools.coralogix_context import create_coralogix_context_tools
from src.agents.tools.coralogix_tools import create_coralogix_tools


def telemetry_client(environment):
    return SimpleNamespace(
        config=SimpleNamespace(environment=environment, environment_names=[]),
        has_logs=True,
        has_promql_instant=True,
        has_promql_range=True,
        discovered_read_tools={},
        query_logs=Mock(return_value=f"{environment} logs"),
        query_promql_instant=Mock(return_value=f"{environment} metrics"),
        query_promql_range=Mock(return_value=f"{environment} metric range"),
    )


class CoralogixAgentTests(unittest.TestCase):
    def test_explicit_telemetry_requests_route_to_coralogix_without_stealing_code_or_deployment(self):
        route = AgentRouter._route_by_clear_ownership
        for query in (
            "Show PComp logs in QA",
            "Query prod GQL PromQL latency",
            "Compare Auth Gateway error rate in prod and PP",
            "Get PComp pod CPU metrics in prod",
            "Search Coralogix for failing enrich requests",
        ):
            self.assertEqual(route(query), "coralogix", query)
        self.assertEqual(route("Which commit is deployed for PComp?"), "deployment")
        self.assertEqual(route("Find the metric definition in PComp code"), "pcomp")
        self.assertIsNone(route("GraphQL query deduplication metrics"))
        self.assertEqual(route("Why does Auth Gateway reject expired tokens?"), "auth_services")
        self.assertEqual(route("Find the Confluence runbook for GQL metrics"), "atlassian")

    def test_both_connections_keep_queries_and_label_discovery_for_terse_followup(self):
        team = AgentTeam.__new__(AgentTeam)
        query_tools = {
            f"query_coralogix_{env}_{kind}"
            for env in ("prod", "nonprod")
            for kind in ("logs", "promql_instant", "promql_range")
        }
        metadata_tools = {
            f"coralogix_{env}_{operation}"
            for env in ("prod", "nonprod")
            for operation in ("get_metric_labels", "get_metric_label_values", "search_for_fields", "query_dataprime")
        }
        excluded = {"coralogix_prod_ai_center_get_model_pricing", "coralogix_nonprod_show_dataprime_command_details"}
        tools = [SimpleNamespace(name=name) for name in query_tools | metadata_tools | excluded]
        team._direct_tool_defs = {role: tools for role in AGENT_ROLES}
        team._mcp_tool_defs = tools
        selection = team.prepare_tool_selection("and that pod?")["coralogix"]
        self.assertTrue((query_tools | metadata_tools).issubset(selection))
        self.assertFalse(excluded & selection)

    def test_prod_and_nonprod_tools_use_their_own_client_and_are_shared_with_the_team(self):
        clients = {env: telemetry_client(env) for env in ("prod", "nonprod")}
        tools = {tool.name: tool for client in clients.values() for tool in create_coralogix_tools(client)}
        for tool in tools.values():
            self.assertEqual(set(tool.agent_roles), set(get_args(AgentRole)))
        self.assertEqual(
            tools["query_coralogix_prod_promql_instant"].invoke({"query": 'up{namespace="hs-core"}'}), "prod metrics"
        )
        self.assertEqual(
            tools["query_coralogix_nonprod_logs"].invoke({"service": "page-compositor-gql", "query_text": "timeout"}),
            "nonprod logs",
        )
        clients["nonprod"].query_promql_instant.assert_not_called()
        clients["prod"].query_logs.assert_not_called()

    def test_context_is_selected_and_reuses_shared_topology_without_loading_every_reference(self):
        tool = create_coralogix_context_tools()[0]
        self.assertEqual(set(tool.agent_roles), set(get_args(AgentRole)))
        labels = tool.invoke({"topics": ["labels", "labels"]})
        self.assertEqual(labels.count("Topic: labels"), 1)
        self.assertNotIn("Topic: queries", labels)
        topology = tool.invoke({"topics": ["topology"]})
        self.assertIn("hs-eks-prod2-api-apse1", topology)
        self.assertIn("page-compositor-gql-fleet-watch", topology)
        self.assertNotIn("Use Harness for execution", topology)
        for args in ({"topics": ["../deployment"]}, {"topics": ["labels", "queries", "topology"]}):
            with self.assertRaises(ValidationError):
                tool.invoke(args)
