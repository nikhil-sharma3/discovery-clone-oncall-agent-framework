import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from pydantic import BaseModel

from agents import RunContextWrapper
from src.agents.agent_team import AgentTeam
from src.agents.research_policy import wants_external_documentation
from src.agents.tools.tool_def import ToolDef
from src.llm.run_context import AgentRunContext
from src.llm.tool_to_function import to_function_tool


class Query(BaseModel):
    query: str


class ResearchPolicy(unittest.TestCase):
    def test_code_and_repo_wiki_do_not_enable_atlassian(self):
        for q in [
            "What config enables proxystate for new platform?",
            "Explain service architecture and contracts",
            "Read repo LLM wiki",
        ]:
            self.assertFalse(wants_external_documentation(q))
        self.assertTrue(wants_external_documentation("Find the Confluence rollout runbook"))
        self.assertFalse(wants_external_documentation("Do not use Confluence for this configuration question"))

    def test_tool_schema_and_execution_respect_original_request(self):
        remote = Mock(return_value="should not run")
        tool = to_function_tool(ToolDef(name="search_confluence", description="lookup", args_schema=Query, func=remote))
        ctx = RunContextWrapper(AgentRunContext(request_state={"_external_documentation_requested": False}))
        self.assertFalse(tool.is_enabled(ctx, None))
        output = asyncio.run(tool.on_invoke_tool(ctx, '{"query":"architecture"}'))
        self.assertIn("not requested", output)
        remote.assert_not_called()
        ctx.context.request_state["_external_documentation_requested"] = True
        self.assertTrue(tool.is_enabled(ctx, None))

    def test_knowledge_delegate_not_exposed_for_config_question(self):
        hub = AgentTeam.__new__(AgentTeam)
        hub._config = SimpleNamespace(collaboration_max_rounds=3, agent_max_turns=24)

        async def invoke(*args):
            return "findings"

        hub._knowledge = {
            "auth_services": SimpleNamespace(as_tool=lambda **kwargs: SimpleNamespace(**kwargs, on_invoke_tool=invoke))
        }
        hub._direct_tools = {"auth_services": []}
        delegate = hub.service_agent_tools("auth_services")[0]
        ctx = RunContextWrapper(AgentRunContext())
        self.assertFalse(delegate.is_enabled(ctx, None))
        ctx.context.request_state["_external_documentation_requested"] = True
        self.assertTrue(delegate.is_enabled(ctx, None))


if __name__ == "__main__":
    unittest.main()
