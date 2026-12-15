"""Resolve live-read targets once and share the decision with the whole team."""

from __future__ import annotations

import json
import re
from typing import Literal

from pydantic import BaseModel, Field, model_validator

from src.agents.launchdarkly_projects import SERVICE_PROJECTS
from src.agents.shared_findings import shared_findings
from src.agents.tools.tool_def import ToolDef
from src.llm.run_context import current_request_context


class RuntimeTarget(BaseModel):
    provider: Literal["eks", "launchdarkly"]
    target: str = Field(
        min_length=1,
        max_length=200,
        description=(
            "For EKS, the exact cluster name only; pass namespace separately. "
            "For LaunchDarkly, the exact project/environment key pair."
        ),
    )
    namespace: str | None = Field(
        default=None,
        min_length=1,
        max_length=63,
        description="Optional Kubernetes namespace, separate from the EKS cluster target.",
    )

    @model_validator(mode="after")
    def validate_launchdarkly_target(self):
        if self.provider == "launchdarkly":
            if "/" not in self.target:
                raise ValueError(
                    "LaunchDarkly targets must include the exact project/environment pair."
                )
            if self.namespace is not None:
                raise ValueError("namespace is only valid for EKS targets.")
        elif "/" in self.target:
            raise ValueError(
                "EKS target must be the exact cluster name only; put the namespace "
                "in the separate namespace field."
            )
        return self


class RuntimeScopeInput(BaseModel):
    environment: str = Field(
        min_length=1,
        max_length=200,
        description="Resolved logical environment/region, or explicitly requested comparison scope.",
    )
    targets: list[RuntimeTarget] = Field(min_length=1, max_length=50)
    basis: Literal["user", "evidence"]
    source_excerpt: str = Field(
        min_length=2,
        max_length=300,
        description=(
            "A short quote from the user question or a successful tool result. "
            "Use the user quote for the requested service/environment, then discover "
            "the exact runtime target from the relevant inventory/config/catalog evidence. "
            "Do not use task-plan paraphrases as user quotes or guess an exact target."
        ),
    )
    reason: str = Field(
        min_length=8,
        max_length=1000,
        description=(
            "Why this evidence resolves the environment "
            "and maps to these exact targets. A service's "
            "presence in many clusters does not justify "
            "scanning them all."
        ),
    )


def runtime_scope_error(name: str, arguments: dict, state: dict) -> str | None:
    """Catalog discovery is free; live EKS/LD reads need a resolved target."""
    if (
        name.startswith("ld_")
        and arguments.get("project")
        and arguments["project"] not in SERVICE_PROJECTS
    ):
        return (
            "Error: LaunchDarkly project is outside the "
            "owner-approved service mapping. Use "
            "ld_list_projects for the exact allowed keys; "
            "do not resolve scope for an unrelated "
            "project."
        )
    provider, target = "", ""
    if name.startswith("eks_") and arguments.get("cluster_name"):
        provider, target = "eks", str(arguments["cluster_name"])
    elif name in {"ld_get_flag", "ld_get_segment", "ld_list_flags"} and arguments.get(
        "environment"
    ):
        provider = "launchdarkly"
        target = f"{arguments.get('project', '')}/{arguments['environment']}"
    if not target:
        return None
    scope = state.get("_runtime_scope", {})
    if any(
        item["provider"] == provider and item["target"] == target
        for item in scope.get("targets", [])
    ):
        return None
    message = (
        f"Runtime scope unresolved for {provider}:{target}. Before this live read, use "
        "resolve_runtime_scope with a user request or existing evidence that establishes "
        "the environment/region and exact targets. Do not choose an arbitrary environment "
        "or scan all clusters/LD environments because scope is missing. Continue useful "
        "code/config investigation; if the ambiguity materially affects the answer and "
        "cannot be resolved from evidence, return supported findings and ask which environment."
    )
    state.setdefault("trace", []).append(
        {"event": "runtime_scope_required", "provider": provider, "target": target}
    )
    return message


def _normalize_excerpt(value: str) -> str:
    """Ignore quote/markdown table punctuation and whitespace differences, retaining actual tokens."""
    value = value.strip().strip("`\"'“”‘’>*| ")
    value = re.sub(r"[|`\"'“”‘’]+", " ", value)
    return re.sub(r"\s+", " ", value).casefold()


