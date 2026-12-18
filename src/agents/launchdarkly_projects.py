"""Owner-approved LaunchDarkly project keys shared by every agent."""

from typing import Literal

from src.agents.team_config import team_launchdarkly_projects
from src.agents.team_context import optional_profile_json


def _project_registry() -> dict[str, str]:
    """Merge base and team-owned project mappings, rejecting ambiguous keys."""
    projects = optional_profile_json("launchdarkly_projects.json") or {}
    for project, description in team_launchdarkly_projects().items():
        existing = projects.get(project)
        if existing and existing != description:
            raise ValueError(
                "LaunchDarkly project is mapped by both base and team configuration: "
                f"{project} ({existing}; {description})"
            )
        projects[project] = description
    return projects


_BASE_PROJECTS = optional_profile_json("launchdarkly_projects.json") or {}
SERVICE_PROJECTS = _project_registry()
if not SERVICE_PROJECTS or not all(
    k.strip() and isinstance(v, str) for k, v in SERVICE_PROJECTS.items()
):
    raise ValueError(
        "launchdarkly_projects.json must map approved project keys to service descriptions"
    )
LaunchDarklyProject = Literal[*SERVICE_PROJECTS]


def projects_for_team(team: str) -> dict[str, str]:
    """Return a team's default LD projects for routing guidance."""
    normalized = str(team).strip().lower()
    if normalized == "core":
        return dict(_BASE_PROJECTS)
    return {
        key: value
        for key, value in team_launchdarkly_projects().items()
        if value.startswith(f"{normalized} ")
    }


def project_guidance(team: str = "") -> str:
    projects = projects_for_team(team) if team else SERVICE_PROJECTS
    return "\n".join(
        f"- {key}: {service}" for key, service in projects.items()
    )
