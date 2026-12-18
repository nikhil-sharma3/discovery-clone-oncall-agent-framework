"""Bounded, read-only LaunchDarkly project/flag/segment views."""

from __future__ import annotations

import json
from typing import Literal, get_args

from pydantic import BaseModel, Field

from src.agents.agent_context import AgentRole
from src.agents.launchdarkly_projects import (
    SERVICE_PROJECTS,
    LaunchDarklyProject,
)
from src.agents.tools.tool_def import ToolDef
from src.integrations.launchdarkly_read_client import ReadOnlyLaunchDarklyClient

_REDACT_FIELDS = {
    "authorization",
    "password",
    "secret",
    "clientsecret",
    "servicesecret",
    "accesstoken",
    "refreshtoken",
    "apikey",
    "sdkkey",
    "mobilekey",
    "privatekey",
}


class Page(BaseModel):
    limit: int = Field(default=20, ge=1, le=50)
    offset: int = Field(default=0, ge=0)


class Environments(Page):
    project: LaunchDarklyProject


class Flags(Environments):
    query: str = Field(
        default="",
        max_length=200,
        description="Literal flag name/key substring. Use code-derived keys when known.",
    )
    environment: str = Field(
        default="",
        description="Exact LD environment key; discover it instead of assuming cluster names match.",
    )


class Flag(BaseModel):
    project: LaunchDarklyProject
    flag_key: str
    environment: str
    section: Literal["targeting", "variations", "summary"] = "targeting"
    path: str = Field(
        default="",
        max_length=1000,
        description=(
            "Optional JSON Pointer inside the selected "
            "section, e.g. /rules/0 or "
            "/0/value/config_key. Select small subtrees "
            "for large JSON flags."
        ),
    )
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=20, ge=1, le=50)


class Segment(BaseModel):
    project: LaunchDarklyProject
    environment: str
    segment_key: str
    path: str = Field(default="", max_length=1000)
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=20, ge=1, le=50)


def _pointer(data, path: str):
    if not path:
        return data
    if not path.startswith("/"):
        raise ValueError("path must be a JSON Pointer starting with /, or empty.")
    current = data
    for part in path[1:].split("/"):
        part = part.replace("~1", "/").replace("~0", "~")
        if part.lower().replace("_", "").replace("-", "") in _REDACT_FIELDS:
            raise ValueError("Credential fields are not exposed by this tool.")
        try:
            if isinstance(current, list):
                if not part.isdecimal():
                    raise ValueError
                current = current[int(part)]
            else:
                current = current[part]
        except (ValueError, TypeError, KeyError, IndexError):
            raise ValueError(
                "Requested JSON Pointer does not exist in this section."
            ) from None
    return current


def _bounded(data, *, offset: int = 0, limit: int = 20) -> dict:  # noqa: C901
    omitted = []
    total = len(data) if isinstance(data, list) else None
    if isinstance(data, list):
        data = data[offset : offset + limit]

    def walk(value, path="", depth=0):
        if depth > 15:
            omitted.append({"path": path, "reason": "depth"})
            return "[Select this subtree with path]"
        if isinstance(value, dict):
            if len(value) > 50:
                omitted.append({"path": path, "total_keys": len(value)})
            result = {}
            for key, item in list(value.items())[:50]:
                child = path + "/" + str(key).replace("~", "~0").replace("/", "~1")
                if str(key).lower().replace("_", "").replace("-", "") in _REDACT_FIELDS:
                    result[key] = "[credential redacted]"
                else:
                    result[key] = walk(item, child, depth + 1)
            return result
        if isinstance(value, list):
            if len(value) > limit:
                omitted.append({"path": path, "total_items": len(value)})
            return [
                walk(item, path + f"/{i + (offset if depth == 0 else 0)}", depth + 1)
                for i, item in enumerate(value[:limit])
            ]
        if isinstance(value, str) and len(value) > 2000:
            omitted.append({"path": path, "characters": len(value)})
            return (
                "[Large string omitted; select a smaller config subtree where possible]"
            )
        return value

    result = {"data": walk(data), "omitted": omitted[:30]}
    if total is not None:
        result.update(
            total_items=total,
            offset=offset,
            next_offset=offset + limit if offset + limit < total else None,
        )
    if len(json.dumps(result, default=str)) > 18000:
        return {
            "data": None,
            "omitted": [
                {
                    "reason": (
                        "Selected data exceeds output budget; use "
                        "path to select a specific rule, clause or "
                        "variation/config field."
                    )
                }
            ],
        }
    return result


