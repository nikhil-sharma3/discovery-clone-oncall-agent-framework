import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from src.agents.agent_router import AgentRouter
from src.agents.agent_routing_config import SERVICE_AGENT_PROMPTS
from src.agents.agent_team import AGENT_ROLES, AgentTeam
from src.agents.research_policy import wants_external_documentation
from src.agents.tools.search_tools import create_search_tools
from src.integrations.rovo_mcp_client import RovoResult


class AtlassianAgentTests(unittest.TestCase):
    def test_explicit_document_requests_route_to_atlassian_and_enable_rovo(self):
        for question in (
            "Read Jira ticket CORE-33954",
            "Find the Confluence runbook for Auth Gateway",
            "Search Rovo for PComp deployment decisions",
            "CORE-33954",
            "https://hotstar.atlassian.net/wiki/spaces/DEV/pages/903905412/Containers",
        ):
            with self.subTest(question=question):
                self.assertEqual(AgentRouter._route_by_clear_ownership(question), "atlassian")
                self.assertTrue(wants_external_documentation(question))
        self.assertEqual(AgentRouter._route_by_clear_ownership("Why is Auth Gateway rejecting tokens?"), "auth_services")
        self.assertFalse(wants_external_documentation("Check Auth Gateway enrichment config"))
        self.assertFalse(wants_external_documentation("Do not use Jira for CORE-33954"))

    def test_atlassian_keeps_rovo_schemas_for_terse_ticket_followup(self):
        team = AgentTeam.__new__(AgentTeam)
        tools = [SimpleNamespace(name=name) for name in ("rovo_jira_get_jira_issue", "rovo_confluence_get_confluence_page")]
        team._direct_tool_defs = {role: tools for role in AGENT_ROLES}
        team._mcp_tool_defs = tools
        self.assertEqual(team.prepare_tool_selection("CORE-33954")["atlassian"], {tool.name for tool in tools})

    def test_atlassian_reuses_shared_search_clients_and_exact_issue_key(self):
        client = SimpleNamespace(
            discovered_read_tools={},
            search_jira=Mock(return_value=RovoResult(sources={"jira": "Ticket details"})),
        )
        tools = {tool.name: tool for tool in create_search_tools(client)}
        for tool in tools.values():
            self.assertIn("atlassian", tool.agent_roles)
        self.assertIn("Ticket details", tools["search_jira"].invoke({"query": "CORE-33954"}))
        self.assertIn("CORE-33954", client.search_jira.call_args.args[0])
        self.assertIn("Do not modify tickets", SERVICE_AGENT_PROMPTS["atlassian"])
