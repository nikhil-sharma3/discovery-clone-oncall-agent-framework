from __future__ import annotations

import atexit
import logging
import re
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from dataclasses import replace
from typing import Any

from src.agents.agent_context import AgentRole
from src.agents.agent_routing_config import ALLOWED_KEYS
from src.agents.collaboration import guarded_delegation
from src.agents.db_registry import DBRegistry
from src.agents.investigation import create_investigation_tools
from src.agents.knowledge_agent import KnowledgeAgent
from src.agents.learning_workflow import (
    review_historical_investigation,
    schedule_learning_review as schedule_background_learning_review,
)
from src.agents.research_policy import documentation_enabled
from src.agents.response_formatter import ResponseFormatter
from src.agents.runtime_scope import create_runtime_scope_tools
from src.agents.tool_selection import (
    is_discovered_mcp_tool,
    select_mcp_tool_names,
)
from src.agents.tool_recommender import OnlineToolRecommender
from src.agents.tool_guidance import OnlineToolGuidance
from src.agents.tools.api_tool_loader import load_api_tools
from src.agents.tools.auth_context import create_auth_context_tools
from src.agents.tools.code_index_tools import (
    create_code_index_tools,
    set_default_code_index_repo,
)
from src.agents.tools.coralogix_context import create_coralogix_context_tools
from src.agents.tools.coralogix_tools import create_coralogix_tools
from src.agents.tools.github_actions_tools import create_github_actions_tools
from src.agents.tools.harness_api_tools import create_harness_api_tools
from src.agents.tools.github_read_tools import (
    create_github_read_tools,
    pat_first_github_tools,
)
from src.agents.tools.gql_context import create_gql_context_tools
from src.agents.tools.hive_schema import create_hive_schema_tools
from src.agents.tools.har_analysis import create_har_analysis_tools
from src.agents.tools.launchdarkly_tools import create_launchdarkly_tools
from src.agents.tools.layout_context import create_layout_context_tools
from src.agents.tools.knowledge_search import search_agentic, search_vector
from src.agents.tools.native_sql_tools import create_native_sql_tools
from src.agents.tools.python_execution import create_python_execution_tools
from src.agents.tools.discovery_binder_context import create_discovery_binder_context_tools
from src.agents.tools.pcomp_context import create_pcomp_context_tools
from src.agents.tools.playground_attachments import create_playground_attachment_tools
from src.agents.tools.remote_mcp_tools import create_remote_mcp_tools
from src.agents.tools.repository_tools import create_repository_tools
from src.agents.tools.search_tools import create_search_tools
from src.agents.tools.time_tools import create_time_tools
from src.agents.tools.tool_def import ToolDef
from src.agents.tools.url_tools import create_url_tools
from src.config import Config
from src.integrations.coralogix_mcp_client import CoralogixMcpClient
from src.integrations.github_actions_read_client import GitHubActionsReadClient
from src.integrations.github_read_client import GitHubReadClient
from src.integrations.harness_api_read_client import ReadOnlyHarnessApiClient
from src.integrations.hive_schema_client import HiveSchemaClient
from src.integrations.launchdarkly_read_client import ReadOnlyLaunchDarklyClient
from src.integrations.read_only_mcp_client import ReadOnlyMcpClient
from src.integrations.repository_cache import RepositoryCache
from src.integrations.repository_sessions import RepositorySessions
from src.integrations.rovo_mcp_client import RovoMcpClient
from src.llm.agent_audit_hooks import LLMUsageAuditHooks
from src.llm.tool_quotas import configured_quotas as _quotas_for
from src.llm.tool_to_function import bind_tools
from src.services.code_index.repository import (
    BackgroundCodeIndexer,
    CodeIndexRepository,
)
from src.services.online_learning_control import OnlineLearningControlService

logger = logging.getLogger(__name__)

AGENT_ROLES: tuple[AgentRole, ...] = ALLOWED_KEYS
_NON_EVIDENCE_TOOLS = {
    "get_current_time",
    "epoch_to_time",
    "time_to_epoch",
    "update_investigation",
    "read_investigation_evidence",
    "process_investigation_evidence",
    "read_shared_findings",
    "update_shared_findings",
    "resolve_runtime_scope",
}