def _selection_hint(flag: dict, environment: str) -> dict:
    """Resolve context-independent cases; let the agent reason about other rules."""
    targeting = flag.get("environments", {}).get(environment)
    if not isinstance(targeting, dict) or type(targeting.get("on")) is not bool:
        return {
            "status": "needs_targeting",
            "reason": "Environment on/off state is missing.",
        }
    if targeting["on"] is False:
        index, reason = targeting.get("offVariation"), "OFF"
    else:
        fields = ("prerequisites", "targets", "contextTargets", "rules")
        if any(not isinstance(targeting.get(key), list) for key in fields):
            return {
                "status": "needs_targeting",
                "reason": "Full prerequisite/target/rule lists are needed before concluding fallthrough.",
            }
        if any(targeting[key] for key in fields):
            return {
                "status": "infer_from_context",
                "reason": (
                    "Apply prerequisites, individual targets and "
                    "ordered rules using the known evaluation "
                    "context. State only missing attributes that "
                    "could change the selected variation; "
                    "selection may still be obvious."
                ),
            }
        fallthrough = targeting.get("fallthrough", {})
        if not isinstance(fallthrough, dict) or fallthrough.get("rollout"):
            return {
                "status": "infer_from_context",
                "reason": "Inspect fallthrough rollout; do not guess an unknown percentage bucket.",
            }
        index, reason = fallthrough.get("variation"), "FALLTHROUGH"
    variations = flag.get("variations", [])
    if (
        type(index) is not int
        or not isinstance(variations, list)
        or not 0 <= index < len(variations)
        or not isinstance(variations[index], dict)
        or "value" not in variations[index]
    ):
        return {
            "status": "needs_value",
            "reason": (
                "Selected variation index/value is missing or invalid; check caller fallback rather than inventing a value."
            ),
        }
    value = _bounded(variations[index]["value"])
    return {
        "status": "determined",
        "reason": reason,
        "variation_index": index,
        "variation_name": variations[index].get("name"),
        "value": value["data"],
        "omitted": value["omitted"],
        "value_path": f"/{index}/value",
        "applies_to": "All valid evaluation contexts using this flag configuration.",
    }


