"""Read versioned, non-secret configuration owned by an on-call team."""

from functools import lru_cache
from pathlib import Path
import re
from typing import Any

import yaml

_TEAM_NAME = re.compile(r"^[a-z][a-z0-9_-]*$")
_TEAM_CONFIG_DIR = Path(__file__).resolve().parents[2] / "configs" / "teams"


@lru_cache(maxsize=None)
def read_team_config(team: str) -> dict[str, Any]:
    """Load one checked-in team configuration after minimal shape validation."""
    normalized_team = str(team).strip().lower()
    if not _TEAM_NAME.fullmatch(normalized_team):
        raise ValueError(f"Invalid team configuration name: {team!r}")

    path = _TEAM_CONFIG_DIR / f"{normalized_team}.yaml"
    if not path.exists():
        raise ValueError(f"Team configuration not found: {normalized_team}")
    with path.open() as stream:
        config = yaml.safe_load(stream) or {}
    if not isinstance(config, dict):
        raise ValueError(f"Team configuration must be a mapping: {normalized_team}")
    if config.get("version") != 1 or config.get("team") != normalized_team:
        raise ValueError(
            f"Team configuration has an invalid version or team: {normalized_team}"
        )
    return config


def team_config_value(team: str, dotted_path: str, default: Any = "") -> Any:
    """Return a value from team config without treating it as a secret setting."""
    value: Any = read_team_config(team)
    for part in dotted_path.split("."):
        if not isinstance(value, dict) or part not in value:
            return default
        value = value[part]
    return value
