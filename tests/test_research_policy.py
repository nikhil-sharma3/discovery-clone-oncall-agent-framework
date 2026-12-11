import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from pydantic import BaseModel

from agents import Agent, RunContextWrapper
from src.agents.agent_team import AgentTeam
from src.agents.agent_context import AgentContext
from src.agents.verification_agent import VerificationAgent
from src.agents.research_policy import allows_external_documentation
from src.agents.tools.tool_def import ToolDef
from src.llm.run_context import AgentRunContext
from src.llm.tool_to_function import to_function_tool


class Query(BaseModel):
    query: str


class ResearchPolicy(unittest.TestCase):
    def test_agents_can_choose_docs_without_explicit_keyword(self):
        for q in [
            "What config enables proxystate for new platform?",
            "Explain service architecture and contracts",
            "Read repo LLM wiki",
        ]:
            self.assertTrue(allows_external_documentation(q))
        self.assertTrue(
            allows_external_documentation("Find the Confluence rollout runbook")
        )
        self.assertFalse(
            allows_external_documentation(
                "Do not use Confluence for this configuration question"
            )
        )

    def test_tool_schema_and_execution_respect_original_request(self):
        remote = Mock(return_value="should not run")
        tool = to_function_tool(
            ToolDef(
                name="search_confluence",
                description="lookup",
                args_schema=Query,
                func=remote,
            )
        )
        ctx = RunContextWrapper(
            AgentRunContext(request_state={"_external_documentation_allowed": False})
        )
        self.assertFalse(tool.is_enabled(ctx, None))
        output = asyncio.run(tool.on_invoke_tool(ctx, '{"query":"architecture"}'))
        self.assertIn("explicitly disabled", output)
        remote.assert_not_called()
        ctx.context.request_state["_external_documentation_allowed"] = True
        self.assertTrue(tool.is_enabled(ctx, None))

    def test_core_planning_can_use_read_only_documentation_tools_without_doc_keywords(
        self,
    ):
        remote = Mock(return_value="Architecture reference")
        hub = AgentTeam.__new__(AgentTeam)
        hub._config = SimpleNamespace(
            sql_max_calls=0, url_fetch_max_calls=0, rovo_max_calls=0
        )
        docs = to_function_tool(
            ToolDef(
                name="search_confluence",
                description="lookup",
                args_schema=Query,
                func=remote,
            )
        )
        code = to_function_tool(
            ToolDef(
                name="repository_search",
                description="code",
                args_schema=Query,
                func=remote,
            )
        )
        hub._direct_tools = {"core": [docs, code]}
        tools = hub.core_planning_tools()
        self.assertEqual(
            [tool.name for tool in tools], ["search_confluence", "repository_search"]
        )
        ctx = RunContextWrapper(
            AgentRunContext(request_state={"query": "Explain an unfamiliar platform"})
        )
        self.assertTrue(tools[0].is_enabled(ctx, None))
        result = asyncio.run(
            tools[0].on_invoke_tool(ctx, '{"query":"platform design"}')
        )
        self.assertIn("Architecture reference", result)
        remote.assert_called_once()
        self.assertEqual(ctx.context.tool_calls_log[0]["tool"], "search_confluence")

    def test_verification_can_read_docs_but_corrections_and_exhausted_budget_cannot(
        self,
    ):
        doc = to_function_tool(
            ToolDef(
                name="search_confluence",
                description="lookup",
                args_schema=Query,
                func=Mock(return_value="Design context"),
            )
        )
        verifier = VerificationAgent.__new__(VerificationAgent)
        verifier._maximum = 3
        verifier._tool_catalog = {}
        verifier._agent = Agent(name="verification", tools=[doc])
        ctx = AgentContext(query="Explain this boundary", agent_role="core")
        with patch(
            "src.agents.verification_agent.run_agent",
            return_value='{ "is_correct": true }',
        ) as run:
            verifier._run_critic(ctx, "Supported findings", 3)
            self.assertEqual(
                [tool.name for tool in run.call_args.args[0].tools],
                ["search_confluence"],
            )
            self.assertEqual(run.call_args.kwargs["max_turns"], 4)
            ctx.request_state["_external_documentation_allowed"] = False
            verifier._run_critic(ctx, "Supported findings", 3)
            self.assertEqual(run.call_args.args[0].tools, [])
            ctx.request_state["_external_documentation_allowed"] = True
            ctx.verifications.append({"correction_only": True})
            verifier._run_critic(ctx, "Corrected findings", 0)
            self.assertEqual(run.call_args.args[0].tools, [])
            self.assertEqual(run.call_args.kwargs["max_turns"], 1)
            ctx.verifications.clear()
            ctx.request_state["_research_budget_exhausted"] = True
            verifier._run_critic(ctx, "Partial findings", 0)
            self.assertEqual(run.call_args.args[0].tools, [])

    def test_knowledge_delegate_available_unless_user_excludes_docs(self):
        hub = AgentTeam.__new__(AgentTeam)
        hub._config = SimpleNamespace(collaboration_max_rounds=3, agent_max_turns=24)

        async def invoke(*args):
            return "findings"

        hub._knowledge = {
            "auth_services": SimpleNamespace(
                as_tool=lambda **kwargs: SimpleNamespace(
                    **kwargs, on_invoke_tool=invoke
                )
            )
        }
        hub._direct_tools = {"auth_services": []}
        delegate = hub.service_agent_tools("auth_services")[0]
        ctx = RunContextWrapper(AgentRunContext())
        self.assertTrue(delegate.is_enabled(ctx, None))
        ctx.context.request_state["_external_documentation_allowed"] = False
        self.assertFalse(delegate.is_enabled(ctx, None))


if __name__ == "__main__":
    unittest.main()
