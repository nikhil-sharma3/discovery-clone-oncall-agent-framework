"""Resolve live-read targets once and share the decision with the whole team."""

from __future__ import annotations

import json
from typing import Literal

from pydantic import BaseModel, Field

from src.agents.launchdarkly_projects import SERVICE_PROJECTS
from src.agents.tools.tool_def import ToolDef
from src.llm.run_context import current_request_context


class RuntimeTarget(BaseModel):
    provider: Literal["eks", "launchdarkly"]
    target: str = Field(min_length=1, max_length=200, description="Exact EKS cluster name or LD project/environment key pair.")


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
            "One short contiguous quote from the user "
            "question or a successful tool result "
            "establishing scope. Copy it exactly; do not "
            "join separate sentences or paraphrase."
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
    if name.startswith("ld_") and arguments.get("project") and arguments["project"] not in SERVICE_PROJECTS:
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
    elif name in {"ld_get_flag", "ld_get_segment", "ld_list_flags"} and arguments.get("environment"):
        provider = "launchdarkly"
        target = f"{arguments.get('project', '')}/{arguments['environment']}"
    if not target:
        return None
    scope = state.get("_runtime_scope", {})
    if any(item["provider"] == provider and item["target"] == target for item in scope.get("targets", [])):
        return None
    message = (
        f"Runtime scope unresolved for {provider}:{target}. Before this live read, use "
        "resolve_runtime_scope with a user request or existing evidence that establishes "
        "the environment/region and exact targets. Do not choose an arbitrary environment "
        "or scan all clusters/LD environments because scope is missing. Continue useful "
        "code/config investigation; if the ambiguity materially affects the answer and "
        "cannot be resolved from evidence, return supported findings and ask which environment."
    )
    state.setdefault("trace", []).append({"event": "runtime_scope_required", "provider": provider, "target": target})
    return message


def create_runtime_scope_tools() -> list[ToolDef]:
    def resolve(environment, targets, basis, source_excerpt, reason):
        run = current_request_context.get()
        state = run.request_state
        sources = (
            [str(state.get("query", ""))]
            if basis == "user"
            else [
                str(call.get("output", ""))
                for call in run.tool_calls_log
                if not call.get("dedup")
                and not call.get("internal")
                and call.get("tool") != "resolve_runtime_scope"
                and not str(call.get("output", "")).lower().startswith(("error", "tool error"))
            ]
        )
        if not any(source_excerpt in source for source in sources):
            return (
                "Scope not resolved: source_excerpt must "
                "quote the user question or existing "
                "successful evidence. Do not invent or assume "
                "a scope."
            )
        previous = state.get("_runtime_scope", {}).get("targets", [])
        combined = {(item["provider"], item["target"]): item for item in [*previous, *targets]}
        scope = {
            "environment": environment,
            "targets": list(combined.values()),
            "basis": basis,
            "source_excerpt": source_excerpt,
            "reason": reason,
        }
        state["_runtime_scope"] = scope
        state.setdefault("trace", []).append({"event": "runtime_scope_resolved", **scope})
        return json.dumps(scope)

    return [
        ToolDef(
            name="resolve_runtime_scope",
            description=(
                "Resolve environment/region before live EKS or LD reads using explicit user scope "
                "or existing incident/config evidence. Discover catalogs/mappings first if needed. "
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
