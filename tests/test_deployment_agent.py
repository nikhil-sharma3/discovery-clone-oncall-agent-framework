import unittest
from types import SimpleNamespace
from typing import get_args
from unittest.mock import Mock, patch

from src.agents.agent_context import AgentRole
from src.agents.core_coordinator import CoreCoordinator
from src.agents.agent_routing_config import AGENT_CATALOG, SERVICE_AGENT_PROMPTS
from src.agents.agent_team import AGENT_ROLES, AgentTeam
from src.agents.tools.remote_mcp_tools import (
    SERVICE_REPOSITORIES,
    create_remote_mcp_tools,
)


class DeploymentAgentTests(unittest.TestCase):
    def test_roles_have_prompts_and_repository_scope(self):
        roles = set(get_args(AgentRole))
        self.assertEqual(roles, set(AGENT_CATALOG))
        self.assertEqual(roles, set(SERVICE_AGENT_PROMPTS))
        self.assertEqual(roles, set(AGENT_ROLES))
        self.assertEqual(roles, set(SERVICE_REPOSITORIES))
        self.assertEqual(
            SERVICE_REPOSITORIES["deployment"], SERVICE_REPOSITORIES["core"]
        )
        prompt = SERVICE_AGENT_PROMPTS["deployment"]
        self.assertIn("hs-eks-prod-api-euw1", prompt)
        self.assertIn("hs-eks-nonprod-api-aps1", prompt)
        self.assertIn("unresolved spelling", prompt)

    def test_all_agents_can_consult_peers_with_shared_guards(self):
        hub = AgentTeam.__new__(AgentTeam)
        hub._config = SimpleNamespace(collaboration_max_rounds=3, agent_max_turns=24)
        hub._direct_tools = {role: [] for role in AGENT_ROLES}

        async def invoke(*args):
            return "findings"

        def as_tool(**kw):
            return SimpleNamespace(name=kw["tool_name"], on_invoke_tool=invoke)

        hub._knowledge = {
            role: SimpleNamespace(as_tool=as_tool, agent=SimpleNamespace(tools=[]))
            for role in AGENT_ROLES
        }
        hub._team_knowledge = {
            "core": hub._knowledge,
            "identity": {
                role: SimpleNamespace(
                    as_tool=as_tool, agent=SimpleNamespace(tools=[])
                )
                for role in AGENT_ROLES
            },
        }

        def make_agent(**kwargs):
            agent = SimpleNamespace(
                tools=kwargs["tools"], as_tool=as_tool, review_delegation=Mock()
            )
            agent.set_tools = lambda tools: setattr(agent, "tools", tools)
            return agent

        with patch("src.agents.core_coordinator.ServiceAgent", side_effect=make_agent):
            router = CoreCoordinator(config=hub._config, llm=None, team=hub)
        for role, agent in router._agents.items():
            delegates = {
                tool.name
                for tool in agent.tools
                if tool.name.startswith("delegate_to_")
            }
            self.assertEqual(
                delegates,
                {"delegate_to_" + peer for peer in AGENT_ROLES if peer != role}
                | {"delegate_to_knowledge"},
            )
            knowledge_delegates = {t.name for t in hub._knowledge[role].agent.tools}
            self.assertEqual(
                knowledge_delegates, {"delegate_to_" + peer for peer in AGENT_ROLES}
            )
            identity_knowledge_delegates = {
                tool.name for tool in hub._team_knowledge["identity"][role].agent.tools
            }
            self.assertEqual(
                identity_knowledge_delegates,
                {"delegate_to_" + peer for peer in AGENT_ROLES},
            )

    def test_deployment_defers_live_schemas_independently_of_query_wording(self):
        hub = AgentTeam.__new__(AgentTeam)
        names = (
            "eks_filter_resources",
            "eks_manage_resource",
            "harness_get",
            "github_get_commit",
            "github_get_file_contents",
        )
        tools = [SimpleNamespace(name=name) for name in names]
        hub._direct_tool_defs = {role: tools for role in AGENT_ROLES}
        hub._mcp_tool_defs = tools
        selected = hub.prepare_tool_selection("and QA?")["deployment"]
        self.assertEqual(selected, set())
        self.assertNotIn("harness_get", selected)
        pipeline = hub.prepare_tool_selection("Why did the pipeline fail?")[
            "deployment"
        ]
        self.assertEqual(pipeline, selected)
        fallback = hub.prepare_tool_selection("EKS unavailable; check Harness history")[
            "deployment"
        ]
        self.assertEqual(fallback, selected)
        hub._direct_tool_defs["deployment"] = [
            tool for tool in tools if not tool.name.startswith("eks_")
        ]
        unavailable = hub.prepare_tool_selection("What version is deployed?")[
            "deployment"
        ]
        self.assertEqual(unavailable, selected)

    def test_eks_region_is_inferred_without_overriding_explicit_region(self):
        client = SimpleNamespace(
            config=SimpleNamespace(server="eks"),
            available_tools=[
                SimpleNamespace(
                    name="list_resources",
                    description="",
                    inputSchema={
                        "type": "object",
                        "properties": {
                            "cluster_name": {"type": "string"},
                            "kind": {"type": "string"},
                            "aws_region": {"type": "string"},
                        },
                        "required": ["cluster_name", "kind"],
                    },
                )
            ],
            approved_name=lambda name: name,
            call_tool=Mock(return_value="{}"),
        )
        tool = create_remote_mcp_tools(client, agent_role="deployment")[0]
        for cluster, region in (
            ("hs-eks-prod-api-apse1", "ap-southeast-1"),
            ("hs-eks-dev-api-aps1", "ap-south-1"),
            ("hs-eks-prod-api-euw1", "eu-west-1"),
        ):
            tool.invoke({"cluster_name": cluster, "kind": "Deployment"})
            self.assertEqual(client.call_tool.call_args.args[1]["aws_region"], region)
        tool.invoke(
            {
                "cluster_name": "hs-eks-prod-api-apse1",
                "kind": "Deployment",
                "aws_region": "explicit-region",
            }
        )
        self.assertEqual(
            client.call_tool.call_args.args[1]["aws_region"], "explicit-region"
        )
        tool.invoke({"cluster_name": "custom-cluster", "kind": "Deployment"})
        self.assertNotIn("aws_region", client.call_tool.call_args.args[1])
