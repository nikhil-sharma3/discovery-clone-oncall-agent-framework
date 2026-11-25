"""Evidence checks for planned and agent-initiated investigation work."""

from __future__ import annotations

import re

from src.agents.investigation import failed_call
from src.agents.tool_selection import mcp_provider_for_tool


def required_evidence_providers(query: str, agent_role: str | None = None) -> set[str]:
    text = query.casefold()
    # Cluster identifiers such as hs-eks-prod-api-apse1 contain provider-like
    # words; remove them before interpreting the task's explicit source request.
    source_text = re.sub(r"\bhs-eks-[a-z0-9-]+\b", " ", text)
    providers = {
        provider
        for provider in ("harness", "coralogix", "eks")
        if re.search(rf"\b{provider}\b", source_text)
    }
    if agent_role == "coralogix":
        providers.add("coralogix")
    if agent_role == "deployment" and any(
        term in text
        for term in (
            "history",
            "historical",
            "chronolog",
            "timeline",
            "rollout",
            "rollback",
            "deployed revision",
            "deployed version",
            "last successful deployment",
        )
    ):
        providers.add("harness")
    if "kubernetes" in text or "live workload" in text:
        providers.add("eks")
    return providers


def missing_evidence_providers(
    calls: list[dict], required: set[str], query: str
) -> set[str]:
    observed = {
        provider
        for call in calls
        if not call.get("internal") and not failed_call(call)
        if _call_matches_task_evidence(
            call,
            provider := mcp_provider_for_tool(str(call.get("tool", ""))),
            query,
        )
    }
    return required - observed


def _call_matches_task_evidence(call: dict, provider: str, query: str) -> bool:
    name = str(call.get("tool", "")).casefold()
    if provider == "harness":
        return not any(part in name for part in ("_search", "_describe", "_schema"))
    if provider == "coralogix":
        query = query.casefold()
        if _requires_historical_metrics(query):
            return "promql_range" in name
        if any(
            term in query
            for term in ("memory", "metric", "telemetry", "trend", "time series")
        ):
            return "promql" in name or name.startswith("query_coralogix_")
        return any(term in name for term in ("query_coralogix", "_logs", "dataprime"))
    return provider == "eks"


def _requires_historical_metrics(query: str) -> bool:
    return any(
        term in query
        for term in (
            "historical",
            "trend",
            "over time",
            "since ",
            "from ",
            "through ",
            "between ",
            "regression",
            "increase",
            "growth",
            "timeline",
        )
    )
