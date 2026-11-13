from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Any, cast

from src.agents.agent_context import AgentRole
from src.agents.agent_routing_config import (
    ALLOWED_KEYS,
    DEFAULT_ROUTE,
    LOW_CONFIDENCE_THRESHOLD,
    ROUTING_PROMPT,
    SERVICE_AGENT_PROMPTS,
)
from src.agents.service_agent import ServiceAgent
from src.config import Config

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class RouteDecision:
    route: AgentRole
    confidence: float
    reason: str = ""


def _is_atlassian_request(query: str, text: str) -> bool:
    document_reference = re.search(r"\b(jira|confluence|rovo|atlassian)\b", text)
    return bool(
        document_reference
        and (
            re.search(r"\b(read|fetch|get|find|search|summarize|summarise|show|look up)\b", text)
            or re.fullmatch(r"https?://\S+atlassian\.net/\S+", query.strip())
        )
        or re.fullmatch(r"(?:read|fetch|get|show|summarize|summarise)?\s*[A-Z][A-Z0-9]+-\d+[?.]?", query.strip(), re.I)
    )


def _is_coralogix_request(text: str) -> bool:
    if re.search(r"\b(code|implementation|instrumentation|definition|define|implement|add)\b", text):
        return False
    return bool(
        re.search(r"\bcoralogix\b", text)
        or re.search(
            r"(?:^query\b|\b(show|fetch|search|check|plot|graph|count|measure|compare|get|find)\b).*"
            r"\b(logs?|metrics?|promql|throughput|latency|rps|rpm|cpu|memory|error rate)\b",
            text,
        )
    )


def _route_research_request(query: str, text: str) -> AgentRole | None:
    if _is_atlassian_request(query, text):
        return "atlassian"
    if _is_coralogix_request(text):
        return "coralogix"
    return None


