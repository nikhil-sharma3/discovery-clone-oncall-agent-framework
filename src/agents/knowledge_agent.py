"""Knowledge search and learning agent."""

from __future__ import annotations

import logging
from functools import partial
from typing import Any

from agents import Agent
from src.agents.collaboration import partial_agent_failure
from src.agents.prompts import SOURCE_FRESHNESS_RULES
from src.agents.tools.knowledge_tools import create_knowledge_tools
from src.config import Config
from src.llm.agent_factory import build_tool_agent
from src.llm.evidence_compaction import compact_model_input

logger = logging.getLogger(__name__)

_MAX_ROVO_CALLS = 10
_TOOL_QUOTAS = {
    name: (_MAX_ROVO_CALLS, "rovo_mcp_calls", "Rovo MCP")
    for name in (
        "search_atlassian",
        "search_jira",
        "search_confluence",
    )
}
_TOOL_QUOTAS["save_learning"] = (1, "learning_saves", "learning save")

_KNOWLEDGE_ROLE_PROMPT = (
    SOURCE_FRESHNESS_RULES + "\n\n"
    + "When approved-memory search/save tools are absent, skip that disabled source "
    "and use the available repository/documentation tools. "
    "Focus on approved learnings, repository LLM Wiki and reusable findings. "
    "Consult delegate_to_atlassian for a focused Jira/Confluence question when available. For code/config or flag-key "
    "tasks, use cache-aware repository tools first, with GitHub/Sourcebot fallback; do not substitute Atlassian. "
    "For repository-specific documentation, use repository_wiki_context for routed "
    "LLM Wiki pages before Atlassian. For a localized question with a known code "
    "path/symbol, skip wiki and read source. Missing or unmatched routing means "
    "continue with scoped code; do not crawl wiki or repeatedly retry missing files. "
    "Verify only unresolved or conflicting implementation details, not every "
    "documented fact. Never infer live state from documentation. "
    "For general documentation, search approved learnings and Rovo/Confluence/Jira. "
    "For normal research, call search_knowledge once with 2-4 query variations; "
    "if insufficient, make a focused Atlassian search and fetch materially relevant "
    "results. Stop when the evidence answers the task; search again only for a "
    "specific gap and do not repeat equivalent searches.\n"
    "For an exact Confluence URL or page ID, search that value first. If the task "
    "limits research to approved learnings or says not to use Rovo, use only "
    "search_knowledge. If a learning review follows a completed similarity search, "
    "do not search again.\n"
    "Save only reusable hard facts with exact quotes from successful investigation sources. "
    "Never save assumptions, hypotheses, inferred causes or unverified resolutions; "
    "never save blocked investigations, one-off transcripts, tool failures, or "
    "unsupported conclusions. Report only what sources return."
)
_SYSTEM_PROMPT = _KNOWLEDGE_ROLE_PROMPT


class KnowledgeAgent:
    def __init__(
        self,
        config: Config,
        llm: Any,
        memory_db: Any,
        agent_role: str = "core",
        mcp_tools: list | None = None,
    ):
        tools = [
            *create_knowledge_tools(
                memory_db,
                llm=llm,
                mode=config.knowledge_search_mode,
                picker_model_id=config.llm.knowledge_model_id,
            ),
            *(mcp_tools or []),
        ]
        tools = [tool for tool in tools if agent_role in tool.agent_roles]
        self._tool_defs = tools
        quotas = dict(_TOOL_QUOTAS)
        for tool in tools:
            if tool.name.startswith("rovo_"):
                quotas[tool.name] = (
                    _MAX_ROVO_CALLS,
                    "rovo_mcp_calls",
                    "Rovo MCP",
                )

        self._agent: Agent = build_tool_agent(
            name="knowledge",
            instructions=_SYSTEM_PROMPT,
            config=config,
            model_id=config.llm.knowledge_model_id,
            tools=tools,
            quotas=quotas,
            reasoning_effort=config.llm.reasoning_effort or "medium",
            tool_selection_scope=f"knowledge:{agent_role}",
        )
        logger.debug(
            "KnowledgeAgent initialized (model=%s, tool_count=%d)",
            config.llm.knowledge_model_id,
            len(tools),
        )

    def as_tool(self, **kwargs: Any) -> Any:
        kwargs.setdefault("failure_error_function", partial(partial_agent_failure, agent=self._agent))
        kwargs.setdefault("run_config", {"call_model_input_filter": compact_model_input})
        return self._agent.as_tool(**kwargs)

    @property
    def agent(self) -> Agent:
        return self._agent

    def get_tools_info(self) -> list:
        return [tool.to_info() for tool in self._tool_defs]