def create_launchdarkly_tools(client: ReadOnlyLaunchDarklyClient) -> list[ToolDef]:  # noqa: C901
    def present(read, data, limit=20, **kwargs):
        view = _bounded(data, limit=limit)
        return json.dumps(
            {
                "source": "LaunchDarkly REST API (GET only)",
                "url": read.url,
                "fetched_at": read.fetched_at,
                "cache_ttl_seconds": 60,
                "scope": "Live LaunchDarkly API data read at fetched_at.",
                **kwargs,
                "data": view["data"],
                "omitted": view["omitted"],
            },
            ensure_ascii=False,
        )

    def listing(read, fields, limit, offset):
        items = [
            {k: item[k] for k in fields if k in item}
            for item in read.data.get("items", [])
        ]
        total = read.data.get("totalCount")
        more = bool(read.data.get("_links", {}).get("next")) or (
            isinstance(total, int) and offset + len(items) < total
        )
        return present(
            read,
            items,
            limit=limit,
            total_count=total,
            offset=offset,
            next_offset=offset + limit if more else None,
        )

    def list_projects(limit=20, offset=0):
        projects = [
            {"key": key, "service": service}
            for key, service in SERVICE_PROJECTS.items()
        ]
        return json.dumps(
            {
                "source": "Owner-approved service project registry (local configuration)",
                "scope": "Allowed projects only; this listing does not verify live access or environment keys.",
                "total_count": len(projects),
                "offset": offset,
                "next_offset": offset + limit
                if offset + limit < len(projects)
                else None,
                "data": projects[offset : offset + limit],
            }
        )

    def list_environments(project, limit=20, offset=0):
        # Raw environment resources contain SDK/API/mobile keys. Never return them.
        return listing(
            client.list_environments(project, limit, offset),
            ("key", "name", "color", "critical"),
            limit,
            offset,
        )

    def list_flags(project, query="", environment="", limit=20, offset=0):
        return listing(
            client.list_flags(project, query, environment, limit, offset),
            ("key", "name", "kind", "description", "tags", "archived"),
            limit,
            offset,
        )

    def get_flag(
        project, flag_key, environment, section="targeting", path="", offset=0, limit=20
    ):
        read = client.get_flag(project, flag_key, environment)
        flag = read.data
        if section == "targeting":
            environments = flag.get("environments", {})
            if environment not in environments:
                raise ValueError(
                    "The requested environment configuration was not returned; discover exact environment keys."
                )
            selected = environments[environment]
        elif section == "variations":
            selected = flag.get("variations", [])
        else:
            selected = {
                k: flag[k]
                for k in (
                    "key",
                    "name",
                    "kind",
                    "description",
                    "tags",
                    "archived",
                    "_version",
                    "defaults",
                    "clientSideAvailability",
                )
                if k in flag
            }
        view = _bounded(_pointer(selected, path), offset=offset, limit=limit)
        return json.dumps(
            {
                "source": "LaunchDarkly REST API (GET only)",
                "url": read.url,
                "fetched_at": read.fetched_at,
                "cache_ttl_seconds": 60,
                "project": project,
                "flag_key": flag_key,
                "environment": environment,
                "section": section,
                "path": path,
                "flag_version": flag.get("_version"),
                "scope": (
                    "Live LD configuration at fetched_at. Infer "
                    "selection from targeting; application "
                    "consumption is a separate question."
                ),
                "selection": _selection_hint(flag, environment),
                **view,
            },
            ensure_ascii=False,
        )

    def get_segment(project, environment, segment_key, path="", offset=0, limit=20):
        read = client.get_segment(project, environment, segment_key)
        selected = {
            k: v
            for k, v in read.data.items()
            if k
            in {
                "key",
                "name",
                "description",
                "rules",
                "included",
                "excluded",
                "includedContexts",
                "excludedContexts",
                "version",
                "unbounded",
                "unboundedContextKind",
                "_unboundedMetadata",
            }
        }
        return json.dumps(
            {
                "source": "LaunchDarkly REST API (GET only)",
                "url": read.url,
                "fetched_at": read.fetched_at,
                "cache_ttl_seconds": 60,
                "scope": (
                    "Big/synced segment membership may require "
                    "additional evidence; do not infer membership "
                    "from omitted lists."
                ),
                **_bounded(_pointer(selected, path), offset=offset, limit=limit),
            },
            ensure_ascii=False,
        )

    specs = [
        (
            "ld_list_projects",
            (
                "List only owner-approved service project "
                "keys/mappings from local configuration. No "
                "organization-wide catalog call or live "
                "access verification. Use these exact keys; "
                "do not rediscover or substitute similarly "
                "named projects."
            ),
            Page,
            list_projects,
        ),
        (
            "ld_list_environments",
            "Discover exact environment keys for an LD project. SDK/API/mobile keys are excluded.",
            Environments,
            list_environments,
        ),
        (
            "ld_list_flags",
            "Search flags by name/key and page through compact metadata; use ld_get_flag for rules or values.",
            Flags,
            list_flags,
        ),
        (
            "ld_get_flag",
            (
                "Read live flag targeting/values. Returns the "
                "selected variation and value for unambiguous "
                "OFF/fixed-fallthrough cases in the same "
                "read. Otherwise infer selection from known "
                "context and ordered targeting, following "
                "prerequisites/segments. Use JSON Pointer "
                "paths for omitted values. Does not mutate "
                "flags or observe application SDK adoption."
            ),
            Flag,
            get_flag,
        ),
        (
            "ld_get_segment",
            (
                "Read a segment's rules and bounded "
                "include/exclude lists for an exact LD "
                "project/environment. Does not modify "
                "membership."
            ),
            Segment,
            get_segment,
        ),
    ]

    def safe(fn):
        def invoke(**kwargs):
            if "project" in kwargs and kwargs["project"] not in SERVICE_PROJECTS:
                return "Error: project is outside the owner-approved service mapping. Use ld_list_projects for the allowed keys."  # noqa: E501
            try:
                return fn(**kwargs)
            except ValueError as error:
                return f"Error: {error}"

        return invoke

    return [
        ToolDef(
            name=name,
            description=description,
            args_schema=schema,
            func=safe(fn),
            agent_roles=list(get_args(AgentRole)),
        )
        for name, description, schema, fn in specs
    ]
