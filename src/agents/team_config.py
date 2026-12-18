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


def configured_teams() -> frozenset[str]:
    """Return every registered non-Core team plus the always-present Core team."""
    teams = {"core"}
    for path in _TEAM_CONFIG_DIR.glob("*.yaml"):
        if _TEAM_NAME.fullmatch(path.stem):
            read_team_config(path.stem)
            teams.add(path.stem)
    return frozenset(teams)


def is_configured_team(team: str) -> bool:
    return str(team).strip().lower() in configured_teams()


def team_repositories(team: str) -> tuple[str, ...]:
    """Return the declared repository scope for a configured non-Core team."""
    normalized = str(team).strip().lower()
    if normalized == "core":
        return ()
    config = read_team_config(normalized)
    values: list[str] = []
    repositories = config.get("repositories", {})
    if not isinstance(repositories, dict):
        raise ValueError(f"Team configuration has invalid repositories: {normalized}")
    for group in repositories.values():
        if not isinstance(group, list) or not all(isinstance(repo, str) for repo in group):
            raise ValueError(f"Team configuration has invalid repositories: {normalized}")
        values.extend(repo.strip() for repo in group if repo.strip())
    services = config.get("services", {})
    if not isinstance(services, dict):
        raise ValueError(f"Team configuration has invalid services: {normalized}")
    for service in services.values():
        repository = service.get("repository") if isinstance(service, dict) else None
        if isinstance(repository, str) and repository.strip():
            values.append(repository.strip())
    return tuple(dict.fromkeys(values))


def all_team_repositories() -> tuple[str, ...]:
    """Return the de-duplicated repository cache scope for every configured team."""
    return tuple(
        dict.fromkeys(
            repo for team in configured_teams() if team != "core" for repo in team_repositories(team)
        )
    )


def team_cluster_regions(team: str) -> dict[str, str]:
    """Return explicitly configured cluster suffix-to-region mappings for one team."""
    normalized = str(team).strip().lower()
    if normalized == "core":
        return {}
    value = read_team_config(normalized).get("cluster_regions", {})
    if not isinstance(value, dict) or not all(
        isinstance(key, str) and key and isinstance(region, str) and region
        for key, region in value.items()
    ):
        raise ValueError(f"Team configuration has invalid cluster_regions: {normalized}")
    return dict(value)


def configured_oncall_bot_teams() -> dict[str, str]:
    """Map configured immutable on-call Slack user IDs to their team names."""
    result: dict[str, str] = {}
    for team in configured_teams() - {"core"}:
        slack = read_team_config(team).get("slack", {})
        if not isinstance(slack, dict):
            raise ValueError(f"Team configuration has invalid slack mapping: {team}")
        user_id = slack.get("oncall_bot_user_id", "")
        if not user_id:
            continue
        if not isinstance(user_id, str) or not user_id.strip():
            raise ValueError(f"Team configuration has invalid on-call Slack user ID: {team}")
        normalized = user_id.strip()
        if normalized in result:
            raise ValueError(f"Slack on-call bot is assigned to multiple teams: {normalized}")
        result[normalized] = team
    return result


def team_config_value(team: str, dotted_path: str, default: Any = "") -> Any:
    """Return a value from team config without treating it as a secret setting."""
    value: Any = read_team_config(team)
    for part in dotted_path.split("."):
        if not isinstance(value, dict) or part not in value:
            return default
        value = value[part]
    return value


def team_launchdarkly_projects() -> dict[str, str]:
    """Return every explicitly configured team LaunchDarkly project.

    Team configuration is the source of truth for a team's service-to-project
    mappings.  This makes the common read-only LaunchDarkly tools automatically
    aware of projects when a new team config is added, without adding code for
    that team.
    """
    projects: dict[str, str] = {}
    for path in sorted(_TEAM_CONFIG_DIR.glob("*.yaml")):
        team = path.stem
        if not _TEAM_NAME.fullmatch(team):
            continue
        config = read_team_config(team)
        services = config.get("services", {})
        if not isinstance(services, dict):
            raise ValueError(f"Team configuration has invalid services: {team}")
        for service_name, service in services.items():
            if not isinstance(service_name, str) or not isinstance(service, dict):
                raise ValueError(f"Team configuration has invalid service: {team}")
            mappings = service.get("launchdarkly_projects", {})
            if not isinstance(mappings, dict):
                raise ValueError(
                    f"Team service has invalid LaunchDarkly mappings: {team}/{service_name}"
                )
            for environment, project in mappings.items():
                if (
                    not isinstance(environment, str)
                    or not environment.strip()
                    or not isinstance(project, str)
                    or not project.strip()
                ):
                    raise ValueError(
                        "Team service has an invalid LaunchDarkly project: "
                        f"{team}/{service_name}"
                    )
                description = (
                    f"{team} {service_name.replace('_', ' ')} ({environment})"
                )
                existing = projects.get(project)
                if existing and existing != description:
                    raise ValueError(
                        "LaunchDarkly project is mapped by multiple team services: "
                        f"{project} ({existing}; {description})"
                    )
                projects[project] = description
    return projects
