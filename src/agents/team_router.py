"""Deterministic request-to-team routing before planner execution."""

from __future__ import annotations

import re
from dataclasses import dataclass


_MARKER = re.compile(r"\[\[oncall-team:([a-z0-9_-]+)\]\]", re.IGNORECASE)


@dataclass(frozen=True)
class TeamRoute:
    """The selected planner and the model-safe request text."""

    team: str
    query: str
    source: str


class TeamRouter:
    """Route explicit, trusted Slack hand-off markers without an LLM call."""

    def __init__(self, teams: set[str], default_team: str = "core") -> None:
        normalized = {team.strip().lower() for team in teams if team.strip()}
        if default_team not in normalized:
            raise ValueError("default_team must be a registered team")
        self._teams = normalized
        self._default_team = default_team

    def route(
        self,
        query: str,
        *,
        requested_team: str | None = None,
        allow_marker: bool = False,
    ) -> TeamRoute:
        """Select a registered team and remove control markers from model input."""
        if requested_team:
            team = requested_team.strip().lower()
            if team not in self._teams:
                raise ValueError(f"Unknown on-call team: {requested_team}")
            matches = {match.group(1).lower() for match in _MARKER.finditer(query)}
            if matches and matches != {team}:
                raise ValueError(
                    "Slack hand-off contains an unknown or ambiguous team marker"
                )
            return TeamRoute(
                team=team, query=_MARKER.sub("", query).strip(), source="request"
            )

        matches = list(_MARKER.finditer(query))
        selected = self._default_team
        source = "default"
        if matches:
            candidates = {match.group(1).lower() for match in matches}
            if len(candidates) != 1 or not candidates <= self._teams:
                raise ValueError(
                    "Slack hand-off contains an unknown or ambiguous team marker"
                )
            if not allow_marker:
                raise ValueError("Untrusted Slack hand-off marker")
            selected = candidates.pop()
            source = "slack_marker"
        clean_query = _MARKER.sub("", query)
        return TeamRoute(team=selected, query=clean_query.strip(), source=source)
