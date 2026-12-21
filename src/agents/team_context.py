"""Load one trusted team profile per process, including for reference tools."""

import json
import os
from pathlib import Path

BUNDLED_CONTEXT_DIR = Path(__file__).with_name("context")
TEAM_CONTEXT_DIR = Path(
    os.getenv("AGENT_TEAM_CONTEXT_DIR") or BUNDLED_CONTEXT_DIR
).resolve()


def read_profile_json(name: str) -> dict:
    path = TEAM_CONTEXT_DIR / name
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"Expected an object in {path}")
    return value


def optional_profile_json(name: str) -> dict | None:
    """Load an optional team-specific domain reference without leaking bundled context."""
    path = TEAM_CONTEXT_DIR / name
    if not path.is_file():
        return None
    return read_profile_json(name)


def validate_context_reference(area: str, reference: dict) -> dict[str, str]:
    """Validate a team's topic map and return safe topic-to-file mappings."""
    for key in ("intro", "description"):
        if not isinstance(reference.get(key), str) or not reference[key].strip():
            raise ValueError(
                f"{TEAM_CONTEXT_DIR / area / 'reference.json'} requires a nonempty {key}."
            )
    topics = reference.get("topics")
    if not isinstance(topics, dict) or not topics:
        raise ValueError(
            f"{TEAM_CONTEXT_DIR / area / 'reference.json'} requires a nonempty topics map."
        )
    root = (TEAM_CONTEXT_DIR / area).resolve()
    validated: dict[str, str] = {}
    missing: list[str] = []
    for topic, filename in topics.items():
        if (
            not isinstance(topic, str)
            or not topic.strip()
            or len(topic) > 80
            or not isinstance(filename, str)
            or not filename.strip()
        ):
            raise ValueError(
                f"{TEAM_CONTEXT_DIR / area / 'reference.json'} has an invalid topic entry."
            )
        path = (root / filename).resolve()
        if not path.is_relative_to(root):
            raise ValueError(
                f"Context topic {topic!r} must resolve inside {TEAM_CONTEXT_DIR / area}."
            )
        if not path.is_file():
            missing.append(topic)
        validated[topic] = str(path)
    if missing:
        raise ValueError(
            f"Team context area {TEAM_CONTEXT_DIR / area} advertises missing topics: "
            + ", ".join(sorted(missing))
        )
    max_topics = reference.get("max_topics", min(3, len(validated)))
    if (
        isinstance(max_topics, bool)
        or not isinstance(max_topics, int)
        or not 1 <= max_topics <= len(validated)
    ):
        raise ValueError(
            f"{TEAM_CONTEXT_DIR / area / 'reference.json'} max_topics must be between 1 and the topic count."
        )
    return validated


