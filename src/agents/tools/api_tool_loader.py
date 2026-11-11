import logging
import os
from pathlib import Path
from typing import Any

import yaml

from src.agents.tools.api_tool_runtime import ApiClient, build_api_tool
from src.agents.tools.tool_def import ToolDef

logger = logging.getLogger(__name__)

_CONFIG_DIR = Path(__file__).resolve().parents[3] / "tools" / "config"
_TOOLS_FILE = _CONFIG_DIR / "api_tools.yaml"


def _read_yaml(path: Path) -> dict[str, Any]:
    if not path.exists():
        logger.warning("API tool config not found: %s", path)
        return {}
    with path.open() as stream:
        return yaml.safe_load(stream) or {}


def load_api_tools(agent_role: str | None = None) -> list[ToolDef]:
    spec = _read_yaml(_TOOLS_FILE)
    if spec.get("version") != 1:
        logger.warning("Invalid or missing api_tools.yaml version")
        return []

    environment = os.getenv("ENVIRONMENT", "preprod").lower()
    env_values = _read_yaml(_CONFIG_DIR / f"env_config.{environment}.yaml")
    # A local profile may override a reviewed environment default. This is
    # necessary for pre-prod service DNS variants while preserving the static
    # YAML as the safe fallback when no override is supplied.
    env_values = {key: os.environ.get(key, value) for key, value in env_values.items()}
    clients: dict[str, ApiClient] = {}
    tools: list[ToolDef] = []

    for definition in spec.get("tools", []):
        agent_roles = {
            str(value).strip().lower()
            for value in definition.get("agent_roles", [])
            if str(value).strip()
        }
        if agent_role and agent_role.lower() not in agent_roles:
            continue
        try:
            tools.append(build_api_tool(definition, env_values, clients))
        except Exception as error:
            logger.error(
                "Failed to build tool '%s': %s",
                definition.get("name", "?"),
                error,
            )

    logger.info("Loaded %d API tools from YAML for %s", len(tools), environment)
    return tools
