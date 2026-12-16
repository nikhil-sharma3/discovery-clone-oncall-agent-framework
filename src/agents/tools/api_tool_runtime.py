import json
import logging
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any

import requests
from pydantic import BaseModel, Field, create_model

from src.agents.tools.helpers import fmt
from src.agents.tools.tool_def import ToolDef
from src.agents.team_config import team_config_value
from src.agents.tools.secret_scratchpad import redact_text_secrets
from src.services.metrics import track_api_call
from src.settings import setting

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
        headers: dict[str, str] | None = None,
        include_response_metadata: bool = False,
    ) -> Any:
        return self._request(
            "GET",
            path,
            params,
            response_type,
            timeout=timeout,
            headers=headers,
            include_response_metadata=include_response_metadata,
        )

    def post(
        self,
        path: str,
        params: dict[str, Any],
        response_type: str,
        *,
        json_body: Any,
        timeout: int | None = None,
        headers: dict[str, str] | None = None,
        include_response_metadata: bool = False,
    ) -> Any:
        return self._request(
            "POST",
            path,
            params,
            response_type,
            json_body=json_body,
            timeout=timeout,
            headers=headers,
            include_response_metadata=include_response_metadata,
        )

    def _request(
        self,
        method: str,
        path: str,
        params: dict[str, Any],
        response_type: str,
        *,
        json_body: Any = None,
        timeout: int | None = None,
        headers: dict[str, str] | None = None,
        include_response_metadata: bool = False,
    ) -> Any:
        request_headers = {**self.headers, **(headers or {})}
        if response_type == "text":
            request_headers = {
                key: value for key, value in request_headers.items() if key != "Accept"
            }

        response = requests.request(
            method,
            f"{self.base_url}{path}",
            headers=request_headers,
            params={
                key: value for key, value in params.items() if value not in (None, "")
            },
            auth=self.auth,
            json=json_body,
            timeout=timeout if timeout is not None else _TIMEOUT_SECONDS,
            allow_redirects=False,
            verify=setting("REQUESTS_CA_BUNDLE") or True,
        )
        response.raise_for_status()
        if not 200 <= response.status_code < 300:
            raise requests.HTTPError(
                f"Unexpected HTTP status {response.status_code}", response=response
            )
        if response_type == "text":
            result = response.text
        else:
            content_type = response.headers.get("Content-Type", "")
            if "application/json" not in content_type:
                raise ValueError(
                    f"Expected JSON response but got Content-Type: {content_type}"
                )
            try:
                result = response.json()
            except requests.exceptions.JSONDecodeError as error:
                raise ValueError(
                    f"Failed to parse JSON response. Content: {response.text[:500]}"
                ) from error

        if not include_response_metadata:
            return result
        relevant_headers = {
            "content-type",
            "date",
            "etag",
            "last-modified",
            "age",
            "server",
            "via",
            "x-hs-layout-cache-status",
            "x-hs-request-id",
        }
        return {
            "http": {
                "status": response.status_code,
                "headers": {
                    key.lower(): value
                    for key, value in response.headers.items()
                    if key.lower() in relevant_headers
                },
            },
            "body": result,
        }


