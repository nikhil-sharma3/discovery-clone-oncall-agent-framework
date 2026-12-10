import asyncio
import json
import unittest
from unittest.mock import Mock, patch

from agents import (
    Agent,
    Model,
    ModelResponse,
    RunConfig,
    Runner,
    RunContextWrapper,
    Usage,
)
from openai.types.responses import (
    ResponseFunctionToolCall,
    ResponseOutputMessage,
    ResponseOutputText,
)
from pydantic import BaseModel

from src.agents.agent_team import AGENT_ROLES, AgentTeam, _quotas_for
from src.agents.investigation import InvestigationInput, successful_calls
from src.agents.tools.knowledge_search import search_agentic, search_vector
from src.agents.tools.learning_facts import grounded_facts
from src.agents.verification_agent import VerificationAgent
from src.llm.tool_call_runtime import _consume_quota
from src.agents.tools.tool_def import ToolDef
from src.config import Config
from src.llm.run_context import AgentRunContext, current_request_context
from src.llm.tool_catalog import create_tool_catalog
from src.llm.tool_to_function import bind_tools
from tests.config_support import settings_env


class EmptyInput(BaseModel):
    pass


def tool(name, reader=None):
    return ToolDef(
        name=name,
        description=f"Read evidence using {name}",
        func=reader or (lambda: "evidence"),
        args_schema=EmptyInput,
    )


class ActivationModel(Model):
    """Exercise the real SDK loop without an LLM or network."""

    def __init__(self):
        self.inventories = []

    async def get_response(self, **kwargs):
        self.inventories.append({value.name for value in kwargs["tools"]})
        turn = len(self.inventories)
        if turn == 1:
            output = [
                ResponseFunctionToolCall(
                    type="function_call",
                    call_id="activate",
                    name="discover_tools",
                    arguments=json.dumps({"search": "harness", "offset": 0}),
                )
            ]
        elif turn == 2:
            output = [
                ResponseFunctionToolCall(
                    type="function_call",
                    call_id="read",
                    name="harness_get",
                    arguments="{}",
                )
            ]
        else:
            output = [
                ResponseOutputMessage(
                    id="answer",
                    type="message",
                    role="assistant",
                    status="completed",
                    content=[
                        ResponseOutputText(
                            type="output_text",
                            text="Found deployment evidence",
                            annotations=[],
                        )
                    ],
                )
            ]
        return ModelResponse(
            output=output, usage=Usage(), response_id=f"response-{turn}"
        )

    def stream_response(self, **kwargs):
        raise NotImplementedError


