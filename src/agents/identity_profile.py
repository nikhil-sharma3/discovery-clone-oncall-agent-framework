"""Initial, source-derived Identity team profile."""

import re
from typing import Any

from src.agents.team_config import read_team_config

IDENTITY_TEAM = "identity"
_CONFIG = read_team_config(IDENTITY_TEAM)


def _mapping(name: str) -> dict[str, Any]:
    value = _CONFIG.get(name)
    if not isinstance(value, dict):
        raise ValueError(f"Identity configuration requires mapping: {name}")
    return value


IDENTITY_REPOSITORIES = {
    group: tuple(repositories)
    for group, repositories in _mapping("repositories").items()
}
IDENTITY_SERVICES = {
    name: {
        **service,
        "harness_services": tuple(service["harness_services"]),
    }
    for name, service in _mapping("services").items()
}
IDENTITY_HARNESS_PROJECT = str(_CONFIG["harness_project"])
IDENTITY_ARCHITECTURE_SOURCE = _mapping("architecture_source")
IDENTITY_CONTEXT_SNAPSHOTS = _mapping("context_snapshots")
IDENTITY_AGENT_GROUPS = {
    group: tuple(services) for group, services in _mapping("agent_groups").items()
}
IDENTITY_AGENT_CATALOG = _mapping("agent_catalog")
IDENTITY_ROLE_TO_GROUP = _mapping("role_to_group")
IDENTITY_AGENT_CONTEXTS = _mapping("agent_contexts")
IDENTITY_ARCHITECTURE_DIAGRAM = str(_CONFIG["architecture_diagram"])
EXTERNAL_DEPENDENCIES = {
    owner: tuple(repositories)
    for owner, repositories in _mapping("external_dependencies").items()
}

IDENTITY_PLANNER_CONTEXT = (
    "You are the Identity on-call planner. Route only within the Identity ownership "
    "surface unless evidence establishes a cross-team dependency. Identity covers user "
    "management, token validation, session tracking (including um-dds), communication/OTP, "
    "gateway enrichment, and Identity deployment infrastructure. um-token-service is "
    "deprecated: do not assign new investigation work to it unless the question is explicitly "
    "historical. Device Fingerprint is owned by Trust; inspect its repository only to establish "
    "the Identity-to-Trust call boundary, then label Trust as the owner. Passport/proto "
    "repositories are owned by Core and represent user-token contracts; inspect them for "
    "contract compatibility but do not assign ownership to Identity. Start with the smallest "
    "owning service group and use repository evidence for code behavior, EKS for current "
    "workloads, Harness for pipeline history, Coralogix for scoped telemetry, and LaunchDarkly "
    "only after resolving the implementation key and evaluation context. Shared learnings are "
    "hints, not live evidence.\n\nIdentity agent context:\n"
    + "\n".join(
        f"- {group}: {context}" for group, context in IDENTITY_AGENT_CONTEXTS.items()
    )
    + "\n\nArchitecture orientation from Confluence page 4381345675, version 15 (not live evidence):\n```mermaid\n"
    + IDENTITY_ARCHITECTURE_DIAGRAM
    + "\n```"
)


_IDENTITY_NAMING_RULE = (
    "\n\nTeam identity: You are acting for Identity. Refer to the investigation "
    "lead as Identity Lead, never CORE or CORE ON-CALL. Core is a separate team "
    "and may be named only when discussing its owned Passport/proto contracts or "
    "another explicit cross-team handoff."
)


def identity_framework_prompt(framework_prompt: str) -> str:
    """Adapt framework-level coordinator wording for an Identity run."""
    return re.sub(r"\bCORE\b", "Identity Lead", framework_prompt)


def identity_planning_prompt(framework_prompt: str) -> str:
    """Combine Identity context with team-correct planner instructions."""
    return (
        IDENTITY_PLANNER_CONTEXT
        + "\n\nFramework investigation workflow:\n"
        + identity_framework_prompt(framework_prompt)
        + _IDENTITY_NAMING_RULE
    )


def identity_agent_prompt(role: str, framework_prompt: str) -> str:
    """Bind a stable framework role to one explicit Identity service group."""
    group = IDENTITY_ROLE_TO_GROUP[role]
    catalog_entry = IDENTITY_AGENT_CATALOG[role]
    group_context = IDENTITY_AGENT_CONTEXTS[group]
    return (
        IDENTITY_PLANNER_CONTEXT
        + "\n\nAssigned Identity agent:\n"
        + f"- {catalog_entry}\n"
        + f"- Scope: {group_context}\n"
        + "- Do not investigate unrelated Backend Foundations services. For cross-team "
        "dependencies, establish the call boundary and name the owning team.\n\n"
        + "Framework investigation workflow:\n"
        + identity_framework_prompt(framework_prompt)
        + _IDENTITY_NAMING_RULE
    )
