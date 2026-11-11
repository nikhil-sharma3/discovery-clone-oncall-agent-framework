from __future__ import annotations

import logging

from agents import Agent
from src.agents.tools.tool_def import ToolDef
from src.config import Config
from src.llm.agents_provider import build_agent
from src.llm.tool_to_function import QuotaMap, to_function_tool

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
) -> Agent:
    function_tools = [
        to_function_tool(
            tool,
            quotas=quotas,
            tool_selection_scope=tool_selection_scope,
        )
        for tool in tools
    ]
    agent = build_agent(
        name=name,
        instructions=instructions,
        model=model_id,
        tools=function_tools,
        output_type=str,
        reasoning_effort=(
            reasoning_effort
            if reasoning_effort is not None
            else config.llm.reasoning_effort
        ),
    )
    logger.info(
        "Built agent name=%s model=%s tools=%s",
        name,
        model_id,
        [t.name for t in tools],
    )
    return agent
