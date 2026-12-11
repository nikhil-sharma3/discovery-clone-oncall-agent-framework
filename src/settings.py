"""Non-secret YAML configuration and environment-only credentials."""

import os
import re
from functools import lru_cache
from pathlib import Path

import yaml

CONFIG_DIR = Path(__file__).resolve().parents[1] / "configs"
_HIVE_TOKENS = {
    f"HIVE_CDN_{name}" for name in ("PROD_SGP", "PROD_MENA", "DEV", "QA", "PP", "LOAD")
}


def is_secret(key: str) -> bool:
    return (
        key == "GITHUB_PAT"
        or key in _HIVE_TOKENS
        or key.endswith(
            ("_API_KEY", "_PASSWORD", "_TOKEN", "_SDK_KEY", "_SECRET", "_PRIVATE_KEY")
        )
    )


@lru_cache(maxsize=1)
def read_config() -> dict:
    values = {}
    path = CONFIG_DIR / "default.yaml"
    data = yaml.safe_load(path.read_text()) or {}
    if not isinstance(data, dict):
        raise ValueError(f"{path.name} must contain a setting-name mapping")
    for key, value in data.items():
        if not isinstance(key, str) or not re.fullmatch(r"[A-Z][A-Z0-9_]*", key):
            raise ValueError(f"Invalid setting name in {path.name}")
        if is_secret(key):
            raise ValueError(
                f"{key} is a credential; supply it through the environment, not {path.name}"
            )
        if isinstance(value, (dict, list)):
            raise ValueError(f"{key} must be a scalar configuration value")
        values[key] = value
    return values


def setting(key: str, default: str = "") -> str:
    value = os.environ.get(key) if is_secret(key) else read_config().get(key)
    if value is None or value == "":
        return default
    return str(value).lower() if isinstance(value, bool) else str(value)