def _targets_grounded_in_sources(targets: list[dict], sources: list[str]) -> bool:
    """Verify every declared runtime target (and namespace) appears in successful evidence."""
    if not targets or not sources:
        return False
    combined = "\n".join(sources).casefold()
    for item in targets:
        provider = item.get("provider")
        target = str(item.get("target") or "").strip().casefold()
        if not target:
            return False
        if provider == "launchdarkly" and "/" in target:
            project, env = target.split("/", 1)
            if project not in combined or env not in combined:
                return False
        elif target not in combined:
            return False
        namespace = str(item.get("namespace") or "").strip().casefold()
        if namespace and namespace not in combined:
            return False
    return True


def create_runtime_scope_tools() -> list[ToolDef]:
    def resolve(environment, targets, basis, source_excerpt, reason):
        run = current_request_context.get()
        state = run.request_state
        user_source = str(state.get("query", ""))
        evidence_sources = [
            str(call.get("output", ""))
            for call in run.tool_calls_log
            if not call.get("dedup")
            and not call.get("internal")
            and call.get("tool") != "resolve_runtime_scope"
            and not str(call.get("output", ""))
            .lstrip()
            .lower()
            .startswith(("error", "tool error", "mcp tool reported an error"))
        ]
        # Also allow excerpts from persisted KV evidence and carried-forward shared findings
        # so follow-up turns do not have to re-run Turn-1 discovery just to resolve scope.
        cached_outputs = state.get("_evidence_outputs")
        if isinstance(cached_outputs, dict):
            evidence_sources.extend(
                raw for raw in cached_outputs.values() if isinstance(raw, str)
            )
        for finding in shared_findings(state):
            if isinstance(finding, dict) and finding.get("finding"):
                evidence_sources.append(str(finding["finding"]))
        source_pool = [user_source] if basis == "user" else evidence_sources
        normalized_excerpt = _normalize_excerpt(source_excerpt)
        excerpt_matched = bool(normalized_excerpt) and any(
            normalized_excerpt in _normalize_excerpt(source) for source in source_pool
        )
        # When basis="evidence" and the agent summarizes a table/mapping instead of
        # copying a contiguous substring verbatim, accept if every declared target
        # (and namespace) is literally present in the successful evidence pool.
        targets_grounded = basis == "evidence" and _targets_grounded_in_sources(
            targets, evidence_sources
        )
        if not excerpt_matched and not targets_grounded:
            return (
                "Error: Scope not resolved: source_excerpt must "
                "match wording in the original user question or a successful "
                "tool result (or every declared target and namespace must appear "
                "in successful evidence). Use a short literal excerpt; task-plan "
                "paraphrases are not user evidence. If a name is unknown or "
                "misspelled, search the relevant catalog or owning config first, "
                "then resolve the discovered exact target."
            )
        previous = state.get("_runtime_scope", {}).get("targets", [])
        combined = {
            (item["provider"], item["target"], item.get("namespace")): item
            for item in [*previous, *targets]
        }
        scope = {
            "environment": environment,
            "targets": list(combined.values()),
            "basis": basis,
            "source_excerpt": source_excerpt,
            "reason": reason,
        }
        state["_runtime_scope"] = scope
        state.setdefault("trace", []).append(
            {"event": "runtime_scope_resolved", **scope}
        )
        return json.dumps(scope)

    return [
        ToolDef(
            name="resolve_runtime_scope",
            description=(
                "Resolve environment/region before live EKS or LD reads using explicit user scope "
                "or existing incident/config evidence. Discover catalogs/mappings first if needed. "
                "For EKS, set target to the exact cluster name only and provide namespace in its "
                "separate namespace field; never combine them into one target string. "
                "If scope remains materially ambiguous, ask the user rather than scanning all environments. "
                "For explicit all-environment/comparison requests, declare the relevant targets together."
            ),
            func=resolve,
            args_schema=RuntimeScopeInput,
            agent_roles=[
                "core",
                "pcomp",
                "auth_services",
                "layout_service",
                "gql_router",
                "deployment",
                "launchdarkly",
                "atlassian",
                "coralogix",
            ],
        )
    ]