class ToolCatalogueTests(unittest.TestCase):
    def setUp(self):
        self.context = AgentRunContext()
        self.token = current_request_context.set(self.context)

    def tearDown(self):
        current_request_context.reset(self.token)

    def test_activation_is_available_on_next_sdk_turn_and_is_request_local(self):
        reader = Mock(return_value="deployment evidence")
        bound = bind_tools(
            [tool("repository_search"), tool("harness_get", reader)], scope="core"
        )
        model = ActivationModel()
        agent = Agent(name="core", model=model, tools=bound)
        result = Runner.run_sync(
            agent,
            "a question without any provider keywords",
            context=self.context,
            run_config=RunConfig(tracing_disabled=True),
        )
        self.assertEqual(result.final_output, "Found deployment evidence")
        self.assertNotIn("harness_get", model.inventories[0])
        self.assertIn("discover_tools", model.inventories[0])
        self.assertIn("harness_get", model.inventories[1])
        reader.assert_called_once()
        self.assertEqual(
            [call["tool"] for call in successful_calls(self.context.tool_calls_log)],
            ["harness_get"],
        )
        fresh = RunContextWrapper(AgentRunContext())
        harness = next(value for value in bound if value.name == "harness_get")
        self.assertFalse(harness.is_enabled(fresh, agent))

    def test_agents_discover_shared_reads_and_prefer_role_matches_on_a_tie(self):
        auth_read = tool("auth_inventory")
        auth_read.agent_roles = ["auth_services"]
        deploy_read = tool("deploy_inventory")
        deploy_read.agent_roles = ["deployment"]
        restricted = tool("private_operation")
        restricted.agent_roles = ["deployment"]
        with (
            patch(
                "src.agents.agent_team.load_api_tools",
                return_value=[auth_read, deploy_read],
            ),
            patch("src.agents.agent_team.create_native_sql_tools", return_value=[]),
        ):
            for role in AGENT_ROLES:
                tools = AgentTeam._build_direct_tools(
                    role, None, None, None, None, [restricted]
                )
                self.assertTrue(
                    {"auth_inventory", "deploy_inventory"} <= {t.name for t in tools}
                )
                if role == "deployment":
                    catalog = create_tool_catalog(tools, role)
                    bound = {t.name: t for t in bind_tools(tools, scope=role)}
                    ctx = RunContextWrapper(self.context)
                    self.assertFalse(bound["auth_inventory"].is_enabled(ctx, None))
                    self.assertTrue(bound["deploy_inventory"].is_enabled(ctx, None))
                    matches = json.loads(catalog.invoke({"search": "inventory"}))[
                        "tools"
                    ]
                    self.assertEqual(matches[0]["name"], "deploy_inventory")
                    self.assertTrue(bound["auth_inventory"].is_enabled(ctx, None))
                    self.assertEqual(
                        asyncio.run(bound["auth_inventory"].on_invoke_tool(ctx, "{}")),
                        "evidence",
                    )
                if role not in {"core", "deployment"}:
                    self.assertNotIn("private_operation", {t.name for t in tools})

    def test_all_provider_tools_are_discoverable_with_pagination(self):
        names = [f"github_read_{index}" for index in range(65)] + [
            "harness_get",
            "eks_inspect_workload",
            "rovo_read",
        ]
        catalog = create_tool_catalog([tool(name) for name in names], "auth_services")
        found, offset = [], 0
        while True:
            page = json.loads(catalog.invoke({"offset": offset}))
            found.extend(value["name"] for value in page["tools"])
            if page["next_offset"] is None:
                break
            offset = page["next_offset"]
        self.assertEqual(set(found), set(names))
        page = json.loads(
            catalog.invoke({"search": "harness", "activate": ["harness_get"]})
        )
        self.assertEqual(page["activated"], ["harness_get"])
        self.assertIn(
            "harness_get",
            self.context.request_state["_mcp_tool_selection"]["auth_services"],
        )

    def test_activation_cannot_bypass_source_restrictions_or_unavailable_providers(
        self,
    ):
        catalog = create_tool_catalog(
            [tool("rovo_read"), tool("harness_get"), tool("github_read")], "core"
        )
        self.context.request_state.update(
            {
                "_external_documentation_allowed": False,
                "_mcp_blocked_providers": {"harness"},
                "_mcp_blocked_tools": {"github_read"},
            }
        )
        self.assertEqual(json.loads(catalog.invoke({}))["tools"], [])
        for name in ("rovo_read", "harness_get", "github_read", "invented_tool"):
            self.assertIn("Error", catalog.invoke({"activate": [name]}))
        self.assertEqual(
            self.context.request_state["_mcp_tool_selection"]["core"], set()
        )

    def test_tool_catalogue_output_cannot_be_learned_as_source_evidence(self):
        quote = "Activated tool schemas are available on the next turn."
        self.context.tool_calls_log.append(
            {"tool": "discover_tools", "output": quote, "internal": True}
        )
        with self.assertRaisesRegex(ValueError, "No successful investigation result"):
            grounded_facts(
                [
                    {
                        "statement": "A reusable statement requiring independent evidence.",
                        "evidence": [{"tool": "discover_tools", "quote": quote}],
                    }
                ]
            )

    def test_activation_is_shared_with_other_agent_scopes(self):
        tools = [tool("github_read")]
        create_tool_catalog(tools, "core").invoke({"activate": ["github_read"]})
        other = bind_tools(tools, scope="auth_services")[0]
        self.assertTrue(other.is_enabled(RunContextWrapper(self.context), None))

    def test_initial_selection_is_visible_to_verification(self):
        self.context.request_state["_mcp_tool_selection"] = {
            "auth_services": {"slack_read_file"},
            "verification": set(),
        }
        verifier_tool = bind_tools([tool("slack_read_file")], scope="verification")[0]
        self.assertTrue(verifier_tool.is_enabled(RunContextWrapper(self.context), None))