_SYNTHETIC_WRAPPER_RES = (
    re.compile(
        r"^\s*Write a clear Slack reply in plain, direct language\..*?Use Slack mrkdwn, not tables\.\s*",
        re.DOTALL,
    ),
    re.compile(
        r"^\s*Current time:\s*\S+\.\s*Use this as the reference for relative time calculations.*?current evidence\.\s*",
        re.DOTALL,
    ),
    re.compile(
        r"^\s*You are continuing a (?:thread|Playground) conversation\..*?"
        r"(?:Recheck source references for missing details\.|instruction for this turn\.)\s*",
        re.DOTALL,
    ),
)


def _normalize_knowledge_queries(queries: list[str]) -> list[str]:
    normalized = []
    for query in queries:
        text = str(query or "")
        for pattern in _SYNTHETIC_WRAPPER_RES:
            text = pattern.sub("", text)
        # Drop internal serialized findings JSON dumps while preserving all human messages/chatter.
        text, _, _ = text.partition("[latest investigation findings")
        value = " ".join(text.split())[:4_000]
        if value and value not in normalized:
            normalized.append(value)
    return normalized


def _learning_ids_from_context(result: str) -> dict[str, str]:
    known: dict[str, str] = {}
    title = "(untitled learning)"
    for line in result.splitlines():
        if line.startswith("## "):
            title = line[3:].strip()
        elif line.startswith("learning_id: "):
            known[line.removeprefix("learning_id: ").strip()] = title
    return known


def _exclude_known_learnings(result: str, known_ids: set[str]) -> str:
    if not result or not known_ids:
        return result
    blocks = []
    for block in result.split("\n\n---\n\n"):
        learning_ids = _learning_ids_from_context(block)
        if not learning_ids or not set(learning_ids).issubset(known_ids):
            blocks.append(block)
    return "\n\n---\n\n".join(blocks)


def _limit_learning_context(result: str, limit: int) -> str:
    return "\n\n---\n\n".join(result.split("\n\n---\n\n")[:limit])


