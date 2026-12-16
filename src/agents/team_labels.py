"""User-facing team labels while preserving stable internal agent role IDs."""

from collections.abc import Mapping
from typing import Any

IDENTITY_TEAM = "identity"


def coordinator_label(request_state: Mapping[str, Any] | None) -> str:
    """Return the on-call lead label for the active investigation team."""
    if request_state and request_state.get("team") == IDENTITY_TEAM:
        return "Identity Lead"
    return "CORE"


def agent_progress_label(
    agent_key: str, request_state: Mapping[str, Any] | None
) -> str:
    """Render an internal role ID as a team-specific progress label."""
    normalized = str(agent_key).strip().lower()
    is_identity_agent = normalized.startswith(f"{IDENTITY_TEAM}_")
    role = normalized.removeprefix(f"{IDENTITY_TEAM}_")
    if role == "core":
        return coordinator_label(request_state)
    label = role.replace("_", " ").title() or "Agent"
    if is_identity_agent or (
        request_state and request_state.get("team") == IDENTITY_TEAM
    ):
        return f"Identity {label}"
    return label
