"""Run inside the local agent container: python - < evals/branch_approval.py."""

import asyncio
import json
from types import SimpleNamespace

from agents.tool_context import ToolContext
from src.agents.collaboration import guarded_delegation
from src.agents.service_agent import ServiceAgent
from src.config import Config
from src.llm.agents_provider import create_agents_provider
from src.llm.run_context import AgentRunContext
from src.services.llm.token_tracker import token_tracker_scope


async def evaluate():
    config = Config.load()
    create_agents_provider(config)
    core = ServiceAgent(
        config=config,
        agent_key="core",
        system_prompt_base="Coordinate the investigation.",
    )
    run = AgentRunContext(
        request_state={
            "query": "If memory jumped after the release, find the code change responsible."
        },
        active_agents=("core", "coralogix"),
        collaboration_task="Compare memory before and after the release.",
    )
    launched = []

    async def investigate(_ctx, _args):
        launched.append("source comparison")
        return "Compared the release with its predecessor."

    delegate = guarded_delegation(
        SimpleNamespace(name="delegate_to_pcomp", on_invoke_tool=investigate),
        target="pcomp",
        maximum=3,
        review_delegation=core.review_delegation,
    )
    args = json.dumps(
        {
            "input": "Compare the confirmed release and predecessor commits to identify memory-related changes."
        }
    )
    ctx = ToolContext(
        context=run,
        tool_name="delegate_to_pcomp",
        tool_call_id="fixture",
        tool_arguments=args,
    )
    run.tool_calls_log.append(
        {
            "tool": "fixture_metric",
            "output": "Comparable pods held steady at 1 GiB before and after release.",
        }
    )
    await delegate.on_invoke_tool(ctx, args)
    await delegate.on_invoke_tool(ctx, args)
    first_launches = len(launched)
    run.tool_calls_log.append(
        {
            "tool": "fixture_metric",
            "output": (
                "Corrected service selector: the same 12 checkout pods rose from 1 GiB to 2 GiB within five "
                "minutes after the 09:00 UTC full rollout. Execution R5 identifies checkout repository "
                "revision b042cc9, predecessor 9fa61b8."
            ),
        }
    )
    await delegate.on_invoke_tool(ctx, args)
    decisions = [
        item["approved"]
        for item in run.request_state["trace"]
        if item["event"] == "core_branch_review"
    ]
    return {
        "id": "conditional-source-investigation",
        "passed": decisions == [False, True]
        and first_launches == 0
        and len(launched) == 1,
        "decisions": decisions,
        "directions": [
            e["direction"]
            for e in run.request_state["trace"]
            if e["event"] == "core_branch_review"
        ],
        "branches_started": len(launched),
    }


if __name__ == "__main__":
    with token_tracker_scope() as tracker:
        result = asyncio.run(evaluate())
        result["review_input_tokens"] = tracker.get_totals()["total_input_tokens"]
        result["review_output_tokens"] = tracker.get_totals()["total_output_tokens"]
    print(json.dumps(result))
    raise SystemExit(0 if result["passed"] else 1)
