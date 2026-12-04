import json
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from src.agents.learning_refinement import _parse_revision, refine_learning
from src.agents.tools.knowledge_tools import create_knowledge_tools
from src.llm.run_context import AgentRunContext, current_request_context


@pytest.mark.parametrize("omitted_block", [False, True])
def test_refinement_repairs_user_attribution_using_selected_draft(omitted_block):
    quote = "The default cell receives general traffic."
    fact = {
        "kind": "inference",
        "statement": "User-reported: " + quote,
        "evidence": [{"tool": "user_query", "location": "user_query", "quote": quote}],
    }
    draft = {"title": "Selected revision", "metadata": {"facts": [fact]}}
    source_quote = "general traffic uses the default cell"
    source_fact = {
        "kind": "observation",
        "statement": "The deployment guide says general traffic uses the default cell.",
        "evidence": [{"tool": "repository_read_files", "quote": source_quote}],
    }
    candidate = {
        "title": "Cell exposure",
        "category": "deployment",
        "facts": [fact, source_fact],
    }
    core = Mock()

    def research(ctx, plan):
        ctx.tool_calls_log.append(
            {
                "tool": "repository_read_files",
                "input": {"path": "rollout.md"},
                "output": source_quote,
            }
        )
        return "Deployment checked the rollout guide."

    core.execute_plan.side_effect = research
    team = Mock()
    team._direct_tool_defs = {
        "core": [
            SimpleNamespace(name=name)
            for name in (
                "read_investigation_evidence",
                "repository_search",
                "save_learning",
            )
        ]
    }
    config = SimpleNamespace(
        llm=SimpleNamespace(model_id="test"),
        agent_max_turns=24,
        investigation_max_input_tokens=2000000,
    )
    invalid = {**candidate, "facts": [{**fact, "kind": "observation"}]}
    responses = [
        f"Reviewed. <learning_revision>{json.dumps(value)}</learning_revision>"
        for value in (invalid, candidate)
    ]
    if omitted_block:
        responses[0] = "I reviewed the learning."
    with (
        patch("src.agents.learning_refinement.run_agent", side_effect=responses) as run,
        patch("src.agents.learning_refinement.build_tool_agent") as build,
        patch("src.agents.learning_refinement.configured_quotas"),
    ):
        result = refine_learning(
            config=config,
            team=team,
            core=core,
            learning={"refinement": {"draft": draft}},
            messages=[],
            reviewer_message="Clarify the wording.",
        )
    ctx = core.plan.call_args.kwargs["ctx"]
    core.execute_plan.assert_called_once_with(ctx, core.plan.return_value)
    assert "Selected revision" in ctx.query
    assert ctx.tool_calls_log is run.call_args.kwargs["tool_calls_log"]
    evidence = run.call_args.args[1][2]["content"]
    assert (
        "Deployment checked the rollout guide" in evidence and source_quote in evidence
    )
    assert (
        result["proposal"]["metadata"]["facts"][1]["evidence"][0]["source"]["path"]
        == "rollout.md"
    )
    assert run.call_count == 2
    assert run.call_args.kwargs["max_turns"] == 24
    assert "Selected revision" in run.call_args.args[1][0]["content"]
    assert [t.name for t in build.call_args.kwargs["tools"]] == [
        "read_investigation_evidence",
        "repository_search",
    ]
    assert result["proposal"]["metadata"]["facts"][0]["evidence"][0]["quote"] == quote


def test_refinement_research_cannot_save_a_learning():
    memory = Mock()
    tools = create_knowledge_tools(memory, picker_model_id="test")
    save = next(tool for tool in tools if tool.name == "save_learning")
    context = AgentRunContext(
        request_state={"_refining_learning": True}, active_agents=("knowledge",)
    )
    token = current_request_context.set(context)
    try:
        assert "read-only" in save.func("Pending research", [])
    finally:
        current_request_context.reset(token)
    assert not memory.mock_calls


def test_refinement_can_explain_why_no_revision_is_possible():
    reason = "Which team's handover convention does this refer to?"
    assert _parse_revision(reason + "\n<no_revision/>") == (reason, None)
