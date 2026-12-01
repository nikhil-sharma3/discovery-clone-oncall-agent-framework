import json
import unittest
from unittest.mock import Mock

from pydantic import BaseModel

from agents import RunContextWrapper
from src.agents.runtime_scope import (
    RuntimeTarget,
    create_runtime_scope_tools,
    runtime_scope_error,
)
from src.agents.tools.tool_def import ToolDef
from src.llm.run_context import AgentRunContext, current_request_context
from src.llm.tool_to_function import to_function_tool


class ScopeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.run = AgentRunContext(request_state={"query": "Check deployment in QA"})
        self.ctx = RunContextWrapper(self.run)
        self.token = current_request_context.set(self.run)

    def tearDown(self):
        current_request_context.reset(self.token)

    async def resolve(self, **changes):
        arguments = dict(
            environment="QA",
            targets=[{"provider": "eks", "target": "qa-cluster"}],
            basis="user",
            source_excerpt="deployment in QA",
            reason="Inventory maps QA to qa-cluster.",
        )
        arguments.update(changes)
        return await to_function_tool(create_runtime_scope_tools()[0]).on_invoke_tool(
            self.ctx, json.dumps(arguments)
        )

    async def test_unresolved_scope_blocks_actual_provider_execution(self):
        class ClusterInput(BaseModel):
            cluster_name: str

        invoke = Mock(return_value="live image")
        sdk_tool = to_function_tool(
            ToolDef("eks_filter_resources", "Read", invoke, ClusterInput)
        )
        result = await sdk_tool.on_invoke_tool(
            self.ctx, '{"cluster_name":"qa-cluster"}'
        )
        self.assertIn("scope unresolved", result)
        invoke.assert_not_called()
        await self.resolve()
        self.assertEqual(
            await sdk_tool.on_invoke_tool(self.ctx, '{"cluster_name":"qa-cluster"}'),
            "live image",
        )
        invoke.assert_called_once()

    async def test_scope_does_not_authorize_other_clusters_or_ld_environments(self):
        await self.resolve()
        state = self.run.request_state
        self.assertIsNone(
            runtime_scope_error(
                "eks_filter_resources", {"cluster_name": "qa-cluster"}, state
            )
        )
        self.assertIsNotNone(
            runtime_scope_error(
                "eks_filter_resources", {"cluster_name": "prod-cluster"}, state
            )
        )
        self.assertIsNotNone(
            runtime_scope_error(
                "ld_get_flag",
                {"project": "seceng-gateway-prod", "environment": "prod"},
                state,
            )
        )

    async def test_code_and_catalog_discovery_do_not_require_runtime_scope(self):
        for name, arguments in [
            ("repository_search", {"repo": "auth"}),
            ("ld_list_environments", {"project": "seceng-gateway-prod"}),
            ("eks_list_clusters", {}),
            ("ld_list_flags", {"project": "seceng-gateway-prod"}),
        ]:
            self.assertIsNone(
                runtime_scope_error(name, arguments, self.run.request_state)
            )

    async def test_fabricated_scope_source_is_rejected(self):
        result = await self.resolve(source_excerpt="Production SGP is affected")
        self.assertIn("Scope not resolved", result)
        self.assertNotIn("_runtime_scope", self.run.request_state)

    async def test_eks_scope_keeps_cluster_and_namespace_separate(self):
        await self.resolve(
            targets=[{"provider": "eks", "target": "qa-cluster", "namespace": "auth"}]
        )
        self.assertEqual(
            self.run.request_state["_runtime_scope"]["targets"],
            [{"provider": "eks", "target": "qa-cluster", "namespace": "auth"}],
        )
        self.assertIsNone(
            runtime_scope_error(
                "eks_filter_resources",
                {"cluster_name": "qa-cluster"},
                self.run.request_state,
            )
        )

    def test_eks_scope_rejects_combined_cluster_and_namespace(self):
        with self.assertRaisesRegex(ValueError, "exact cluster name only"):
            RuntimeTarget(provider="eks", target="qa-cluster/auth")

    def test_launchdarkly_scope_rejects_namespace_field(self):
        with self.assertRaisesRegex(ValueError, "only valid for EKS"):
            RuntimeTarget(
                provider="launchdarkly",
                target="service/project",
                namespace="auth",
            )

    async def test_existing_evidence_can_resolve_scope_and_explicit_comparison_can_span_targets(
        self,
    ):
        self.run.tool_calls_log.append(
            {"tool": "read_incident", "output": "Affected region: production EU"}
        )
        await self.resolve(
            environment="production EU",
            basis="evidence",
            source_excerpt="Affected region: production EU",
            targets=[
                {"provider": "launchdarkly", "target": "seceng-gateway-prod/prod-eu"}
            ],
        )
        self.assertIsNone(
            runtime_scope_error(
                "ld_get_flag",
                {"project": "seceng-gateway-prod", "environment": "prod-eu"},
                self.run.request_state,
            )
        )
        self.run.request_state["query"] = "Compare deployments across QA and production"
        await self.resolve(
            environment="QA and production",
            source_excerpt="across QA and production",
            targets=[
                {"provider": "eks", "target": "qa-cluster"},
                {"provider": "eks", "target": "prod-cluster"},
            ],
        )
        for target in ("qa-cluster", "prod-cluster"):
            self.assertIsNone(
                runtime_scope_error(
                    "eks_filter_resources",
                    {"cluster_name": target},
                    self.run.request_state,
                )
            )