class AgentTeam:
    def __init__(
        self,
        *,
        config: Config,
        registry: DBRegistry,
        llm: Any,
        memory_db: Any,
    ):
        self._config = config
        self._memory_enabled = memory_db is not None
        self._memory_db = memory_db
        session_factory = getattr(memory_db, "session_factory", None)
        self._tool_evolution_control = (
            OnlineLearningControlService(session_factory)
            if session_factory is not None
            else None
        )
        self._tool_recommender = OnlineToolRecommender(
            session_factory,
            evolution_control=self._tool_evolution_control,
        )
        self._tool_guidance = OnlineToolGuidance(
            session_factory,
            evolution_control=self._tool_evolution_control,
        )
        self._llm = llm
        self._repository_cache = None
        self._repository_sync = None
        self._repository_sessions = None
        if config.repository_cache_enabled:
            self._repository_cache = RepositoryCache(
                config.repository_cache_dir,
                refresh_seconds=config.repository_cache_refresh_seconds,
                read_only=True,
            )
            if config.github_pat:
                self._repository_sync = RepositoryCache(
                    config.repository_cache_dir,
                    config.github_pat,
                    config.repository_cache_refresh_seconds,
                    read_only=False,
                )
                if config.repository_cache_warm_enabled:
                    self._repository_sessions = RepositorySessions(
                        self._repository_sync,
                        max_refs=config.repository_cache_warm_max_per_query,
                        max_bytes=config.repository_cache_warm_max_mib * 1024**2,
                    )
                self._repository_sync.start()
                atexit.register(self._repository_sync.close)
        self._code_index_repo: CodeIndexRepository | None = None
        self._code_index_indexer: BackgroundCodeIndexer | None = None
        if session_factory is not None:
            try:
                self._code_index_repo = CodeIndexRepository(session_factory)
                set_default_code_index_repo(self._code_index_repo)
                if self._repository_cache is not None:
                    self._code_index_indexer = BackgroundCodeIndexer(
                        self._repository_cache,
                        self._code_index_repo,
                    )
                    self._code_index_indexer.start()
                    atexit.register(self._code_index_indexer.close)
            except Exception as exc:
                logger.warning("[code_index] background AST indexer disabled: %s", exc)
        self._hive_tools = create_hive_schema_tools(
            HiveSchemaClient(config.hive_cdn, ca_bundle=config.hive_cdn_ca_bundle)
        )
        self._ld_tools = create_launchdarkly_tools(
            ReadOnlyLaunchDarklyClient(config.launchdarkly_service_token)
        )
        self._harness_api_tools = create_harness_api_tools(
            ReadOnlyHarnessApiClient(
                config.harness_api_key,
                config.harness_base_url,
                config.harness_account_id,
            )
            if config.harness_api_key
            else None
        )
        nonprod_coralogix_config = config.coralogix_nonprod_mcp or config.coralogix_mcp
        client_factories: dict[str, Callable[[], Any]] = {}
        if config.rovo_mcp is not None:
            client_factories["rovo"] = partial(RovoMcpClient, config.rovo_mcp)
        if nonprod_coralogix_config is not None:
            client_factories["coralogix_nonprod"] = partial(
                CoralogixMcpClient, nonprod_coralogix_config
            )
        if config.coralogix_prod_mcp is not None:
            client_factories["coralogix_prod"] = partial(
                CoralogixMcpClient, config.coralogix_prod_mcp
            )
        remote_configs = {
            "github": config.github_mcp,
            "sourcebot": config.sourcebot_mcp,
            "harness": config.harness_mcp,
            "eks": config.eks_mcp,
            "slack": config.slack_mcp,
        }
        client_factories.update(
            {
                name: partial(ReadOnlyMcpClient, client_config)
                for name, client_config in remote_configs.items()
                if client_config is not None
            }
        )
        with ThreadPoolExecutor(max_workers=max(1, len(client_factories))) as executor:
            client_futures = {
                name: executor.submit(factory)
                for name, factory in client_factories.items()
            }
            clients = {name: future.result() for name, future in client_futures.items()}
        rovo_mcp = clients.get("rovo")
        coralogix_clients = {
            "nonprod": clients.get("coralogix_nonprod"),
            "prod": clients.get("coralogix_prod"),
        }
        remote_mcp_clients = {name: clients.get(name) for name in remote_configs}
        self._mcp_tool_defs = [
            *(
                tool
                for environment_client in coralogix_clients.values()
                for tool in create_coralogix_tools(environment_client)
            ),
            *(
                tool
                for client in remote_mcp_clients.values()
                for tool in create_remote_mcp_tools(client)
            ),
            *create_playground_attachment_tools(),
            *create_search_tools(rovo_mcp),
            *create_github_actions_tools(GitHubActionsReadClient(config.github_pat)),
        ]
        github_reader = GitHubReadClient(config.github_pat)
        self._github_reader = github_reader if config.github_pat else None
        repository_fallback_tools = list(self._mcp_tool_defs)
        if config.github_pat:
            self._mcp_tool_defs = pat_first_github_tools(
                self._mcp_tool_defs, github_reader
            )
        self._mcp_tool_defs.extend(
            create_github_read_tools(github_reader, repository_fallback_tools)
        )
        self._mcp_tool_defs.extend(
            create_repository_tools(
                repository_fallback_tools,
                self._repository_cache,
                github_reader=github_reader if config.github_pat else None,
                sessions=self._repository_sessions,
            )
        )
        if self._code_index_repo is not None:
            self._mcp_tool_defs.extend(
                create_code_index_tools(
                    self._code_index_repo,
                    self._repository_cache,
                )
            )
        self._mcp_tool_defs = [
            replace(tool, shared_read=True) for tool in self._mcp_tool_defs
        ]
        self._mcp_tool_defs.extend(create_python_execution_tools())
        self._mcp_tool_defs.extend(create_runtime_scope_tools())
        self._mcp_tool_defs.extend(create_investigation_tools())
        self._direct_tool_defs: dict[AgentRole, list[ToolDef]] = {
            agent_role: self._build_direct_tools(
                agent_role,
                config,
                registry,
                llm,
                memory_db,
                self._mcp_tool_defs,
                hive_tools=self._hive_tools,
                launchdarkly_tools=self._ld_tools,
                harness_api_tools=self._harness_api_tools,
            )
            for agent_role in AGENT_ROLES
        }
        mcp_names = {tool.name for tool in self._mcp_tool_defs}
        self._knowledge: dict[AgentRole, KnowledgeAgent] = {
            agent_role: self._create_knowledge_agent(agent_role, mcp_names)
            for agent_role in AGENT_ROLES
        }
        # Learnings are shared through the same backing store, but each team
        # needs its own Knowledge agents so peer delegation stays within that
        # team's service-agent set. Keep the existing CORE mapping intact.
        self._team_knowledge: dict[str, dict[AgentRole, KnowledgeAgent]] = {
            "core": self._knowledge
        }
        self._direct_tools: dict[AgentRole, list[Any]] = {}
        for agent_role, tool_defs in self._direct_tool_defs.items():
            quotas = _quotas_for(self._config, [tool.name for tool in tool_defs])
            self._direct_tools[agent_role] = bind_tools(
                tool_defs, quotas=quotas, scope=agent_role
            )
        self.formatting = ResponseFormatter()
        logger.info(
            "Agent team ready roles=%d shared_tools=%d repository_cache=%s",
            len(AGENT_ROLES),
            len(self._mcp_tool_defs),
            self._repository_cache is not None,
        )

    def _create_knowledge_agent(
        self, agent_role: AgentRole, mcp_names: set[str]
    ) -> KnowledgeAgent:
        return KnowledgeAgent(
            config=self._config,
            llm=self._llm,
            memory_db=self._memory_db,
            agent_role=agent_role,
            mcp_tools=[
                *self._mcp_tool_defs,
                *(
                    tool
                    for tool in self._direct_tool_defs[agent_role]
                    if tool.shared_read and tool.name not in mcp_names
                ),
            ],
        )

    def create_team_knowledge_agents(
        self, team_name: str
    ) -> dict[AgentRole, KnowledgeAgent]:
        """Create one Knowledge-agent set for a non-Core team's peer delegation."""
        normalized = str(team_name).strip().lower()
        known = getattr(self, "_team_knowledge", None)
        if known is None:
            # Supports lightweight test doubles constructed with ``__new__``.
            known = {"core": self._knowledge}
            self._team_knowledge = known
        if normalized in known:
            return known[normalized]
        mcp_names = {tool.name for tool in self._mcp_tool_defs}
        known[normalized] = {
            agent_role: self._create_knowledge_agent(agent_role, mcp_names)
            for agent_role in AGENT_ROLES
        }
        return known[normalized]

    def _knowledge_for_team(self, team_name: str) -> dict[AgentRole, KnowledgeAgent]:
        normalized = str(team_name).strip().lower()
        if normalized == "core":
            return self._knowledge
        try:
            return self._team_knowledge[normalized]
        except (AttributeError, KeyError) as error:
            raise ValueError(
                f"Knowledge agents have not been initialized for team: {normalized}"
            ) from error

    def search_approved_learnings(
        self,
        queries: list[str],
        *,
        exclude_ids: set[str] | None = None,
        vector_only: bool = False,
    ) -> tuple[str, dict[str, str]]:
        """Retrieve approved reusable knowledge for an investigation or agent task."""
        if not self._memory_enabled or not self._memory_db:
            return "", {}
        normalized = _normalize_knowledge_queries(queries)
        if not normalized:
            return "", {}
        try:
            result = self._search_approved_learnings(
                normalized,
                limit=10,
                vector_only=vector_only,
            )
        except Exception as exc:
            logger.warning(
                "[agent_team] automatic approved-knowledge search failed: %s", exc
            )
            return "", {}
        if not result or result.startswith(
            (
                "No approved knowledge",
                "No approved domain knowledge",
                "No relevant learnings",
            )
        ):
            return "", {}
        result = _exclude_known_learnings(result, exclude_ids or set())
        if exclude_ids is not None:
            result = _limit_learning_context(result, 10)
        if not result.strip():
            return "", {}
        return result, _learning_ids_from_context(result)

    def search_task_learnings(
        self, agent_role: str, question: str, request_state: dict[str, Any]
    ) -> str:
        """Find task-specific approved domain knowledge."""
        role_query = f"{agent_role.replace('_', ' ')}: {question}"
        cache_key = " ".join(role_query.casefold().split())
        cache = request_state.setdefault("_task_learning_search_cache", {})
        if cache_key in cache:
            return cache[cache_key]
        request_start_known = request_state.setdefault(
            "_request_start_known_learnings",
            dict(request_state.get("known_learnings", {})),
        )
        by_agent = request_state.setdefault("_agent_known_learnings", {})
        agent_known = by_agent.setdefault(agent_role, {})
        context, _ = self.search_approved_learnings(
            [role_query],
            exclude_ids=set(request_start_known) | set(agent_known),
            vector_only=True,
        )
        if context:
            agent_known.update(_learning_ids_from_context(context))
            logger.info(
                "[learning] task search role=%s new_results=%d",
                agent_role,
                len(_learning_ids_from_context(context)),
            )
        cache[cache_key] = context
        return context

    def _search_approved_learnings(
        self,
        queries: list[str],
        *,
        limit: int = 5,
        vector_only: bool = False,
    ) -> str:
        if not vector_only and self._config.knowledge_search_mode in {
            "agentic",
            "hybrid",
        }:
            return search_agentic(
                self._memory_db,
                self._llm,
                queries,
                limit,
                None,
                picker_model_id=self._config.llm.knowledge_model_id,
            )
        return search_vector(self._memory_db, queries, limit, None)

    def prepare_tool_selection(self, query: str) -> dict[str, set[str]]:
        """Initialize a small surface; discover_tools can activate any other permitted tool."""
        selection: dict[str, set[str]] = {}
        for role, tool_defs in self._direct_tool_defs.items():
            selection[role] = select_mcp_tool_names(
                query, [tool.name for tool in tool_defs]
            )
            knowledge_names = [
                tool.name
                for tool in (
                    *self._mcp_tool_defs,
                    *getattr(self, "_harness_api_tools", []),
                )
            ]
            selection[f"knowledge:{role}"] = select_mcp_tool_names(
                query, knowledge_names
            )
            logger.info(
                "[mcp_tool_filter] role=%s direct=%d/%d knowledge=%d/%d",
                role,
                len(selection[role]),
                sum(is_discovered_mcp_tool(tool.name) for tool in tool_defs),
                len(selection[f"knowledge:{role}"]),
                sum(is_discovered_mcp_tool(name) for name in knowledge_names),
            )
        return selection

    @staticmethod
    def _build_direct_tools(
        agent_role: AgentRole,
        config: Config,
        registry: DBRegistry,
        llm: Any,
        memory_db: Any,
        mcp_tool_defs: list[ToolDef],
        hive_tools: list[ToolDef] | None = None,
        launchdarkly_tools: list[ToolDef] | None = None,
        harness_api_tools: list[ToolDef] | None = None,
    ) -> list[ToolDef]:
        # CORE is the investigation owner and needs the complete registered
        # surface to reconcile cross-agent findings and close material gaps.
        # Database bindings and non-read capabilities keep their configured role scope.
        is_core = agent_role == "core"
        reads = [
            *load_api_tools(),
            *create_auth_context_tools(),
            *create_pcomp_context_tools(),
            *create_discovery_binder_context_tools(),
            *create_layout_context_tools(),
            *create_gql_context_tools(),
            *create_coralogix_context_tools(),
            *(hive_tools or []),
            *(launchdarkly_tools or []),
            *(harness_api_tools or []),
            *create_url_tools(),
        ]
        tools = [
            *(replace(tool, shared_read=True) for tool in reads),
            *create_native_sql_tools(
                registry,
                llm,
                memory_db,
                config,
                agent_role=None if is_core else agent_role,
            ),
            *mcp_tool_defs,
            *create_time_tools(),
        ]
        if is_core:
            tools.extend(create_har_analysis_tools())
        return (
            tools
            if is_core
            else [tool for tool in tools if tool.available_to(agent_role)]
        )

    def service_agent_tools(
        self,
        agent_role: AgentRole,
        *,
        service_agents: dict[AgentRole, Any] | None = None,
        team_name: str = "core",
    ) -> list:
        knowledge_tool = self._knowledge_for_team(team_name)[agent_role].as_tool(
            tool_name="delegate_to_knowledge",
            is_enabled=lambda ctx, _agent: documentation_enabled(
                ctx.context.request_state
            ),
            tool_description=(
                "Approved learnings are searched automatically at investigation "
                "and task start, with relevant results shared in context; do not "
                "delegate just to repeat that search. Use Knowledge for documentation, runbooks, or ownership. "
                "Do not use it for code, configuration, "
                "flag-key, or deployment lookups; use Sourcebot/GitHub/Harness. "
                "If those direct tools are unavailable, report that instead of "
                "substituting an Atlassian search."
            ),
            max_turns=self._config.agent_max_turns,
            hooks=LLMUsageAuditHooks(),
        )
        tools = [
            guarded_delegation(
                knowledge_tool,
                target="knowledge",
                maximum=self._config.collaboration_max_rounds,
                review_delegation=service_agents["core"].review_delegation
                if service_agents
                else None,
                learning_search=self.search_task_learnings,
            ),
            *self._direct_tools[agent_role],
        ]
        if service_agents:
            tools.extend(
                guarded_delegation(
                    agent.as_tool(
                        tool_name=f"delegate_to_{key}",
                        tool_description=(
                            f"Ask the {key.replace('_', ' ')} service agent to investigate "
                            "a focused question or follow-up. Include relevant evidence "
                            "and the precise unresolved point. The agent returns "
                            "findings and evidence gaps. Any agent can consult teammates; "
                            "reuse existing findings and ask only about unresolved work."
                        ),
                    ),
                    target=key,
                    maximum=self._config.collaboration_max_rounds,
                    review_delegation=service_agents["core"].review_delegation
                    if service_agents
                    else None,
                    learning_search=self.search_task_learnings,
                )
                for key, agent in service_agents.items()
                if key != agent_role
            )
        return tools

    def connect_knowledge_agents(
        self,
        service_agents: dict[AgentRole, Any],
        *,
        team_name: str = "core",
    ) -> None:
        """Knowledge can consult the same team, without a separate delegation tree."""
        for role, knowledge in self._knowledge_for_team(team_name).items():
            knowledge.agent.tools.extend(
                tool
                for tool in self.service_agent_tools(
                    role, service_agents=service_agents, team_name=team_name
                )
                if tool.name.startswith("delegate_to_")
                and tool.name != "delegate_to_knowledge"
            )
            # Include the originating role as well: Knowledge is a different agent.
            own = service_agents[role]
            knowledge.agent.tools.append(
                guarded_delegation(
                    own.as_tool(
                        tool_name=f"delegate_to_{role}",
                        tool_description=f"Ask the {role} agent a focused unresolved question.",
                    ),
                    target=role,
                    maximum=self._config.collaboration_max_rounds,
                    review_delegation=service_agents["core"].review_delegation
                    if service_agents
                    else None,
                    learning_search=self.search_task_learnings,
                )
            )

    def schedule_learning_review(
        self,
        agent_role: AgentRole,
        query: str,
        solution: str,
        tool_calls: list[dict],
        *,
        user_statements: list[str] | None = None,
        shared_findings: list[dict] | None = None,
        team_name: str = "core",
    ) -> None:
        if not self._memory_enabled:
            logger.info("[learning] review skipped: database persistence is disabled")
            return
        # Tool calls from collaborators are part of the shared investigation log.
        # Collect evidence names across the team so a CORE-routed answer can learn
        # from (for example) a Coralogix or Auth tool call made by its delegate.
        evidence_tools = {
            tool.name
            for tools in self._direct_tool_defs.values()
            for tool in tools
            if tool.name not in _NON_EVIDENCE_TOOLS
            or tool.name == "read_investigation_evidence"
        }
        evidence_tools.update(
            {"discover_tools", "read_shared_findings", "update_shared_findings"}
        )
        schedule_background_learning_review(
            knowledge_agent=self._knowledge_for_team(team_name)[agent_role].agent,
            agent_role=agent_role,
            query=query,
            solution=solution,
            tool_calls=tool_calls,
            evidence_tools=evidence_tools,
            user_statements=user_statements or [],
            shared_findings=shared_findings or [],
        )

    def prefill_historical_investigation(
        self, query: str, solution: str, tool_calls: list[dict]
    ) -> dict[str, Any]:
        """Extract cited learnings from one retained audit row."""
        evidence_tools = {
            tool.name
            for tools in self._direct_tool_defs.values()
            for tool in tools
            if tool.name not in _NON_EVIDENCE_TOOLS
            or tool.name == "read_investigation_evidence"
        }
        evidence_tools.update(
            {"discover_tools", "read_shared_findings", "update_shared_findings"}
        )
        return review_historical_investigation(
            knowledge_agent=self._knowledge["core"].agent,
            agent_role="core",
            query=query,
            solution=solution,
            tool_calls=tool_calls,
            evidence_tools=evidence_tools,
        )

    def get_tools_info(self) -> list:
        tools = []
        for agent_role in AGENT_ROLES:
            tools.extend(self._knowledge[agent_role].get_tools_info())
            tools.extend(tool.to_info() for tool in self._direct_tool_defs[agent_role])
        return tools

    def available_tool_names(self) -> list[str]:
        return sorted(
            {tool.name for tools in self._direct_tool_defs.values() for tool in tools}
        )

    def core_planning_tools(self) -> list:
        """CORE's planning pass uses its normal read-only tools, without delegation or writes."""
        return [
            tool
            for tool in self._direct_tools["core"]
            if tool.name != "update_investigation"
        ]
