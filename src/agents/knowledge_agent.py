"""Knowledge search and learning agent."""

from __future__ import annotations

import logging
from functools import partial
from typing import Any

from agents import Agent
from src.agents.agent_routing_config import LOCAL_SECRET_REFERENCE_RULES
from src.agents.collaboration import partial_agent_failure
from src.agents.prompts import SOURCE_FRESHNESS_RULES
from src.agents.tools.knowledge_tools import create_knowledge_tools
from src.config import Config
from src.llm.agent_factory import build_tool_agent
from src.llm.evidence_compaction import compact_model_input
from src.llm.tool_quotas import configured_quotas

logger = logging.getLogger(__name__)

_KNOWLEDGE_ROLE_PROMPT = (
    SOURCE_FRESHNESS_RULES
    + "\n\n"
    + LOCAL_SECRET_REFERENCE_RULES
    + "\n"
    + "When approved-memory search/save tools are absent, skip that disabled source "
    "and use the available repository/documentation tools. "
    "Approved knowledge search may include one-hop graph neighbors connected by named services, symbols, flags, "
    "resources, or query patterns. Treat this graph as a compact navigation aid: its linked facts retain their "
    "own evidence and source revision. For commit-sensitive code claims, read the source at the investigation's "
    "resolved target commit before reporting current behavior; a graph link alone does not establish that code "
    "is unchanged. "
    "Focus on approved domain learnings, repository LLM Wiki and reusable findings. "
    "Consult delegate_to_atlassian for a focused Jira/Confluence question when available. For code/config or flag-key "
    "tasks, use cache-aware repository tools first, with GitHub/Sourcebot fallback; do not substitute Atlassian. "
    "For repository-specific documentation, use repository_wiki_context for routed "
    "LLM Wiki pages before Atlassian. For a localized question with a known code "
    "path/symbol, skip wiki and read source. Missing or unmatched routing means "
    "continue with scoped code; do not crawl wiki or repeatedly retry missing files. "
    "Verify only unresolved or conflicting implementation details, not every "
    "documented fact. Never infer live state from documentation. "
    "For general documentation, search approved learnings and Rovo/Confluence/Jira. "
    "For normal domain/architecture research, call search_knowledge once with 2-4 query variations. "
    "if insufficient, make a focused Atlassian search and fetch materially relevant "
    "results. Stop when the evidence answers the task; search again only for a "
    "specific gap and do not repeat equivalent searches.\n"
    "For an exact Confluence URL or page ID, search that value first. If the task "
    "limits research to approved learnings or says not to use Rovo, use only "
    "search_knowledge.\n"
    "When reviewing a response, extract durable investigation clues from any "
    "query type, not only incidents or debugging. Prioritize service/deployment/ "
    "pipeline/resource names and mappings, successful Coralogix/EKS query patterns, "
    "filters, labels and resource ownership clues, configuration flag names and what "
    "they control (not current values alone), code-based architecture/dependency facts, "
    "and useful authoritative documents. "
    "Do not save volatile results such as current deployment status, metric values, "
    "flag variations, or one-time incident outcomes; save a reusable identifier, "
    "query method, code path, or document reference those results revealed. A "
    "blocked or incomplete investigation may still establish an individual durable "
    "fact, but never learn its unresolved conclusion. Require exact quotes from "
    "source evidence. Never retain credentials or signed URLs. Keep plausible but "
    "unverified user hypotheses as pending learnings instead of discarding them. "
    "Do not present them as verified facts. During investigation review, compare a "
    "genuinely conflicting finding with approved knowledge and correct a stale or wrong "
    "entry in place when current source evidence reasonably supports the correction. "
    "Existing learnings are hints, not evidence. Do not save transcripts or unsupported "
    "conclusions as verified facts. "
    "Report only what sources return."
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
        tools = [tool for tool in tools if tool.available_to(agent_role)]
        self._tool_defs = tools
        quotas = configured_quotas(config, [tool.name for tool in tools])
        quotas["save_learning"] = (3, "learning_saves", "learning saves")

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
        kwargs.setdefault(
            "failure_error_function", partial(partial_agent_failure, agent=self._agent)
        )
        kwargs.setdefault(
            "run_config", {"call_model_input_filter": compact_model_input}
        )
        return self._agent.as_tool(**kwargs)

    @property
    def agent(self) -> Agent:
        return self._agent

    def get_tools_info(self) -> list:
        return [tool.to_info() for tool in self._tool_defs]