def validate_team_profile(roles: set[str]) -> None:  # noqa: C901 - validates cross-field team rules
    """Fail at startup with the complete missing profile surface, before an agent runs."""
    catalog = read_profile_json("catalog.json")
    profile_roles = set(catalog)
    if not profile_roles or "core" not in profile_roles or not profile_roles <= roles:
        raise ValueError(
            f"{TEAM_CONTEXT_DIR}/catalog.json must define core and only supported agent roles"
        )
    required = {
        "catalog.json",
        "deployment.json",
        "launchdarkly_projects.json",
        "repositories.json",
        "shared.md",
        "core.md",
        "core_role.md",
        *(f"{role}.md" for role in profile_roles),
    }
    missing = sorted(
        name for name in required if not (TEAM_CONTEXT_DIR / name).is_file()
    )
    if missing:
        raise ValueError(
            f"Team context profile {TEAM_CONTEXT_DIR} is incomplete; missing: "
            + ", ".join(missing)
        )
    empty = sorted(
        name
        for name in required
        if not (TEAM_CONTEXT_DIR / name).read_text(encoding="utf-8").strip()
    )
    if empty:
        raise ValueError(
            f"Team context profile {TEAM_CONTEXT_DIR} has empty required files: "
            + ", ".join(empty)
        )
    wrapper = (TEAM_CONTEXT_DIR / "core_role.md").read_text(encoding="utf-8")
    if "{{architecture}}" not in wrapper:
        raise ValueError(
            f"{TEAM_CONTEXT_DIR / 'core_role.md'} must include {{architecture}} "
            "so CORE receives the team architecture context."
        )
    deployment = read_profile_json("deployment.json")
    if (
        not isinstance(deployment.get("harness_repository"), str)
        or not deployment["harness_repository"].strip()
        or not isinstance(deployment.get("cluster_regions"), dict)
        or not all(
            isinstance(key, str) and key and isinstance(region, str) and region
            for key, region in deployment["cluster_regions"].items()
        )
    ):
        raise ValueError(
            f"{TEAM_CONTEXT_DIR / 'deployment.json'} requires harness_repository "
            "and cluster_regions."
        )
    projects = read_profile_json("launchdarkly_projects.json")
    if not projects or not all(
        isinstance(key, str)
        and key.strip()
        and isinstance(value, str)
        and value.strip()
        for key, value in projects.items()
    ):
        raise ValueError(
            f"{TEAM_CONTEXT_DIR / 'launchdarkly_projects.json'} must map nonempty "
            "project keys to nonempty descriptions."
        )
    repositories = read_profile_json("repositories.json")
    if (
        not isinstance(repositories.get("roles"), dict)
        or not all(
            isinstance(role, str)
            and isinstance(repos, list)
            and all(isinstance(repo, str) and repo for repo in repos)
            for role, repos in repositories["roles"].items()
        )
        or not all(
            isinstance(repositories.get(key), list)
            and all(isinstance(repo, str) and repo for repo in repositories[key])
            for key in ("shared", "references", "refresh")
        )
    ):
        raise ValueError(
            f"{TEAM_CONTEXT_DIR / 'repositories.json'} requires roles, shared, "
            "references, and refresh entries."
        )
    if set(repositories["roles"]) != profile_roles:
        missing_roles = sorted(profile_roles - set(repositories["roles"]))
        unexpected_roles = sorted(set(repositories["roles"]) - profile_roles)
        raise ValueError(
            f"{TEAM_CONTEXT_DIR / 'repositories.json'} must explicitly configure "
            f"all agent roles; missing={missing_roles}, unexpected={unexpected_roles}. "
            "Use an empty list for a role with no preferred repositories."
        )
    context_readers = {
        "read_auth_context": "auth",
        "read_coralogix_context": "coralogix",
        "read_gql_context": "gql",
        "read_layout_context": "layout",
        "read_pcomp_context": "pcomp",
        "read_discovery_binder_context": "discovery_binders",
    }
    for document in TEAM_CONTEXT_DIR.rglob("*.md"):
        content = document.read_text(encoding="utf-8")
        for tool_name, area in context_readers.items():
            if (
                tool_name in content
                and not (TEAM_CONTEXT_DIR / area / "reference.json").is_file()
            ):
                raise ValueError(
                    f"{document} references {tool_name}, but the team profile "
                    f"does not configure {area}/reference.json."
                )


def framework_guidance(role: str) -> str:
    """Read shared workflow guidance, allowing a team to extend/override a role file."""
    team_file = TEAM_CONTEXT_DIR / "guidance" / f"{role}.md"
    framework_file = Path(__file__).with_name("guidance") / f"{role}.md"
    path = team_file if team_file.is_file() else framework_file
    content = path.read_text(encoding="utf-8")
    if not content.strip():
        raise ValueError(f"Agent workflow guidance is empty: {path}")
    return content


DEPLOYMENT = read_profile_json("deployment.json")
REPOSITORIES = read_profile_json("repositories.json")


def role_guidance(role: str) -> str:
    context = (TEAM_CONTEXT_DIR / f"{role}.md").read_text(encoding="utf-8")
    if role == "core":
        wrapper = (TEAM_CONTEXT_DIR / "core_role.md").read_text(encoding="utf-8")
        return wrapper.replace("{{architecture}}", context)
    if role in {"deployment", "atlassian", "coralogix", "launchdarkly"}:
        workflow = framework_guidance(role)
        context = "\n\n".join((workflow, context))
    if role == "deployment":
        topology_path = TEAM_CONTEXT_DIR / "coralogix" / "topology.md"
        if topology_path.is_file():
            topology = topology_path.read_text(encoding="utf-8")
            return "\n\n".join((context, topology))
    return context
