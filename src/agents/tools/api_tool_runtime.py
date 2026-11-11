import json
import logging
import os
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any

import requests
from pydantic import BaseModel, Field, create_model

from src.agents.tools.helpers import fmt
from src.agents.tools.tool_def import ToolDef
from src.services.metrics import track_api_call

logger = logging.getLogger(__name__)

_TIMEOUT_SECONDS = 60
_DEFAULT_TIMEOUT_OVERRIDES: dict[str, int] = {}
_ENV_REF = re.compile(r"\{env\.([^}]+)\}")
_ENDPOINT_REF = re.compile(r"\{(\w+)\}")
_PYTHON_TYPES: dict[str, type] = {
    "string": str,
    "integer": int,
    "boolean": bool,
    "array": list,
    "object": dict,
}


class ApiClient:
    def __init__(
        self,
        base_url: str,
        headers: dict[str, Any] | None = None,
        auth: tuple[str, str] | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.headers = headers or {}
        self.auth = auth

    def get(
        self,
        path: str,
        params: dict[str, Any],
        response_type: str,
        timeout: int | None = None,
    ) -> Any:
        headers = self.headers
        if response_type == "text":
            headers = {key: value for key, value in headers.items() if key != "Accept"}

        response = requests.get(
            f"{self.base_url}{path}",
            headers=headers,
            params={
                key: value for key, value in params.items() if value not in (None, "")
            },
            auth=self.auth,
            timeout=timeout if timeout is not None else _TIMEOUT_SECONDS,
            allow_redirects=False,
        )
        response.raise_for_status()
        if not 200 <= response.status_code < 300:
            raise requests.HTTPError(
                f"Unexpected HTTP status {response.status_code}", response=response
            )
        if response_type == "text":
            return response.text
        content_type = response.headers.get("Content-Type", "")
        if "application/json" not in content_type:
            raise ValueError(
                f"Expected JSON response but got Content-Type: {content_type}"
            )
        try:
            return response.json()
        except requests.exceptions.JSONDecodeError as error:
            raise ValueError(
                f"Failed to parse JSON response. Content: {response.text[:500]}"
            ) from error


def build_api_tool(
    definition: dict[str, Any],
    env_values: dict[str, Any],
    clients: dict[str, ApiClient],
) -> ToolDef:
    name = definition["name"]
    params = definition.get("params", {})
    client = _get_client(definition, env_values, clients)
    response_type = definition.get("response_type", "json")
    timeout_seconds = int(
        definition.get("timeout_seconds")
        or _DEFAULT_TIMEOUT_OVERRIDES.get(name)
        or _TIMEOUT_SECONDS
    )

    def call(**kwargs: Any) -> str:
        if not client.base_url:
            missing = (
                definition.get("client", {}).get("base_url_config")
                or "<no base_url_config in yaml>"
            )
            logger.warning("Tool %s has no base URL (missing %s)", name, missing)
            return (
                f"Error: {name} service is not configured (missing env var {missing}). "
                "Add the env var to env.sh or set ENVIRONMENT=preprod/prod "
                "to use the deployed service."
            )

        values = _apply_time_defaults(kwargs, params)
        endpoint, error = _resolve_endpoint(definition, values)
        if error:
            return error
        query = _build_query(definition.get("query_params", {}), values)

        started = time.monotonic()
        try:
            result = client.get(endpoint, query, response_type, timeout=timeout_seconds)
        except requests.Timeout:
            track_api_call(name, "failure", time.monotonic() - started)
            return f"Error: {name} timed out (configured bound: {timeout_seconds}s)"
        except requests.HTTPError as error:
            track_api_call(name, "failure", time.monotonic() - started)
            detail = _http_error_detail(error)
            logger.warning("Tool %s failed: %s", name, detail)
            return f"Error: {name} {detail}"
        except Exception as error:
            track_api_call(name, "failure", time.monotonic() - started)
            logger.warning("Tool %s failed: %s", name, error)
            return f"Error: {error}"

        track_api_call(name, "success", time.monotonic() - started)
        try:
            response_fields = definition.get("response_fields", [])
            safe_result = _filter_response_fields(result, response_fields)
            return safe_result if response_type == "text" else fmt(safe_result)
        except Exception as error:
            logger.warning(
                "Tool %s failed while formatting its response: %s", name, error
            )
            return f"Error: {error}"

    return ToolDef(
        name=name,
        description=definition["description"],
        func=call,
        args_schema=_build_input_model(name, params),
        agent_roles=[
            str(value).strip().lower()
            for value in definition.get("agent_roles", [])
            if str(value).strip()
        ],
        authorizes_returned_urls=True,
    )


def _filter_response_fields(result: Any, fields: list[str]) -> Any:
    """Allowlist API response fields, including explicitly requested nested fields."""
    if not fields:
        return result
    tree: dict[str, Any] = {}
    for field in fields:
        parts = [part for part in str(field).split(".") if part]
        cursor = tree
        for part in parts:
            cursor = cursor.setdefault(part, {})
        cursor["__leaf__"] = True
    return _filter_response_tree(result, tree)


def _filter_response_tree(value: Any, tree: dict[str, Any]) -> Any:
    if isinstance(value, list):
        return [_filter_response_tree(item, tree) for item in value]
    if not isinstance(value, dict):
        return value
    filtered: dict[str, Any] = {}
    for key, subtree in tree.items():
        if key == "__leaf__" or key not in value:
            continue
        child = value[key]
        if subtree.get("__leaf__"):
            filtered[key] = child
        else:
            filtered[key] = _filter_response_tree(child, subtree)
    return filtered


def _http_error_detail(error: requests.HTTPError) -> str:
    """Return bounded, useful API error detail without exposing whole payloads."""
    response = error.response
    if response is None:
        return str(error)
    status = response.status_code
    try:
        body = response.json()
    except ValueError:
        body = None
    if isinstance(body, dict):
        code = str(body.get("errorCode") or body.get("code") or "").strip()
        message = str(body.get("message") or body.get("error") or "").strip()
        if code or message:
            rendered = ": ".join(value for value in (code, message[:300]) if value)
            return f"HTTP {status} ({rendered})"
    return f"HTTP {status}"


def _get_client(
    definition: dict[str, Any],
    env_values: dict[str, Any],
    clients: dict[str, ApiClient],
) -> ApiClient:
    client_spec = definition.get("client", {})
    cache_key = json.dumps(client_spec, sort_keys=True, default=str)
    if cache_key in clients:
        return clients[cache_key]

    base_url = client_spec.get("base_url", "")
    base_url_key = client_spec.get("base_url_config", "")
    if not base_url and base_url_key:
        base_url = env_values.get(base_url_key) or os.getenv(base_url_key, "")

    headers = {
        key: _resolve_env_ref(value, env_values)
        for key, value in client_spec.get("headers", {}).items()
    }
    auth = None
    if client_spec.get("auth") == "basic":
        username_key = client_spec.get("auth_username_config", "")
        username = env_values.get(username_key) or os.getenv(username_key, "")
        auth = (str(username), "")

    client = ApiClient(str(base_url), headers, auth)
    clients[cache_key] = client
    return client


def _resolve_env_ref(value: Any, env_values: dict[str, Any]) -> Any:
    if not isinstance(value, str):
        return value

    def env_value(match: re.Match[str]) -> str:
        key = match.group(1)
        return str(env_values.get(key) or os.getenv(key, match.group(0)))

    return _ENV_REF.sub(env_value, value)


def _build_input_model(name: str, params: dict[str, Any]) -> type[BaseModel]:
    fields: dict[str, Any] = {}
    for param_name, definition in params.items():
        value_type = _PYTHON_TYPES.get(definition.get("type", "string"), str)
        description = definition.get("description", "")
        if definition.get("required") and "default" not in definition:
            fields[param_name] = (value_type, Field(description=description))
        elif definition.get("default") is None:
            fields[param_name] = (
                value_type | None,
                Field(default=None, description=description),
            )
        else:
            fields[param_name] = (
                value_type,
                Field(default=definition.get("default"), description=description),
            )
    return create_model(f"{name}_input", **fields)


def _resolve_endpoint(
    definition: dict[str, Any], values: dict[str, Any]
) -> tuple[str, str | None]:
    endpoint_map = definition.get("endpoint_map")
    if endpoint_map:
        param = endpoint_map["param"]
        value = values.get(param)
        endpoint = endpoint_map["values"].get(value)
        if endpoint:
            return endpoint, None
        valid = ", ".join(endpoint_map["values"])
        return "", (
            f"Error: invalid value '{value}' for '{param}'. Valid values: {valid}"
        )

    endpoint = definition.get("endpoint", "")
    return (
        _ENDPOINT_REF.sub(
            lambda match: str(values.get(match.group(1), match.group(0))),
            endpoint,
        ),
        None,
    )


def _build_query(mapping: dict[str, Any], values: dict[str, Any]) -> dict[str, str]:
    query: dict[str, str] = {}
    for api_name, source in mapping.items():
        value = values.get(source) if isinstance(source, str) else source
        if value in (None, "", "null"):
            continue
        if isinstance(value, list):
            query[api_name] = json.dumps(value)
        elif isinstance(value, bool):
            query[api_name] = str(value).lower()
        elif isinstance(value, float) and value.is_integer():
            query[api_name] = str(int(value))
        else:
            query[api_name] = str(value).removesuffix("Z")
    return query


def _apply_time_defaults(
    values: dict[str, Any], params: dict[str, Any]
) -> dict[str, Any]:
    now = datetime.now(timezone.utc)
    result = dict(values)
    for name, definition in params.items():
        value = result.get(name)
        date_only = definition.get("time_format") == "date"
        time_default = definition.get("time_default")
        if not value and time_default:
            timestamp = now - timedelta(days=7) if time_default == "week_ago" else now
            pattern = "%Y-%m-%d" if date_only else "%Y-%m-%dT%H:%M:%S"
            result[name] = timestamp.strftime(pattern)
        elif date_only and isinstance(value, str):
            result[name] = value[:10]
    return result
