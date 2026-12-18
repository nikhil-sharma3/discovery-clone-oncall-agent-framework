"""User-facing team labels while preserving stable internal agent role IDs."""

from collections.abc import Mapping
from typing import Any

from src.agents.configured_team_profile import team_label


def coordinator_label(request_state: Mapping[str, Any] | None) -> str:
    """Return the on-call lead label for the active investigation team."""
    team = str(request_state.get("team", "core")) if request_state else "core"
    if team != "core":
        return f"{team_label(team)} Lead"
    return "CORE"


def agent_progress_label(
    agent_key: str, request_state: Mapping[str, Any] | None
) -> str:
    """Render an internal role ID as a team-specific progress label."""
    normalized = str(agent_key).strip().lower()
    team = str(request_state.get("team", "core")) if request_state else "core"
    prefix = f"{team}_" if team != "core" else ""
    is_team_agent = bool(prefix) and normalized.startswith(prefix)
    role = normalized.removeprefix(prefix)
    if role == "core":
        return coordinator_label(request_state)
    label = role.replace("_", " ").title() or "Agent"
    if is_team_agent or team != "core":
        return f"{team_label(team)} {label}"
    return label
