"""Owner-approved LaunchDarkly project keys shared by every agent."""

from typing import Literal

from src.agents.team_context import optional_profile_json

SERVICE_PROJECTS = optional_profile_json("launchdarkly_projects.json") or {}
if not SERVICE_PROJECTS or not all(
    k.strip() and isinstance(v, str) for k, v in SERVICE_PROJECTS.items()
):
    raise ValueError(
        "launchdarkly_projects.json must map approved project keys to service descriptions"
    )
LaunchDarklyProject = Literal[*SERVICE_PROJECTS]


def project_guidance() -> str:
    return "\n".join(f"- {key}: {service}" for key, service in SERVICE_PROJECTS.items())