class GateRemovalTests(unittest.TestCase):
    def test_task_description_is_optional_and_has_no_fixed_categories(self):
        check = {"id": "one", "question": "What does the code do?", "status": "open"}
        self.assertEqual(InvestigationInput(checks=[check]).question_type, "")
        self.assertEqual(
            InvestigationInput(
                question_type="architecture and config", checks=[check]
            ).question_type,
            "architecture and config",
        )

    def test_optional_call_limits_are_loaded_from_yaml_and_disabled_by_default(self):
        with settings_env({}, clear=True):
            config = Config.load()
        self.assertEqual(_quotas_for(config), {})
        self.assertEqual(config.rovo_max_calls, 0)
        with settings_env(
            {"SQL_MAX_CALLS": "7", "URL_FETCH_MAX_CALLS": "2", "ROVO_MAX_CALLS": "3"},
            clear=True,
        ):
            config = Config.load()
        self.assertEqual(_quotas_for(config)["run_native_sql"][0], 7)
        self.assertEqual(_quotas_for(config)["fetch_urls"][0], 2)
        self.assertEqual(config.rovo_max_calls, 3)
        self.assertEqual(
            _quotas_for(config, ["rovo_jira_get_jira_issue"])[
                "rovo_jira_get_jira_issue"
            ][0],
            3,
        )

    def test_configured_rovo_cap_is_shared_between_different_tool_names(self):
        with settings_env({"ROVO_MAX_CALLS": "1"}, clear=True):
            config = Config.load()
        quotas = _quotas_for(config, ["search_jira", "rovo_confluence_get_page"])
        state = {}
        self.assertIsNone(_consume_quota("search_jira", quotas, state))
        self.assertIn(
            "maximum Rovo MCP calls",
            _consume_quota("rovo_confluence_get_page", quotas, state),
        )

    def test_verifier_sees_deferred_tools_but_not_unavailable_providers(self):
        verifier = VerificationAgent.__new__(VerificationAgent)
        verifier._tool_catalog = {
            "core": [
                tool(name).to_info() for name in ("harness_get", "eks_inspect_workload")
            ]
        }
        self.assertIn("harness_get", verifier._format_tool_catalog("core"))
        self.assertNotIn(
            "harness_get",
            verifier._format_tool_catalog("core", blocked_providers={"harness"}),
        )
        self.assertIn(
            "eks_inspect_workload",
            verifier._format_tool_catalog("core", blocked_providers={"harness"}),
        )

    def test_approved_learnings_from_all_categories_are_searchable(self):
        memory = Mock()
        entries = [
            {
                "memory_id": category,
                "category": category,
                "title": category,
                "content": f"Verified {category} fact",
                "similarity": 0.9,
            }
            for category in ("debugging", "architecture", "deployment", "knowledge")
        ]
        memory.search_knowledge.return_value = entries
        memory.list_learnings.return_value = (entries, len(entries))
        vector = search_vector(memory, ["question"], 5, None)
        agentic = search_agentic(
            memory, None, ["question"], 5, None, picker_model_id="unused"
        )
        for entry in entries:
            self.assertIn(entry["content"], vector)
            self.assertIn(entry["content"], agentic)
        memory.search_knowledge.assert_any_call("question", db_key=None, limit=50)
