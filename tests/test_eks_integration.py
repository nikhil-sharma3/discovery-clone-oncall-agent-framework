import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from pydantic import ValidationError

from src.agents.tool_selection import mcp_provider_for_tool, select_mcp_tool_names
from src.agents.tools.remote_mcp_tools import create_remote_mcp_tools
from src.config import Config, RemoteReadOnlyMcpConfig
from src.integrations.read_only_mcp_client import (
    ReadOnlyMcpClient,
    _canonical_remote_name,
    _validate_scope,
    is_read_only_tool_name,
)
from src.llm.gateway_responses_model import normalize_tool_names
from tests.config_support import settings_env


def resource_client():
    client = ReadOnlyMcpClient.__new__(ReadOnlyMcpClient)
    client.config = RemoteReadOnlyMcpConfig(
        server="eks", base_url="https://example.org/mcp", api_key="test-only"
    )
    client._available_tools = [
        SimpleNamespace(
            name="manage_resource",
            annotations=None,
            description="CRUD",
            inputSchema={
                "type": "object",
                "properties": {
                    "cluster_name": {"type": "string"},
                    "kind": {"type": "string"},
                    "operation": {
                        "type": "string",
                        "enum": ["read", "create", "patch", "delete"],
                    },
                    "body": {"type": "object", "additionalProperties": True},
                },
                "required": ["cluster_name", "kind"],
            },
        )
    ]
    client._session = Mock()
    return client


class EksIntegration(unittest.TestCase):
    def test_optional_connection_requires_its_own_virtual_key(self):
        with settings_env(
            {"BIFROST_HARNESS_MCP_API_KEY": "other-provider"}, clear=True
        ):
            self.assertIsNone(Config.load().eks_mcp)
        with settings_env(
            {
                "BIFROST_EKS_MCP_API_KEY": "test-only",
                "BIFROST_REMOTE_MCP_BASE_URL": "https://example.org/mcp",
            },
            clear=True,
        ):
            conf = Config.load().eks_mcp
            self.assertEqual(conf.server, "eks")
            self.assertEqual(conf.base_url, "https://example.org/mcp")
            self.assertEqual(conf.api_key_header, "x-bf-vk")
        with settings_env(
            {
                "BIFROST_EKS_MCP_API_KEY": "test-only",
                "BIFROST_EKS_MCP_BASE_URL": "https://example.org/eks",
            },
            clear=True,
        ):
            self.assertEqual(Config.load().eks_mcp.base_url, "https://example.org/eks")

    def test_domain_readers_and_mutating_operations_are_separated(self):
        for name in (
            "trace_service_path",
            "diagnose_service",
            "inspect_workload",
            "filter_resources",
            "get_cluster_context",
            "manage_resource",
        ):
            self.assertTrue(is_read_only_tool_name(name, "eks"), name)
        for name in (
            "exec_in_pod",
            "test_connectivity",
            "delete_resource",
            "restart_pod",
            "exec_command",
        ):
            self.assertFalse(
                is_read_only_tool_name(name, "eks", {"readOnlyHint": True}), name
            )
        self.assertFalse(
            is_read_only_tool_name(
                "get_cluster_context", "eks", {"destructiveHint": True}
            )
        )

    def test_resource_schema_hides_mutations_and_runtime_blocks_them_before_network(
        self,
    ):
        client = resource_client()
        tool = create_remote_mcp_tools(client)[0]
        self.assertEqual(tool.name, "eks_manage_resource")
        self.assertEqual(
            set(tool.agent_roles),
            {
                "pcomp",
                "gql_router",
                "layout_service",
                "auth_services",
                "deployment",
                "launchdarkly",
                "atlassian",
                "coralogix",
                "core",
            },
        )
        schema = tool.args_schema.model_json_schema()
        self.assertNotIn("body", schema["properties"])
        with self.assertRaises(ValidationError):
            tool.invoke(
                {"cluster_name": "prod4", "kind": "Deployment", "operation": "patch"}
            )
        for args in (
            {"operation": "patch"},
            {"operation": "read", "body": {"spec": {"replicas": 0}}},
        ):
            result = client.call_tool(
                "manage_resource",
                {"cluster_name": "prod4", "kind": "Deployment", **args},
                allowed_repositories=set(),
            )
            self.assertIn("only permits", result)
        client._session.call_tool.assert_not_called()

    def test_target_and_secret_guards(self):
        self.assertIn(
            "unresolved", _validate_scope("eks", "get_cluster_context", {}, set())
        )
        self.assertIsNone(
            _validate_scope("eks", "get_platform_architecture", {}, set())
        )
        self.assertIsNone(
            _validate_scope(
                "eks", "list_resources", {"cluster_name": "prod4", "kind": "Pod"}, set()
            )
        )
        self.assertIn(
            "Secret",
            _validate_scope(
                "eks",
                "manage_resource",
                {"cluster_name": "prod4", "kind": "Secret"},
                set(),
            ),
        )

    def test_workload_selection_and_aliases(self):
        names = [
            "eks_get_cluster_context",
            "eks_inspect_workload",
            "eks_manage_resource",
            "harness_get",
            "github_search_code",
        ]
        for question in (
            "What image is running in the auth pods?",
            "Check namespace auth in prod4 cluster",
            "Why are pods pending?",
            "What version is deployed?",
        ):
            self.assertEqual(select_mcp_tool_names(question, names), set())
        self.assertNotIn(
            "eks_inspect_workload",
            select_mcp_tool_names("Explain token parsing code", names),
        )
        self.assertEqual(mcp_provider_for_tool("eks_inspect_workload"), "eks")
        self.assertEqual(
            _canonical_remote_name("eks", "eks-mcp-server-get_cluster_context"),
            "get_cluster_context",
        )
        call = SimpleNamespace(type="function_call", name="eks-eks_inspect_workload")
        normalize_tool_names([call], set(names))
        self.assertEqual(call.name, "eks_inspect_workload")
