"""Evidence checks for planned and agent-initiated investigation work."""

from __future__ import annotations

import re

from src.agents.investigation import failed_call
from src.agents.tool_selection import mcp_provider_for_tool

_HARNESS_HISTORY_PATTERNS = (
    r"\bchronolog(?:y|ical)\b",
    r"\btimeline\b",
    r"\bdeployment history\b",
    r"\bhistory of (?:the )?deployment\b",
    r"\bexecution history\b",
    r"\bpipeline (?:history|execution|failure|failures|status)\b",
    r"\bdeployment (?:chronology|timeline|execution|failure|failures)\b",
    r"\b(?:historical|chronological) deployment\b",
    r"\blast successful deployment\b",
    r"\brollback history\b",
    r"\bdeployment provenance\b",
)

_LIVE_DEPLOYMENT_PATTERNS = (
    r"\blive\b",
    r"\bcurrent(?:ly)?\b",
    r"\brunning\b",
    r"\bdeployment status\b",
    r"\brollout status\b",
)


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
    if agent_role == "launchdarkly" and re.search(
        r"\b(targeting|variations?|fallthrough)\b", text
    ):
        providers.add("launchdarkly")
    if agent_role == "coralogix":
        providers.add("coralogix")
    history = any(re.search(pattern, text) for pattern in _HARNESS_HISTORY_PATTERNS)
    if agent_role == "deployment" and history:
        providers.add("harness")
    live = any(re.search(pattern, text) for pattern in _LIVE_DEPLOYMENT_PATTERNS)
    deployment_subject = re.search(
        r"\b(?:deployed (?:image|version)|pod|workload|replica|readiness)\b", text
    )
    if agent_role == "deployment" and (live or (deployment_subject and not history)):
        providers.add("eks")
    if ("kubernetes" in text and not history) or "live workload" in text:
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


def failed_evidence_providers(calls: list[dict], required: set[str]) -> set[str]:
    """Return required providers already attempted but blocked by a concrete tool error."""
    return {
        provider
        for call in calls
        if not call.get("internal") and failed_call(call) and not _repairable_read(call)
        if (provider := mcp_provider_for_tool(str(call.get("tool", "")))) in required
    }


def _repairable_read(call: dict) -> bool:
    message = str(call.get("output", "")).lower()
    return any(
        hint in message
        for hint in (
            "scope not resolved",
            "invalid jq expression",
            "not found",
            "resolve_runtime_scope",
            "resource key not found",
            "not cached",
        )
    )


def _call_matches_task_evidence(call: dict, provider: str, query: str) -> bool:
    name = str(call.get("tool", "")).casefold()
    if provider == "launchdarkly":
        return name.endswith(("_get_flag", "_get_feature_flag"))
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
