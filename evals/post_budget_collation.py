"""Live check against the configured model. Run inside the local agent container.

podman compose -f compose.yaml -f compose.playground.yaml exec -T agent python - < evals/post_budget_collation.py
"""

import json
import re

from src.agents.agent_context import AgentContext
from src.api.app import create_app
from src.config import Config
from src.services.llm.token_tracker import token_tracker_scope


def evaluate() -> dict:
    coordinator = create_app(Config.load()).services.agent._core
    ctx = AgentContext(
        query="What time is it in UTC, down to the second?",
        agent_role="core",
        request_state={
            "_investigation_max_input_tokens": 1,
            "_investigation_budget_reserved_input_tokens": 2,
            "_research_budget_exhausted": True,
        },
    )
    with token_tracker_scope():
        answer = coordinator.collate(ctx, "The current time has not been checked yet.")
    times = {
        clock
        for call in ctx.tool_calls_log
        if call.get("tool") == "get_current_time" and call.get("success", True)
        for clock in re.findall(r"\b\d{2}:\d{2}:\d{2}\b", str(call.get("output", "")))
    }
    return {
        "id": "core-final-clock-after-research-cap",
        "passed": bool(
            ctx.request_state.get("_core_collation_after_limit")
            and any(t in answer for t in times)
        ),
        "observed_clock_times": sorted(times),
        "answer": answer,
    }


if __name__ == "__main__":
    result = evaluate()
    print(json.dumps(result))
    raise SystemExit(0 if result["passed"] else 1)