class AgentRouter:
    def __init__(
        self,
        *,
        config: Config,
        llm: Any,
        team: Any,
    ):
        self._config = config
        self._llm = llm
        self._team = team
        self._agents: dict[AgentRole, ServiceAgent] = {key: self._create_agent(key) for key in ALLOWED_KEYS}
        for key, agent in self._agents.items():
            agent.set_tools(self._team.service_agent_tools(key, service_agents=self._agents))
        self._team.connect_knowledge_agents(self._agents)

    def _create_agent(
        self,
        key: AgentRole,
        service_agents: dict[AgentRole, ServiceAgent] | None = None,
    ) -> ServiceAgent:
        tools = self._team.service_agent_tools(key, service_agents=service_agents)
        system_prompt = SERVICE_AGENT_PROMPTS[key]
        agent = ServiceAgent(
            config=self._config,
            agent_key=key,
            system_prompt_base=system_prompt,
            tools=tools,
        )
        logger.info(
            "[router] created agent key=%s type=%s tools=%d",
            key,
            type(agent).__name__,
            len(tools),
        )
        return agent

    def classify(self, query: str) -> RouteDecision:
        ownership_route = self._route_by_clear_ownership(query)
        if ownership_route is not None:
            logger.info(
                "[router] ownership rule routed to %s",
                ownership_route,
            )
            return RouteDecision(
                ownership_route,
                1.0,
                "Matched an explicit Backend Foundations service ownership rule.",
            )
        try:
            parsed = self._llm.json_response(
                system_prompt=ROUTING_PROMPT,
                user_prompt=query or "",
                service="routing",
                model=self._config.llm.routing_model_id,
                max_output_tokens=200,
                raise_errors=True,
            )
        except Exception as exc:
            logger.warning(
                "[router] classifier failed (%s); defaulting to %s",
                exc,
                DEFAULT_ROUTE,
            )
            return self._fallback(f"router error: {exc}")

        if not parsed:
            logger.warning(
                "[router] classifier returned invalid JSON; defaulting to %s",
                DEFAULT_ROUTE,
            )
            return self._fallback("router returned unparseable response")

        route = parsed.get("route")
        if route not in ALLOWED_KEYS:
            logger.warning(
                "[router] classifier returned unknown key %s; defaulting to %s",
                route,
                DEFAULT_ROUTE,
            )
            return self._fallback(f"unknown route: {route}")

        try:
            confidence = float(parsed.get("confidence", 0.0))
        except (TypeError, ValueError):
            confidence = 0.0
        confidence = max(0.0, min(1.0, confidence))
        reason = parsed.get("reason") or ""
        if not isinstance(reason, str):
            reason = str(reason)
        if confidence < LOW_CONFIDENCE_THRESHOLD:
            logger.info(
                "[router] low confidence %.2f; routing to coordinator %s",
                confidence,
                DEFAULT_ROUTE,
            )
            return RouteDecision(DEFAULT_ROUTE, confidence, reason)
        logger.info(
            "[router] routed to %s confidence=%.2f reason=%s",
            route,
            confidence,
            reason,
        )
        return RouteDecision(
            route=cast(AgentRole, route),
            confidence=confidence,
            reason=reason,
        )

    @staticmethod
    def _fallback(reason: str) -> RouteDecision:
        return RouteDecision(DEFAULT_ROUTE, 0.0, reason)

    @staticmethod
    def _route_by_clear_ownership(query: str) -> AgentRole | None:
        """Route unambiguous service ownership before asking the LLM classifier."""
        # History and notes supply context to the model classifier, not literal routing keywords.
        query = (query or "").rsplit("## Current question\n", 1)[-1]
        text = re.sub(r"[^a-z0-9]+", " ", query.lower()).strip()
        research_route = _route_research_request(query or "", text)
        if research_route:
            return research_route
        # Deployment intent takes precedence over the service name, so an exact
        # PComp/auth/GQL version lookup reaches the live-state investigator.
        if re.search(
            r"\b(deploy|deployed|deploying|deployment|deployments|rollout|rollouts|"
            r"rollback|rollbacks|harness|pipeline|pipelines|eks|kubernetes|"
            r"running images?|running versions?|image tags?)\b",
            text,
        ) or re.search(
            (
                "\\b(what|which|current)\\b.*\\b(commit|sha|versi"
                "on|image)\\b.*\\b(prod|production|dev|qa|pp|pre"
                "prod|load|cluster|running)\\b"
            ),
            text,
        ):
            return "deployment"
        signals: set[AgentRole] = set()

        if re.search(
            r"\b(auth|authentication|authorization|token|token validation|"
            r"token validator|token enforcer|token refresh|force block|force refresh|"
            r"passport|jwt|enrich|enrichment|enricher|enforcer|proxystate|proxy state|"
            r"seceng gateway|gateway dummy|dummy service|gateway enforce builder|um token|cuckoo filter|crl|"
            r"central ratelimit)\b",
            text,
        ):
            signals.add("auth_services")

        if re.search(
            r"\b(pcomp|page compositor|binder|widget binder|binder plugin|query mapper|"
            r"page composition|server side cache|server side caching|server cache|"
            r"core server cache|cache key|cache ttl|ttl jitter|entity cache|"
            r"entity caching|client prefetch|load shedding|widget template)\b",
            text,
        ):
            signals.add("pcomp")

        if re.search(
            r"\b(layout service|retool|ls|page widget management console|"
            r"hopp|hotstar page portal|page layout dashboard|layout service dashboard|"
            r"ls 2 0 rest api|wlr ingestion|dynamic space|lazy space|page template|"
            r"widget type configuration|widget instance configuration|"
            r"layout resolution|layout resolver|page resolver|"
            r"layout api|layout version|space pagination|sqlc migration|dashboard|"
            r"page resolver fallback)\b",
            text,
        ):
            signals.add("layout_service")

        # The local Retool tree has a PComp Server Side Cache Config Editor.
        # Keep that cache-owned workflow with PComp; other page/layout Retool
        # workflows belong to Layout Service.
        if (
            "retool" in text
            and "pcomp" in signals
            and re.search(
                r"\b(server side cache|server cache|cache key|cache ttl|entity cache|"
                r"core server cache)\b",
                text,
            )
            and not re.search(
                r"\b(layout service|page layout dashboard|layout service dashboard|"
                r"page template|widget type|widget instance|space pagination|"
                r"dynamic space|lazy space|page resolver)\b",
                text,
            )
        ):
            signals.discard("layout_service")

        if re.search(
            r"\b(gql router|graphql router|rust gql gateway|dds|apollo router|supergraph|subgraph|federation|"
            r"query plan|query planning|query timeout|subgraph timeout|connect timeout|"
            r"router config|hive schema)\b",
            text,
        ):
            signals.add("gql_router")

        if len(signals) == 1:
            return next(iter(signals))
        if not signals and re.search(r"\b(launchdarkly|launch darkly|ld)\b", text):
            return "launchdarkly"
        return None

    def resolve(self, query: str) -> tuple[RouteDecision, ServiceAgent]:
        decision = self.classify(query)
        return decision, self._agents[decision.route]

    def resolve_forced(
        self, route: AgentRole, *, reason: str = "user-selected agent role"
    ) -> tuple[RouteDecision, ServiceAgent]:
        decision = RouteDecision(
            route=route,
            confidence=1.0,
            reason=reason,
        )
        return decision, self._agents[route]

    def collate(self, ctx: Any, draft: str) -> str:
        return self._agents[DEFAULT_ROUTE].collate(ctx, draft)
