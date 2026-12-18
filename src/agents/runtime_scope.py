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
    basis: Literal["user", "evidence", "learning"]
    source_excerpt: str = Field(
        min_length=2,
        max_length=300,
        description=(
            "A short literal quote from the user question (basis='user'), a successful "
            "tool result in this run (basis='evidence'), or an injected approved learning "
            "(basis='learning'). Use the user quote for the requested service/environment, "
            "then resolve exact runtime targets from approved learnings or "
            "inventory/config/catalog evidence. Do not use task-plan paraphrases as user "
            "quotes or guess an exact target."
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
        "resolve_runtime_scope with a user request, approved learning, or existing evidence "
        "that establishes "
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


_LEARNING_ID_RE = re.compile(r"^learning_id:\s*(\S+)", re.MULTILINE)
_EMPTY_LEARNING_SENTINEL = "no approved domain knowledge entries match this query."


def _extract_learning_blocks(state: dict) -> list[tuple[str, str | None]]:
    """Return (text, learning_id) pairs from injected approved learnings in request_state."""
    raw_contexts: list[str] = []
    shared_context = state.get("_approved_learning_context")
    if isinstance(shared_context, str) and shared_context.strip():
        raw_contexts.append(shared_context)
    agent_contexts = state.get("_agent_approved_learning_context")
    if isinstance(agent_contexts, dict):
        for value in agent_contexts.values():
            if isinstance(value, str) and value.strip():
                raw_contexts.append(value)

    blocks: list[tuple[str, str | None]] = []
    for raw in raw_contexts:
        for chunk in raw.split("\n\n---\n\n"):
            text = chunk.strip()
            if not text or text.casefold().startswith(_EMPTY_LEARNING_SENTINEL):
                continue
            match = _LEARNING_ID_RE.search(text)
            blocks.append((text, match.group(1) if match else None))
    return blocks


def _matching_learning_blocks(
    normalized_excerpt: str, learning_blocks: list[tuple[str, str | None]]
) -> list[tuple[str, str | None]]:
    if not normalized_excerpt:
        return []
    return [
        block
        for block in learning_blocks
        if normalized_excerpt in _normalize_excerpt(block[0])
    ]


def _unique_learning_ids(blocks: list[tuple[str, str | None]]) -> list[str]:
    ids: list[str] = []
    seen: set[str] = set()
    for _, learning_id in blocks:
        if learning_id and learning_id not in seen:
            seen.add(learning_id)
            ids.append(learning_id)
    return ids


def _target_in_text(item: dict, text_lower: str) -> bool:
    provider = item.get("provider")
    target = str(item.get("target") or "").strip().casefold()
    if not target:
        return False
    if provider == "launchdarkly" and "/" in target:
        project, env = target.split("/", 1)
        if project not in text_lower or env not in text_lower:
            return False
    elif target not in text_lower:
        return False
    namespace = str(item.get("namespace") or "").strip().casefold()
    if namespace and namespace not in text_lower:
        return False
    return True


def _learning_ids_for_targets(
    targets: list[dict], learning_blocks: list[tuple[str, str | None]]
) -> list[str]:
    matched: list[tuple[str, str | None]] = []
    for block in learning_blocks:
        lower = block[0].casefold()
        if any(_target_in_text(item, lower) for item in targets):
            matched.append(block)
    return _unique_learning_ids(matched)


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
        learning_blocks = _extract_learning_blocks(state)
        learning_texts = [text for text, _ in learning_blocks]
        normalized_excerpt = _normalize_excerpt(source_excerpt)

        matched_learning_blocks: list[tuple[str, str | None]] = []
        if basis == "user":
            excerpt_matched = bool(normalized_excerpt) and (
                normalized_excerpt in _normalize_excerpt(user_source)
            )
        elif basis == "learning":
            matched_learning_blocks = _matching_learning_blocks(
                normalized_excerpt, learning_blocks
            )
            excerpt_matched = bool(matched_learning_blocks)
        else:
            excerpt_matched = bool(normalized_excerpt) and any(
                normalized_excerpt in _normalize_excerpt(source)
                for source in evidence_sources
            )

        # When every declared target (and namespace) is literally present in
        # successful tool/cached evidence, accept even if the agent summarized a
        # table or mistakenly tagged basis="user" after reading context evidence.
        targets_in_evidence = _targets_grounded_in_sources(targets, evidence_sources)
        effective_basis = basis
        matched_learning_ids: list[str] = (
            _unique_learning_ids(matched_learning_blocks)
            if basis == "learning" and excerpt_matched
            else []
        )

        if not excerpt_matched:
            if targets_in_evidence:
                effective_basis = "evidence"
            elif basis == "evidence" and (
                matched_learning_blocks := _matching_learning_blocks(
                    normalized_excerpt, learning_blocks
                )
            ):
                # Agents occasionally tag a verbatim quote from an injected
                # approved learning as basis="evidence"; record its true provenance.
                effective_basis = "learning"
                matched_learning_ids = _unique_learning_ids(matched_learning_blocks)
            elif basis == "learning" and _targets_grounded_in_sources(
                targets, [*evidence_sources, *learning_texts]
            ):
                effective_basis = "learning"
                matched_learning_ids = _learning_ids_for_targets(
                    targets, learning_blocks
                )
            else:
                return (
                    "Error: Scope not resolved: source_excerpt must "
                    "match wording in the original user question, an injected "
                    "approved learning, or a successful tool result (or every "
                    "declared target and namespace must appear in successful "
                    "evidence, or in approved learnings when basis='learning'). "
                    "Use a short literal excerpt; task-plan paraphrases are not "
                    "user evidence. If a name is unknown or misspelled, search "
                    "the relevant catalog or owning config first, then resolve "
                    "the discovered exact target."
                )

        previous = state.get("_runtime_scope", {}).get("targets", [])
        combined = {
            (item["provider"], item["target"], item.get("namespace")): item
            for item in [*previous, *targets]
        }
        scope = {
            "environment": environment,
            "targets": list(combined.values()),
            "basis": effective_basis,
            "source_excerpt": source_excerpt,
            "reason": reason,
        }
        if effective_basis == "learning" and matched_learning_ids:
            scope["learning_ids"] = matched_learning_ids
        state["_runtime_scope"] = scope
        state.setdefault("trace", []).append(
            {"event": "runtime_scope_resolved", **scope}
        )
        return json.dumps(scope)

    return [
        ToolDef(
            name="resolve_runtime_scope",
            description=(
                "Resolve environment/region before live EKS or LD reads using explicit user scope, "
                "injected approved learnings (basis='learning'; verify live state via read-only tools), "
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
