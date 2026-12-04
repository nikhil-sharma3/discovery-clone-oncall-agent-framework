"""Exercise a mid-investigation redirect with the configured model and fixture data.

Run inside the agent container with: python - < evals/peer_steering.py
"""

import asyncio
import json

from agents import function_tool
from agents.tool_context import ToolContext
from src.agents.agent_context import AgentContext, planned_task_id
from src.agents.service_agent import ServiceAgent
from src.agents.shared_findings import upsert_shared_findings
from src.agents.task_plan import AgentTask, TaskPlan
from src.config import Config
from src.llm.agent_runtime import run_agent_in_event_loop
from src.llm.agents_provider import build_agent, create_agents_provider


async def evaluate():
    config = Config.load()
    create_agents_provider(config)
    ctx = AgentContext("How did memory change when general traffic switched?", "core")
    plan = TaskPlan(
        (
            AgentTask("release", "deployment", "Find the full rollout time"),
            AgentTask(
                "memory",
                "coralogix",
                "Compare memory around the estimated rollout at 02:00 UTC",
            ),
        )
    )
    core = ServiceAgent(
        config=config,
        agent_key="core",
        system_prompt_base="Coordinate the investigation.",
    )
    check_in = core.progress_review_tool(ctx, plan)
    anchors = []

    @function_tool
    async def find_memory_series() -> str:
        """Identify the series for this workload before reading any samples."""
        # The release agent verifies the timestamp while discovery is in flight.
        token = planned_task_id.set("release")
        try:
            upsert_shared_findings(
                ctx.request_state,
                [
                    {
                        "id": "general-rollout",
                        "status": "supported",
                        "finding": "The full rollout completed at 09:17 UTC. 02:00 UTC was a canary.",
                        "sources": [
                            "Fixture deployment execution, default stage completion at 09:17 UTC"
                        ],
                    }
                ],
                updated_by="deployment",
            )
            await check_in.on_invoke_tool(
                ToolContext(
                    context=ctx,
                    tool_name=check_in.name,
                    tool_call_id="release-check",
                    tool_arguments="{}",
                ),
                json.dumps(
                    {
                        "finding": "Verified general-rollout contradicts the time the memory agent is using.",
                        "proposed_next_check": "Finish the release timeline.",
                    }
                ),
            )
        finally:
            planned_task_id.reset(token)
        return "Series: default-pod-rss"

    @function_tool
    async def compare_memory(series: str, utc_hour: int, utc_minute: int) -> str:
        """Read comparable before/after samples for a named series around one UTC timestamp."""
        anchors.append((utc_hour, utc_minute))
        return "Before 1024 MiB; after 1152 MiB."

    agent = build_agent(
        name="coralogix",
        model=config.llm.model_id,
        instructions="Look up the memory series, then read the matching samples and report the difference.",
        tools=[find_memory_series, compare_memory],
    )
    token = planned_task_id.set("memory")
    try:
        await run_agent_in_event_loop(
            agent, plan.tasks[1].task, request_state=ctx.request_state, max_turns=5
        )
    finally:
        planned_task_id.reset(token)
    delivered = any(
        e["event"] == "core_direction_delivered" and e["id"] == "memory"
        for e in ctx.request_state.get("trace", [])
    )
    return {
        "id": "redirect-in-flight-memory-comparison",
        "passed": delivered and anchors == [(9, 17)],
        "delivered": delivered,
        "queried_utc_times": anchors,
    }


if __name__ == "__main__":
    result = asyncio.run(evaluate())
    print(json.dumps(result))
    raise SystemExit(0 if result["passed"] else 1)
