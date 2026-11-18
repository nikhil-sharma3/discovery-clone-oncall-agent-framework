from __future__ import annotations

import logging
from typing import Any

from agents import Agent
from src.agents.tools.tool_def import ToolDef
from src.config import Config
from src.llm.agents_provider import build_agent
from src.llm.tool_to_function import QuotaMap, bind_tools

logger = logging.getLogger(__name__)


def build_tool_agent(
    *,
    name: str,
    instructions: str,
    config: Config,
    model_id: str,
    tools: list[ToolDef],
    quotas: QuotaMap | None = None,
    reasoning_effort: str | None = None,
    tool_selection_scope: str | None = None,
    output_type: Any = str,
) -> Agent:
    function_tools = bind_tools(tools, quotas=quotas, scope=tool_selection_scope)
    agent = build_agent(
        name=name,
        instructions=instructions,
        model=model_id,
        tools=function_tools,
        output_type=output_type,
        reasoning_effort=(
            reasoning_effort
            if reasoning_effort is not None
            else config.llm.reasoning_effort
        ),
    )
    logger.debug(
        "Built agent name=%s model=%s tool_count=%d",
        name,
        model_id,
        len(tools),
    )
    return agent