def build_api_tool(  # noqa: C901 - builds request lifecycle and user-facing error handling
    definition: dict[str, Any],
    env_values: dict[str, Any],
    clients: dict[str, ApiClient],
) -> ToolDef:
    name = definition["name"]
    params = definition.get("params", {})
    request_headers = definition.get("request_headers", {})
    client_spec = definition.get("client", {})
    environment_url_map = client_spec.get("base_url_config_by_environment")
    team_environment_url_map = client_spec.get("base_url_team_config_by_environment")
    environment_url_map = team_environment_url_map or environment_url_map
    input_params = dict(params)
    if environment_url_map:
        environment_param = client_spec.get("environment_param", "environment")
        input_params.setdefault(
            environment_param,
            {
                "type": "string",
                "required": True,
                "description": "Environment to query: "
                + ", ".join(environment_url_map),
            },
        )
    for parameter_name in request_headers.values():
        if parameter_name not in input_params:
            input_params[parameter_name] = {"type": "string", "required": False}
    client = (
        None if environment_url_map else _get_client(definition, env_values, clients)
    )
    response_type = definition.get("response_type", "json")
    method = str(definition.get("method", "GET")).upper()
    if method not in {"GET", "POST"}:
        raise ValueError(f"Unsupported API method '{method}' for {name}")
    include_response_metadata = bool(
        definition.get("include_response_metadata")
        or client_spec.get("include_response_metadata")
    )
    timeout_seconds = int(
        definition.get("timeout_seconds")
        or _DEFAULT_TIMEOUT_OVERRIDES.get(name)
        or _TIMEOUT_SECONDS
    )

    def call(**kwargs: Any) -> str:
        request_client = client
        if environment_url_map:
            environment_param = client_spec.get("environment_param", "environment")
            environment = str(kwargs.get(environment_param, "")).strip().lower()
            base_url_key = environment_url_map.get(environment)
            if not base_url_key:
                valid = ", ".join(environment_url_map)
                return (
                    f"Error: invalid value '{environment}' for '{environment_param}'. "
                    f"Valid values: {valid}"
                )
            selected_definition = dict(definition)
            selected_definition["client"] = {
                key: value
                for key, value in client_spec.items()
                if key
                not in {
                    "base_url_config_by_environment",
                    "base_url_team_config_by_environment",
                    "environment_param",
                    "team_config",
                }
            }
            if team_environment_url_map:
                team = str(client_spec.get("team_config", "")).strip()
                base_url = team_config_value(team, str(base_url_key)) if team else ""
                selected_definition["client"]["base_url"] = base_url
            else:
                selected_definition["client"]["base_url_config"] = base_url_key
            request_client = _get_client(selected_definition, env_values, clients)

        if not request_client or not request_client.base_url:
            missing = (
                (
                    f"{client_spec.get('team_config')}:{base_url_key}"
                    if team_environment_url_map
                    else base_url_key
                )
                if environment_url_map
                else definition.get("client", {}).get("base_url_config")
                or "<no base_url_config in yaml>"
            )
            logger.warning("Tool %s has no base URL (missing %s)", name, missing)
            return (
                f"Error: {name} service is not configured (missing setting {missing})."
            )

        values = _apply_time_defaults(kwargs, params)
        endpoint, error = _resolve_endpoint(definition, values)
        if error:
            return error
        query = _build_query(definition.get("query_params", {}), values)
        json_body = _build_json_body(definition.get("json_body"), values)
        headers = {
            header_name: str(values[param_name])
            for header_name, param_name in request_headers.items()
            if values.get(param_name) not in (None, "")
        }

        started = time.monotonic()
        try:
            if method == "GET":
                result = request_client.get(
                    endpoint,
                    query,
                    response_type,
                    timeout=timeout_seconds,
                    headers=headers,
                    include_response_metadata=include_response_metadata,
                )
            else:
                result = request_client.post(
                    endpoint,
                    query,
                    response_type,
                    json_body=json_body,
                    timeout=timeout_seconds,
                    headers=headers,
                    include_response_metadata=include_response_metadata,
                )
        except requests.Timeout:
            track_api_call(name, "failure", time.monotonic() - started)
            return f"Error: {name} timed out (configured bound: {timeout_seconds}s)"
        except requests.HTTPError as error:
            track_api_call(name, "failure", time.monotonic() - started)
            detail = redact_text_secrets(
                _http_error_detail(error), None, prefix=f"tool.{name}.error"
            )
            logger.warning("Tool %s failed: %s", name, detail)
            return f"Error: {name} {detail}"
        except Exception as error:
            track_api_call(name, "failure", time.monotonic() - started)
            safe_error = redact_text_secrets(
                str(error), None, prefix=f"tool.{name}.error"
            )
            logger.warning("Tool %s failed: %s", name, safe_error)
            return f"Error: {safe_error}"

        track_api_call(name, "success", time.monotonic() - started)
        try:
            response_fields = definition.get("response_fields", [])
            http_metadata = None
            if include_response_metadata:
                http_metadata = result.get("http", {})
                result = result.get("body")
            safe_result = _filter_response_fields(result, response_fields)
            if include_response_metadata:
                return fmt({"http": http_metadata, "body": safe_result})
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
        args_schema=_build_input_model(name, input_params),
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
        base_url = env_values.get(base_url_key) or setting(base_url_key, "")

    headers = {
        key: resolved
        for key, value in client_spec.get("headers", {}).items()
        if (resolved := _resolve_env_ref(value, env_values)) not in (None, "")
    }
    auth = None
    if client_spec.get("auth") == "basic":
        username_key = client_spec.get("auth_username_config", "")
        username = env_values.get(username_key) or setting(username_key, "")
        auth = (str(username), "")

    client = ApiClient(str(base_url), headers, auth)
    clients[cache_key] = client
    return client


def _resolve_env_ref(value: Any, env_values: dict[str, Any]) -> Any:
    if not isinstance(value, str):
        return value

    def env_value(match: re.Match[str]) -> str:
        key = match.group(1)
        resolved = env_values.get(key) or setting(key, "")
        return str(resolved) if resolved else ""

    resolved = _ENV_REF.sub(env_value, value)
    if resolved == "" and _ENV_REF.fullmatch(value):
        return None
    return resolved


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
            return (
                _ENDPOINT_REF.sub(
                    lambda match: str(values.get(match.group(1), match.group(0))),
                    endpoint,
                ),
                None,
            )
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
        value = (
            source["literal"]
            if isinstance(source, dict) and set(source) == {"literal"}
            else values.get(source)
            if isinstance(source, str)
            else source
        )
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


def _build_json_body(template: Any, values: dict[str, Any]) -> Any:
    """Resolve a declarative JSON body without accepting caller-defined shapes."""
    if template is None:
        return None
    if isinstance(template, dict):
        if set(template) == {"from_param"}:
            return values.get(str(template["from_param"]))
        return {key: _build_json_body(value, values) for key, value in template.items()}
    if isinstance(template, list):
        return [_build_json_body(value, values) for value in template]
    return template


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
