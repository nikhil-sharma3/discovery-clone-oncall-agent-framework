"""Generic agent prompts for any checked-in non-Core team configuration."""

from __future__ import annotations

import re
from typing import Any

from src.agents.team_config import read_team_config


def _mapping(config: dict[str, Any], name: str, team: str) -> dict[str, Any]:
    value = config.get(name)
    if not isinstance(value, dict):
        raise ValueError(f"Team configuration requires mapping {name}: {team}")
    return value


def team_label(team: str) -> str:
    config = read_team_config(team)
    value = config.get("display_name")
    return value.strip() if isinstance(value, str) and value.strip() else team.title()


def team_agent_catalog(team: str) -> dict[str, str]:
    config = read_team_config(team)
    catalog = _mapping(config, "agent_catalog", team)
    return {str(role): str(description) for role, description in catalog.items()}


def team_planner_context(team: str) -> str:
    config = read_team_config(team)
    label = team_label(team)
    services = _mapping(config, "services", team)
    service_lines = []
    for name, service in services.items():
        if not isinstance(service, dict):
            raise ValueError(f"Team service must be a mapping: {team}/{name}")
        repository = service.get("repository", "")
        harness = ", ".join(service.get("harness_services", []))
        projects = service.get("launchdarkly_projects", {})
        service_lines.append(
            f"- {name}: repository={repository}; Harness={harness}; LaunchDarkly={projects}"
        )
    architecture = str(config.get("architecture_diagram", "")).strip()
    architecture_text = (
        f"\n\nArchitecture orientation (not live evidence):\n```mermaid\n{architecture}\n```"
        if architecture
        else ""
    )
    return (
        f"You are the {label} on-call planner. Keep investigation ownership within "
        f"{label} unless evidence establishes a cross-team dependency. Use the active "
        "team's repositories, Harness project/services, LaunchDarkly projects, EKS mappings, "
        "and telemetry context from its checked-in configuration. Shared learnings are hints, "
        "not live evidence.\n\nConfigured services:\n"
        + "\n".join(service_lines)
        + architecture_text
    )


def team_agent_prompt(team: str, role: str, framework_prompt: str) -> str:
    config = read_team_config(team)
    contexts = _mapping(config, "agent_contexts", team)
    role_to_group = _mapping(config, "role_to_group", team)
    catalog = team_agent_catalog(team)
    group = role_to_group.get(role)
    if not isinstance(group, str) or group not in contexts:
        raise ValueError(f"Team role has no configured context: {team}/{role}")
    label = team_label(team)
    adapted = re.sub(r"\bCORE\b", f"{label} Lead", framework_prompt)
    return (
        team_planner_context(team)
        + f"\n\nYour assigned role: {catalog.get(role, role)}\n"
        + f"Team context: {contexts[group]}\n\n"
        + adapted
        + f"\n\nTeam identity: act for {label}; do not present yourself as CORE."
    )


def team_planning_prompt(team: str, framework_prompt: str) -> str:
    label = team_label(team)
    return (
        team_planner_context(team)
        + "\n\nFramework investigation workflow:\n"
        + re.sub(r"\bCORE\b", f"{label} Lead", framework_prompt)
        + f"\n\nTeam identity: act for {label}; do not present yourself as CORE."
    )
