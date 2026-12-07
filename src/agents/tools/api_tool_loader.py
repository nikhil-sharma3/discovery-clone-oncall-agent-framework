import logging
import os
import re
from copy import deepcopy
from pathlib import Path
from typing import Any

import yaml

from src.agents.team_context import BUNDLED_CONTEXT_DIR, TEAM_CONTEXT_DIR
from src.agents.tools.api_tool_runtime import ApiClient, build_api_tool
from src.agents.tools.tool_def import ToolDef

logger = logging.getLogger(__name__)

_CONFIG_DIR = Path(__file__).resolve().parents[3] / "configs"
_TOOLS_FILE = (
    _CONFIG_DIR if TEAM_CONTEXT_DIR == BUNDLED_CONTEXT_DIR else TEAM_CONTEXT_DIR
) / "api_tools.yaml"
_ENV_REF = re.compile(r"\{env\.([^}]+)\}")


def _read_yaml(path: Path) -> dict[str, Any]:
    if not path.exists():
        logger.warning("API tool config not found: %s", path)
        return {}
    with path.open() as stream:
        return yaml.safe_load(stream) or {}


def load_api_tools(  # noqa: C901 - normalizes profiles, environments, and paired API variants
    agent_role: str | None = None,
) -> list[ToolDef]:
    spec = _read_yaml(_TOOLS_FILE)
    if spec.get("version") != 1:
        logger.warning("Invalid or missing api_tools.yaml version")
        return []

    client_profiles = spec.get("client_profiles", {})
    definitions: list[dict[str, Any]] = []
    for raw_definition in spec.get("tools", []):
        definition = deepcopy(raw_definition)
        direct_profile_name = definition.pop("client_profile", None)
        nginx_profile_name = definition.get("nginx_client_profile")
        if direct_profile_name:
            profile = client_profiles.get(direct_profile_name)
            if profile is None:
                logger.error("Unknown API client profile '%s'", direct_profile_name)
                continue
            definition["client"] = {
                **deepcopy(profile),
                **definition.get("client", {}),
            }
        definition["_nginx_client_profile"] = nginx_profile_name
        definitions.append(definition)

    clients: dict[str, ApiClient] = {}
    tools: list[ToolDef] = []
    runtime_keys: set[str] = set()
    for definition in definitions:
        client_specs = [definition.get("client", {})]
        nginx_profile_name = definition.get("_nginx_client_profile")
        if nginx_profile_name:
            nginx_profile = client_profiles.get(nginx_profile_name)
            if nginx_profile is None:
                logger.error("Unknown API client profile '%s'", nginx_profile_name)
            else:
                client_specs.append(nginx_profile)
        for client_spec in client_specs:
            runtime_keys.update(
                str(key)
                for key in [client_spec.get("base_url_config", "")]
                + list(client_spec.get("base_url_config_by_environment", {}).values())
                if key
            )
            runtime_keys.update(
                match.group(1)
                for value in client_spec.get("headers", {}).values()
                if isinstance(value, str)
                for match in _ENV_REF.finditer(value)
            )
    env_values = {key: os.environ[key] for key in runtime_keys if key in os.environ}

    for definition in definitions:
        agent_roles = {
            str(value).strip().lower()
            for value in definition.get("agent_roles", [])
            if str(value).strip()
        }
        if agent_role and agent_role.lower() not in agent_roles:
            continue
        try:
            nginx_profile_name = definition.pop("_nginx_client_profile", None)
            nginx_tool_name = definition.pop("nginx_tool_name", None)
            tools.append(build_api_tool(definition, env_values, clients))
            if nginx_tool_name:
                nginx_profile = client_profiles.get(nginx_profile_name)
                if nginx_profile is None:
                    logger.error(
                        "Tool %s names missing NGINX client profile '%s'",
                        definition.get("name", "?"),
                        nginx_profile_name,
                    )
                    continue
                nginx_definition = deepcopy(definition)
                nginx_definition["name"] = nginx_tool_name
                nginx_definition["client"] = deepcopy(nginx_profile)
                nginx_definition["description"] = (
                    definition["description"]
                    + " This variant reads through the Layout Service NGINX proxy/cache."
                )
                tools.append(build_api_tool(nginx_definition, env_values, clients))
        except Exception as error:
            logger.error(
                "Failed to build tool '%s': %s",
                definition.get("name", "?"),
                error,
            )

    logger.info("Loaded %d API tools from YAML", len(tools))
    return tools
