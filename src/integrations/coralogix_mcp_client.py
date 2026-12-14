"""Read-only, bounded Coralogix streamable-HTTP MCP client."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import threading
from datetime import datetime, timedelta, timezone
from typing import Any

from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

from src.agents.tools.secret_scratchpad import (
    redact_known_secrets,
    redact_sensitive_tree,
    redact_text_secrets,
    store_secret,
)
from src.config import CoralogixMcpConfig
from src.integrations.read_only_mcp_client import (
    _render_result,
    _resolve_linked_resources,
    is_read_only_tool_name,
)
from src.integrations.repository_diagnostics import repository_diagnostic
from src.llm.evidence_compaction import store_evidence
from src.llm.run_context import current_request_context
from src.services.metrics import call_mcp, mcp_connection

logger = logging.getLogger(__name__)

_MAX_HISTORICAL_WINDOW = timedelta(hours=24)
_MAX_HISTORICAL_LOOKBACK = timedelta(days=30)
_MAX_TRACE_WINDOW_PADDING = timedelta(hours=24)
_TRACE_ID_RE = re.compile(r"\b[a-fA-F0-9]{32}\b")
_CONCRETE_ERROR_RE = re.compile(
    r"data truncation|sql(?:state|exception| error)|constraint(?: violation)?|"
    r"caused by|stack ?trace|\bexception\b|\bfatal\b|\bpanic\b|"
    r"timed?\s*out|connection\s+refused|eof\b|proto:",
    re.IGNORECASE,
)
_DIAGNOSTIC_KEYWORD_RE = re.compile(
    r"\b(fail(?:ed|ure)?|error|exception|invalid|reject(?:ed|ion)?|timeout|timed out|"
    r"not found|missing|null|denied|unauthorized|forbidden|retry|dead.?letter|dlq|"
    r"validation|mismatch|truncation|unavailable|logout|expired|blocked)\b",
    re.IGNORECASE,
)
_ZERO_LOGS_TEXT_RE = re.compile(
    r"^\s*(?:no\s+(?:matching\s+)?(?:logs?|records?|results?|events?|entries|hits)"
    r"(?:\s+found)?[\s.!]*|found\s+0\s+(?:logs?|records?|results?|events?|entries|hits)[\s.!]*|"
    r"0\s+(?:logs?|records?|results?|events?|entries|hits)(?:\s+found)?[\s.!]*)\s*$",
    re.IGNORECASE,
)
_MAX_TRACE_EVIDENCE_RECORDS = 12
_MAX_TRACE_EVIDENCE_MESSAGE_CHARS = 1200
_MAX_SUMMARY_RECORDS = 12
_MAX_SUMMARY_CHARS = 8000
_MAX_METRIC_OUTPUT_CHARS = 16000
_MAX_METRIC_SERIES = 20
_MAX_METRIC_SAMPLES = 50
_MAX_PROMQL_POINTS = 5000
_PROMQL_STEP_RE = re.compile(r"^\d+(?:ms|s|m|h|d|w)$")
_MAX_SUMMARY_FIELDS = 40
_IMPORTANT_FIELD_RE = re.compile(
    r"(?:^|[_-])(?:id|ids|key|code|type|status|name|operation|route|endpoint|topic|"
    r"error|exception|reason|correlation|trace|request|transaction|reference|audit|"
    r"action|block|decision|cluster|namespace|pod|deployment|container|service|subsystem)(?:$|[_-])",
    re.IGNORECASE,
)
_SENSITIVE_FIELD_RE = re.compile(
    r"password|passwd|secret|token|authorization|cookie|email|phone|mobile|msisdn|"
    r"credential|private.?key|api[_-]?key|signature|\bsig\b|jwt|x-bf-vk",
    re.IGNORECASE,
)
_NON_SECRET_FIELD_RE = re.compile(
    r"(?i)^(?:"
    r"(?:next_?|prev_?|previous_?|continuation_?)?page_?token|"
    r"next_?token|"
    r"(?:is_?)?token_?(?:type|status|ttl|expir\w*|count|usage|budget|limit|rate|tenant|refreshed|valid)"
    r")$"
)
# Capture quoted values with spaces intact, or unquoted single-token values.
_FIELD_IN_TEXT_RE = re.compile(
    r"""["']?([A-Za-z][A-Za-z0-9_.-]{1,80})["']?\s*[:=]\s*"""
    r"""(?:"([^"\r\n]{1,200})"|'([^'\r\n]{1,200})'|([^\s,;\"'}\]\\]{1,160}))"""
)
_OPERATION_RE = re.compile(
    r"""\b(?:operation|endpoint|route|method|path|topic|event|action)\b\s*[:=]\s*"""
    r"""(?:"([^"\r\n]{1,160})"|'([^'\r\n]{1,160})'|([^\s,;\"']{1,160}))""",
    re.IGNORECASE,
)
_RECORD_ENVELOPE_KEYS = (
    "records",
    "results",
    "logs",
    "events",
    "hits",
    "items",
    "rows",
    "data",
)


def _request_state() -> dict[str, Any] | None:
    context = current_request_context.get(None)
    return context.request_state if context is not None else None


class CoralogixMcpClient:
    def __init__(self, config: CoralogixMcpConfig):
        self._config = config
        mcp_connection("coralogix_" + config.environment, False)
        self._session: ClientSession | None = None
        self._tool_name: str | None = None
        self._promql_instant_tool_name: str | None = None
        self._promql_range_tool_name: str | None = None
        self._discovered_read_tools: dict[str, Any] = {}
        self._loop = asyncio.new_event_loop()
        threading.Thread(
            target=self._loop.run_forever, daemon=True, name="coralogix-mcp"
        ).start()
        try:
            asyncio.run_coroutine_threadsafe(self._connect(), self._loop).result(
                timeout=30
            )
        except Exception as exc:  # noqa: BLE001 - surface bounded MCP connection failure
            logger.error("[coralogix_mcp] connection failed: %s", exc)

    @property
    def config(self) -> CoralogixMcpConfig:
        return self._config

    async def _connect(self) -> None:
        self._transport_cm = streamablehttp_client(
            self._config.base_url,
            headers={self._config.api_key_header: self._config.api_key},
        )
        read_stream, write_stream, _ = await self._transport_cm.__aenter__()
        self._session = ClientSession(read_stream, write_stream)
        await self._session.__aenter__()
        await self._session.initialize()
        available_tools = list((await self._session.list_tools()).tools)
        names = [tool.name for tool in available_tools]
        self._tool_name = _resolve_optional_tool_name(
            self._config.tool_name, names, self._config.environment
        )
        self._promql_instant_tool_name = _resolve_optional_tool_name(
            self._config.promql_instant_tool_name,
            names,
            self._config.environment,
        )
        self._promql_range_tool_name = _resolve_optional_tool_name(
            self._config.promql_range_tool_name,
            names,
            self._config.environment,
        )
        reserved_names = {
            self._tool_name,
            self._promql_instant_tool_name,
            self._promql_range_tool_name,
        }
        self._discovered_read_tools = {
            tool.name: tool
            for tool in available_tools
            if tool.name not in reserved_names
            and _matches_environment(tool.name, self._config.environment)
            and is_read_only_tool_name(
                tool.name,
                f"coralogix_{self._config.environment}",
                getattr(tool, "annotations", None),
            )
        }
        mcp_connection(
            "coralogix_" + self._config.environment,
            True,
            len(self._discovered_read_tools) + len(reserved_names - {None}),
        )
        logger.info(
            "[coralogix_%s_mcp] discovered read-only tool_count=%d",
            self._config.environment,
            len(self._discovered_read_tools),
        )

    @property
    def discovered_read_tools(self) -> dict[str, Any]:
        return dict(self._discovered_read_tools)

    def discovered_tool_name(self, remote_name: str) -> str:
        normalized = re.sub(r"[^a-zA-Z0-9_]+", "_", remote_name).strip("_").lower()
        for prefix in (
            f"coralogix_{self._config.environment}_",
            "coralogix_",
        ):
            if normalized.startswith(prefix):
                normalized = normalized[len(prefix) :]
        return f"coralogix_{self._config.environment}_{normalized}"[:64]

    def call_discovered_tool(self, remote_name: str, arguments: dict[str, Any]) -> str:
        if remote_name not in self._discovered_read_tools:
            return f"Error: Coralogix MCP tool {remote_name!r} is not an approved read-only tool"
        if not self._session:
            return "Error: Coralogix MCP is not connected"
        try:
            result = asyncio.run_coroutine_threadsafe(
                call_mcp(
                    self._session,
                    remote_name,
                    arguments,
                    provider="coralogix_" + self._config.environment,
                ),
                self._loop,
            ).result(timeout=60)
            if getattr(result, "isError", False):
                return f"Error: Coralogix MCP tool {remote_name!r} reported a failure"
            context = current_request_context.get(None)
            content_store = (
                context.request_state.setdefault("_mcp_content_outputs", {})
                if context is not None
                else None
            )
            result = asyncio.run_coroutine_threadsafe(
                _resolve_linked_resources(self._session, result), self._loop
            ).result(timeout=30)
            return _sanitize_discovered_tool_result(
                _render_result(result, content_store=content_store),
                remote_name=remote_name,
            )
        except TimeoutError:
            logger.warning(
                "[coralogix_%s_mcp] discovered tool timed out tool=%s bound=60s",
                self._config.environment,
                remote_name,
            )
            return "Error: Coralogix MCP tool timed out (60s)"
        except Exception as exc:  # noqa: BLE001 - surface bounded MCP tool failure
            logger.warning(
                "[coralogix_%s_mcp] discovered tool failed tool=%s: %s",
                self._config.environment,
                remote_name,
                exc,
            )
            return f"Error: Coralogix MCP tool failed: {exc}"

    @property
    def has_logs(self) -> bool:
        return self._tool_name is not None

    @property
    def has_promql_instant(self) -> bool:
        return self._promql_instant_tool_name is not None

    @property
    def has_promql_range(self) -> bool:
        return self._promql_range_tool_name is not None

    def query_logs(
        self,
        *,
        service: str,
        entity_id: str = "",
        query_text: str = "",
        minutes: int = 5,
        limit: int = 50,
        start_time: str | None = None,
        end_time: str | None = None,
    ) -> str:
        service = service.strip()
        if not service:
            return "Error: service must be a Coralogix subsystem name or `*`"
        entity_id = entity_id.strip()
        query_text = query_text.strip()
        if service == "*" and not entity_id and not query_text:
            return (
                "Error: cross-application search requires an exact diagnostic ID "
                "or text filter"
            )
        if not 1 <= minutes <= 60 or not 1 <= limit <= 100:
            return "Error: minutes must be 1-60 and limit must be 1-100"
        if not self._tool_name:
            return (
                "Error: Coralogix DataPrime log queries are not available on this MCP"
            )
        window, error = _resolve_window(
            minutes=minutes, start_time=start_time, end_time=end_time
        )
        if error:
            return f"Error: {error}"
        if not self._session:
            return "Error: Coralogix MCP is not connected"
        args = {
            "query": _build_dataprime_query(service, entity_id, query_text),
            "start_date": window[0].isoformat().replace("+00:00", "Z"),
            "end_date": window[1].isoformat().replace("+00:00", "Z"),
            "limit": limit,
        }
        try:
            result = asyncio.run_coroutine_threadsafe(
                call_mcp(
                    self._session,
                    self._tool_name,
                    args,
                    provider="coralogix_" + self._config.environment,
                ),
                self._loop,
            ).result(timeout=60)
            raw = "\n".join(
                str(getattr(item, "text", item))
                for item in getattr(result, "content", [])
            )
            if getattr(result, "isError", False):
                return "Error: Coralogix log query failed: " + repository_diagnostic(
                    raw
                )
            summary_service = "" if service == "*" else service
            return _summarize_log_evidence(raw, service=summary_service)
        except TimeoutError:
            logger.warning("[coralogix_mcp] query timed out bound=60s")
            return "Error: Coralogix log query timed out (60s)"
        except Exception as exc:  # noqa: BLE001 - surface bounded MCP query failure
            logger.warning("[coralogix_mcp] query failed: %s", exc)
            return f"Error: Coralogix log query failed: {exc}"

    def query_promql_instant(self, *, query: str, time: str | None = None) -> str:
        if not self._promql_instant_tool_name:
            return (
                "Error: PromQL instant queries are not available on this Coralogix MCP"
            )
        query = query.strip()
        if not query or len(query) > 2048:
            return "Error: PromQL query must contain 1-2048 characters"
        args: dict[str, str] = {"query": query}
        if time:
            parsed_time, error = _parse_metric_time(time)
            if error:
                return f"Error: {error}"
            args["time"] = parsed_time.isoformat().replace("+00:00", "Z")
        return self._query_metric_tool(self._promql_instant_tool_name, args)

    def query_promql_range(
        self,
        *,
        query: str,
        start: str,
        end: str,
        step: str,
        limit: int = 100,
    ) -> str:
        if not self._promql_range_tool_name:
            return "Error: PromQL range queries are not available on this Coralogix MCP"
        query = query.strip()
        if not query or len(query) > 2048:
            return "Error: PromQL query must contain 1-2048 characters"
        if not _PROMQL_STEP_RE.fullmatch(step.strip()):
            return "Error: step must be a Prometheus duration such as 30s, 5m, or 1h"
        if not 1 <= limit <= 200:
            return "Error: metric sample limit must be 1-200"
        window, error = _metric_window(start, end, step)
        if error:
            return f"Error: {error}"
        if window is None:
            return "Error: metric query window could not be resolved"
        start_time, end_time = window
        args = {
            "query": query,
            "start": start_time.isoformat().replace("+00:00", "Z"),
            "end": end_time.isoformat().replace("+00:00", "Z"),
            "step": step.strip(),
            "limit": limit,
        }
        return self._query_metric_tool(
            self._promql_range_tool_name,
            args,
        )

    def _query_metric_tool(self, tool_name: str, args: dict[str, Any]) -> str:
        if not self._session:
            return "Error: Coralogix MCP is not connected"
        try:
            result = asyncio.run_coroutine_threadsafe(
                call_mcp(
                    self._session,
                    tool_name,
                    args,
                    provider="coralogix_" + self._config.environment,
                ),
                self._loop,
            ).result(timeout=60)
            raw = "\n".join(
                str(getattr(item, "text", item))
                for item in getattr(result, "content", [])
            )
            if getattr(result, "isError", False):
                return (
                    "Error: Coralogix PromQL backend rejected query: "
                    + repository_diagnostic(raw)
                )
            return _summarize_metric_evidence(raw)
        except TimeoutError:
            logger.warning(
                "[coralogix_%s_mcp] PromQL query timed out bound=60s",
                self._config.environment,
            )
            return "Error: Coralogix PromQL query timed out (60s)"
        except Exception as exc:  # noqa: BLE001 - surface bounded MCP query failure
            logger.warning(
                "[coralogix_%s_mcp] PromQL query failed: %s",
                self._config.environment,
                exc,
            )
            return f"Error: Coralogix PromQL query failed: {exc}"

    def query_trace_logs(
        self,
        *,
        trace_id: str,
        minutes: int = 5,
        limit: int = 50,
        start_time: str | None = None,
        end_time: str | None = None,
        padding_hours: int = 0,
    ) -> str:
        """Search all Coralogix applications for one exact trace correlation."""
        if not self._tool_name:
            return (
                "Error: Coralogix DataPrime log queries are not available on this MCP"
            )
        trace_id = trace_id.strip()
        window, error = _validate_trace_query(
            trace_id=trace_id,
            minutes=minutes,
            limit=limit,
            start_time=start_time,
            end_time=end_time,
            padding_hours=padding_hours,
        )
        if error:
            return f"Error: {error}"
        if not self._session:
            return "Error: Coralogix MCP is not connected"
        args = {
            "query": _build_trace_dataprime_query(trace_id),
            "start_date": window[0].isoformat().replace("+00:00", "Z"),
            "end_date": window[1].isoformat().replace("+00:00", "Z"),
            "limit": limit,
        }
        try:
            result = asyncio.run_coroutine_threadsafe(
                call_mcp(
                    self._session,
                    self._tool_name,
                    args,
                    provider="coralogix_" + self._config.environment,
                ),
                self._loop,
            ).result(timeout=60)
            raw_result = "\n".join(
                str(getattr(item, "text", item))
                for item in getattr(result, "content", [])
            )
            if getattr(result, "isError", False):
                return "Error: Coralogix trace query failed: " + repository_diagnostic(
                    raw_result
                )
            return _summarize_trace_evidence(raw_result)
        except TimeoutError:
            logger.warning("[coralogix_mcp] trace query timed out bound=60s")
            return "Error: Coralogix trace query timed out (60s)"
        except Exception as exc:  # noqa: BLE001 - surface bounded MCP trace query failure
            logger.warning("[coralogix_mcp] trace query failed: %s", exc)
            return f"Error: Coralogix trace query failed: {exc}"


def _resolve_optional_tool_name(
    configured: str, available: list[str], environment: str
) -> str | None:
    if configured in available and _matches_environment(configured, environment):
        return configured
    suffixed = [
        name
        for name in available
        if name.endswith((f"-{configured}", f"_{configured}"))
        and _matches_environment(name, environment)
    ]
    if len(suffixed) == 1:
        logger.info(
            "[coralogix_mcp] resolved optional tool %r via gateway prefix",
            suffixed[0],
        )
        return suffixed[0]
    if len(suffixed) > 1:
        logger.warning(
            "[coralogix_mcp] optional tool %r is ambiguous across %s",
            configured,
            sorted(suffixed),
        )
    else:
        logger.info(
            "[coralogix_mcp] optional tool %r unavailable",
            configured,
        )
    return None


def _matches_environment(remote_name: str, environment: str) -> bool:
    normalized = re.sub(r"[^a-zA-Z0-9]+", "_", remote_name).lower()
    match = re.search(r"(?:^|_)coralogix_(prod|nonprod)(?:_|$)", normalized)
    return match is None or match.group(1) == environment


def _is_sensitive_field(field_name: str) -> bool:
    if not field_name or _NON_SECRET_FIELD_RE.match(field_name):
        return False
    return bool(_SENSITIVE_FIELD_RE.search(field_name))


def _store_or_redact(value: Any, state: dict[str, Any] | None, key: str) -> str:
    if value is None or value == "":
        return ""
    if state is not None:
        return store_secret(state, key, value)
    return "{{secret:unavailable}}"


def _sanitize_discovered_tool_result(raw: str, *, remote_name: str = "") -> str:
    if not raw:
        return "(Coralogix MCP tool returned no text content)"
    refs = re.findall(r"\n\[mcp-content-for-model:[a-f0-9]{24}\]", raw)
    raw = re.sub(r"\n\[mcp-content-for-model:[a-f0-9]{24}\]", "", raw).strip()
    state = _request_state()
    content_type = "text"
    parsed, is_json = _parse_leading_json(raw)
    if not is_json:
        full = redact_text_secrets(raw, state, "coralogix.discovered")
        if state is not None:
            full = str(redact_known_secrets(full, state))
        rendered = full[:_MAX_METRIC_OUTPUT_CHARS]
        if len(full) > _MAX_METRIC_OUTPUT_CHARS:
            rendered += "…[result truncated]"
    else:
        content_type = "json"
        safe = _sanitize_discovered_value(
            parsed, state=state, prefix="coralogix.discovered", bounded=True
        )
        full = json.dumps(
            _sanitize_discovered_value(
                parsed, state=state, prefix="coralogix.discovered", bounded=False
            ),
            ensure_ascii=False,
            default=str,
        )
        rendered = json.dumps(safe, ensure_ascii=False, default=str)
        if len(rendered) > _MAX_METRIC_OUTPUT_CHARS:
            rendered = rendered[:_MAX_METRIC_OUTPUT_CHARS] + "…[result truncated]"
    if rendered != full and state is not None and len(full) <= 2_000_000:
        key = (
            "coralogix-"
            + hashlib.sha256(full.encode("utf-8", errors="replace")).hexdigest()[:24]
        )
        stored_eid = store_evidence(
            state,
            key,
            full,
            source_tool=remote_name or "coralogix_discovered",
            summary=f"Full Coralogix {remote_name or 'MCP'} response ({len(full):,} chars)",
            content_type=content_type,
        )
        if stored_eid:
            rendered += (
                f"\n[Full Coralogix result stored as evidence_id={stored_eid}; "
                "use read_investigation_evidence, process_investigation_evidence, or run_local_python]"
            )
    return rendered + "".join(refs)


def _sanitize_discovered_value(
    value: Any,
    field_name: str = "",
    *,
    state: dict[str, Any] | None = None,
    prefix: str = "coralogix.discovered",
    bounded: bool = True,
) -> Any:
    if field_name and _is_sensitive_field(field_name):
        if isinstance(value, (dict, list)):
            encoded = json.dumps(value, ensure_ascii=False, default=str)
            return _store_or_redact(encoded, state, f"{prefix}.{field_name}")
        return _store_or_redact(value, state, f"{prefix}.{field_name}")
    if isinstance(value, dict):
        result = {}
        items_iter = list(value.items())[:100] if bounded else value.items()
        for key, item in items_iter:
            name = str(key)
            result[name] = _sanitize_discovered_value(
                item, name, state=state, prefix=f"{prefix}.{name}", bounded=bounded
            )
        return result
    if isinstance(value, list):
        slice_items = value[:50] if bounded else value
        items = [
            _sanitize_discovered_value(
                item, state=state, prefix=f"{prefix}.{idx}", bounded=bounded
            )
            for idx, item in enumerate(slice_items)
        ]
        if bounded and len(value) > 50:
            items.append(f"[{len(value) - 50} additional items omitted]")
        return items
    if isinstance(value, str):
        if bounded:
            return _safe_excerpt(value, state=state, prefix=prefix)
        cleaned = redact_text_secrets(value, state, prefix)
        if state is not None:
            cleaned = str(redact_known_secrets(cleaned, state))
        return cleaned
    return value


def _metric_window(start, end, step):
    start_time, error = _parse_metric_time(start)
    if error:
        return None, error
    end_time, error = _parse_metric_time(end)
    if error:
        return None, error
    assert start_time is not None and end_time is not None
    if end_time <= start_time:
        return None, "Metric end must be after start"
    match = re.fullmatch(r"(\d+)(ms|s|m|h|d|w)", step.strip())
    if not match or int(match[1]) == 0:
        return None, "Metric step must be a positive Prometheus duration"
    seconds = (
        int(match[1])
        * {"ms": 0.001, "s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}[match[2]]
    )
    points = int((end_time - start_time).total_seconds() / seconds) + 1
    if points > _MAX_PROMQL_POINTS:
        return (
            None,
            f"Local PromQL evaluation budget exceeded ({points} points per series; maximum {_MAX_PROMQL_POINTS}). "
            "Increase step or split the range; no request was sent.",
        )
    return (start_time, end_time), None


def _parse_metric_time(value: str) -> tuple[datetime | None, str | None]:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None, "time must be an ISO-8601 timestamp"
    if parsed.tzinfo is None:
        return None, "time must include a timezone"
    parsed = parsed.astimezone(timezone.utc)
    now = datetime.now(timezone.utc)
    if parsed > now + timedelta(minutes=5):
        return None, "metric query time cannot be more than five minutes in the future"
    return parsed, None


def _parse_leading_json(raw_text: str) -> tuple[Any, bool]:
    """Parse JSON even when an MCP server appends trailing instructional text."""
    try:
        return json.loads(raw_text), True
    except (TypeError, ValueError):
        pass
    stripped = (raw_text or "").lstrip()
    if stripped.startswith(("{", "[")):
        try:
            parsed, _ = json.JSONDecoder().raw_decode(stripped)
            if isinstance(parsed, (dict, list)):
                return parsed, True
        except (TypeError, ValueError):
            pass
    return None, False


def _summarize_metric_evidence(raw_result: str) -> str:
    if raw_result.startswith("Error:"):
        return raw_result
    state = _request_state()
    parsed, is_json = _parse_leading_json(raw_result)
    if not is_json:
        full = redact_text_secrets(
            repository_diagnostic(raw_result, max_chars=2_000_000),
            state,
            "coralogix.metric",
        )
        preview = full[:_MAX_METRIC_OUTPUT_CHARS]
    else:
        full = json.dumps(
            _sanitize_metric_value(parsed, bounded=False, state=state),
            ensure_ascii=False,
            default=str,
        )
        preview = json.dumps(
            _sanitize_metric_value(parsed, state=state), ensure_ascii=False, default=str
        )[:_MAX_METRIC_OUTPUT_CHARS]
    if preview != full:
        run = current_request_context.get(None)
        if run is not None and len(raw_result) <= 2_000_000 and len(full) <= 2_000_000:
            key = "metric-" + hashlib.sha256(full.encode()).hexdigest()[:24]
            store_evidence(
                run.request_state,
                key,
                full,
                source_tool="coralogix_promql",
                summary="Full Coralogix PromQL metric response",
                content_type="json" if full.lstrip().startswith(("{", "[")) else "text",
            )
            preview += (
                f"\n[Metric preview shortened; full evidence_id={key}. Use read_investigation_evidence; "
                "do not calculate full-period totals from this preview.]"
            )
        else:
            preview += "\n[Metric preview shortened; aggregate or narrow the query. Full result is not retained.]"
    return preview


def _sanitize_metric_value(
    value: Any,
    field_name: str = "",
    *,
    bounded: bool = True,
    state: dict[str, Any] | None = None,
    prefix: str = "coralogix.metric",
) -> Any:
    if field_name and _is_sensitive_field(field_name):
        return _store_or_redact(value, state, f"{prefix}.{field_name}")
    if isinstance(value, dict):
        return {
            str(key): _sanitize_metric_value(
                item,
                str(key),
                bounded=bounded,
                state=state,
                prefix=f"{prefix}.{key}",
            )
            for key, item in value.items()
        }
    if isinstance(value, list):
        maximum = (
            (
                _MAX_METRIC_SERIES
                if field_name.lower() in {"result", "series"}
                else _MAX_METRIC_SAMPLES
            )
            if bounded
            else len(value)
        )
        items = [
            _sanitize_metric_value(
                item, bounded=bounded, state=state, prefix=f"{prefix}.{idx}"
            )
            for idx, item in enumerate(value[:maximum])
        ]
        if len(value) > maximum:
            items.append(f"[{len(value) - maximum} additional items omitted]")
        return items
    if isinstance(value, str) and state is not None:
        return redact_text_secrets(value, state, prefix)
    return value


def _build_dataprime_query(service: str, entity_id: str, query_text: str) -> str:
    """Filter logs by service and optional diagnostic ID or text."""

    def literal(value):
        return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"

    filters = [] if service == "*" else [f"$l.subsystemname == {literal(service)}"]
    if entity_id.strip():
        filters.append(f"$d ~~ {literal(entity_id.strip())}")
    if query_text.strip():
        filters.append(f"$d ~~ {literal(query_text.strip())}")
    return "source logs | filter " + " && ".join(filters)


def _build_trace_dataprime_query(trace_id: str) -> str:
    literal = "'" + trace_id.replace("\\", "\\\\").replace("'", "\\'") + "'"
    return f"source logs | filter $d ~~ {literal}"


def _summarize_trace_evidence(raw_result: str) -> str:
    """Return a compact summary of records from an exact trace query."""
    return _summarize_log_evidence(raw_result, global_trace=True)


def _validate_trace_query(
    *,
    trace_id: str,
    minutes: int,
    limit: int,
    start_time: str | None,
    end_time: str | None,
    padding_hours: int,
) -> tuple[tuple[datetime, datetime] | None, str | None]:
    if not re.fullmatch(r"[A-Za-z0-9_-]{12,128}", trace_id):
        return None, "trace_id must be an exact 12-128 character correlation ID"
    if not 1 <= minutes <= 60 or not 1 <= limit <= 100:
        return None, "minutes must be 1-60 and limit must be 1-100"
    if not 0 <= padding_hours <= int(_MAX_TRACE_WINDOW_PADDING.total_seconds() / 3600):
        return None, "trace padding_hours must be 0-24"
    return _resolve_trace_window(
        minutes=minutes,
        start_time=start_time,
        end_time=end_time,
        padding_hours=padding_hours,
    )


def _normalize_kv_container(value: Any) -> dict[str, Any]:
    """Normalize dict or Coralogix DataPrime [{'key': k, 'value': v}] lists into a dict."""
    if isinstance(value, dict):
        return dict(value)
    if isinstance(value, list):
        out: dict[str, Any] = {}
        for item in value:
            if isinstance(item, dict) and "key" in item:
                out[str(item["key"])] = item.get("value")
        return out
    return {}


def _extract_records_from_json_value(value: Any) -> tuple[list[dict[str, Any]], bool]:
    """Extract log record dicts from a parsed JSON value.

    Returns (records, recognized_envelope) where recognized_envelope=True means
    this JSON object is a known log/query envelope (even if it contains 0 records).
    """
    if isinstance(value, list):
        return [item for item in value if isinstance(item, dict)], True
    if not isinstance(value, dict):
        return [], False

    # DataPrime streaming metadata frames (queryId, warning, userWarning, etc.)
    if set(value.keys()) <= {
        "queryId",
        "warning",
        "userWarning",
        "totalCount",
        "count",
    }:
        return [], True

    # Nested DataPrime envelope: {"result": {"results": [...]}}
    inner_result = value.get("result")
    if isinstance(inner_result, dict):
        nested_records, nested_ok = _extract_records_from_json_value(inner_result)
        if nested_ok:
            return nested_records, True
    elif isinstance(inner_result, list):
        return [item for item in inner_result if isinstance(item, dict)], True

    for key in _RECORD_ENVELOPE_KEYS:
        if key in value:
            candidate = value[key]
            if isinstance(candidate, list):
                return [item for item in candidate if isinstance(item, dict)], True
            if isinstance(candidate, dict):
                nested_records, nested_ok = _extract_records_from_json_value(candidate)
                if nested_ok:
                    return nested_records, True
                return [candidate], True
            if candidate is None:
                return [], True

    # Single log record object
    if any(
        k in value
        for k in (
            "user_data",
            "userData",
            "labels",
            "metadata",
            "message",
            "text",
            "timestamp",
            "severity",
        )
    ):
        return [value], True

    return [], False


def _decode_json_stream(raw_text: str) -> list[Any]:
    """Decode one or more JSON values (single JSON, NDJSON, or concatenated JSON objects)."""
    decoder = json.JSONDecoder()
    values: list[Any] = []
    idx = 0
    length = len(raw_text)
    while idx < length:
        while idx < length and raw_text[idx].isspace():
            idx += 1
        if idx >= length:
            break
        try:
            obj, next_idx = decoder.raw_decode(raw_text, idx)
        except ValueError:
            return []
        values.append(obj)
        idx = next_idx
    return values


def _parse_log_records(
    raw_result: str, *, service: str, global_trace: bool = False
) -> tuple[list[dict[str, Any]] | None, str | None]:
    stripped = (raw_result or "").strip()
    if not stripped or _ZERO_LOGS_TEXT_RE.fullmatch(stripped):
        return [], None

    # Strip optional markdown code fences around JSON responses.
    json_candidate = stripped
    fence_match = re.fullmatch(r"```(?:json|ndjson)?\s*([\s\S]*?)```", stripped, re.I)
    if fence_match:
        json_candidate = fence_match.group(1).strip()

    decoded_values = _decode_json_stream(json_candidate)
    if decoded_values:
        records: list[dict[str, Any]] = []
        recognized = False
        for item in decoded_values:
            extracted, is_env = _extract_records_from_json_value(item)
            if is_env:
                recognized = True
            records.extend(extracted)
        if recognized or records:
            return records, None

    # Try line-by-line JSON extraction for mixed text + NDJSON responses.
    line_records: list[dict[str, Any]] = []
    recognized_line = False
    for line in stripped.splitlines():
        line = line.strip()
        if not line or not line.startswith(("{", "[")):
            continue
        try:
            parsed_line = json.loads(line)
        except ValueError:
            continue
        extracted, is_env = _extract_records_from_json_value(parsed_line)
        if is_env:
            recognized_line = True
        line_records.extend(extracted)
    if line_records or recognized_line:
        return line_records, None

    return None, _summarize_plain_text(
        raw_result, service=service, global_trace=global_trace
    )


def _extract_user_data(record: dict[str, Any]) -> dict[str, Any]:
    raw_ud = record.get("user_data")
    if raw_ud is None:
        raw_ud = record.get("userData")
    if isinstance(raw_ud, str):
        stripped = raw_ud.strip()
        if stripped.startswith("{"):
            try:
                parsed = json.loads(stripped)
                if isinstance(parsed, dict):
                    return parsed
            except ValueError:
                pass
        return {"message": raw_ud}
    if isinstance(raw_ud, dict):
        return dict(raw_ud)
    # Flat log record without nested user_data wrapper.
    excluded = {"labels", "metadata", "user_data", "userData"}
    return {k: v for k, v in record.items() if k not in excluded}


def _extract_message(user_data: dict[str, Any]) -> str:
    for key in ("message", "msg", "log", "text", "error", "err", "body"):
        val = user_data.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _summarize_log_record(
    record: object,
    *,
    service: str,
    state: dict[str, Any] | None = None,
    record_idx: int = 0,
) -> tuple[str | None, dict[str, Any] | None]:
    if not isinstance(record, dict):
        return None, None
    prefix = f"coralogix.log{record_idx + 1}"
    labels = _normalize_kv_container(record.get("labels"))
    metadata = _normalize_kv_container(record.get("metadata"))
    user_data = _extract_user_data(record)

    if state is not None:
        labels = redact_sensitive_tree(labels, state, f"{prefix}.labels")
        metadata = redact_sensitive_tree(metadata, state, f"{prefix}.metadata")
        user_data = redact_sensitive_tree(user_data, state, f"{prefix}.data")

    message = _extract_message(user_data)
    service_name = str(
        _first_value(
            (labels, metadata, user_data),
            (
                "subsystemname",
                "subsystemName",
                "serviceName",
                "otel_service_name",
                "k8s.deployment.name",
                "applicationname",
            ),
        )
        or service
        or "unknown"
    )
    timestamp = (
        _first_value(
            (metadata, user_data, labels),
            ("timestamp", "time", "ts", "@timestamp"),
        )
        or "unknown"
    )
    level = _first_value(
        (metadata, user_data, labels), ("severity", "level", "loglevel", "log_level")
    )
    fields: dict[str, str] = {}
    _collect_important_fields(fields, labels, state=state, prefix=f"{prefix}.labels")
    _collect_important_fields(
        fields, metadata, state=state, prefix=f"{prefix}.metadata"
    )
    _collect_important_fields(fields, user_data, state=state, prefix=f"{prefix}.data")
    if message:
        _collect_text_fields(fields, message, state=state, prefix=f"{prefix}.msg")
    operation = _extract_operation(message, user_data)
    parts = [f"service={service_name}", f"timestamp={timestamp}"]
    if level:
        parts.append(f"level={level}")
    if operation:
        parts.append(f"operation={operation}")
    if fields:
        parts.append(
            "fields=" + ", ".join(f"{k}={v}" for k, v in sorted(fields.items()))
        )
    safe_message = (
        _safe_excerpt(message, state=state, prefix=f"{prefix}.msg") if message else ""
    )
    if safe_message:
        parts.append("finding=" + safe_message)
    structured_record = {
        "service": service_name,
        "timestamp": timestamp,
        "level": level or None,
        "operation": operation or None,
        "fields": fields,
        "message": safe_message or None,
    }
    return "; ".join(parts), structured_record


def _store_full_log_evidence(
    structured_records: list[dict[str, Any]], *, global_trace: bool
) -> str | None:
    run = current_request_context.get(None)
    if run is None or not structured_records:
        return None
    full_json = json.dumps(structured_records, ensure_ascii=False, default=str)
    if len(full_json) > 2_000_000:
        return None
    prefix = "trace-" if global_trace else "coralogix-"
    key = prefix + hashlib.sha256(full_json.encode()).hexdigest()[:24]
    services = sorted(
        {str(r.get("service") or "") for r in structured_records if r.get("service")}
    )[:4]
    svc_text = f" ({', '.join(services)})" if services else ""
    store_evidence(
        run.request_state,
        key,
        full_json,
        source_tool="coralogix_trace_logs" if global_trace else "coralogix_logs",
        summary=f"{len(structured_records)} {'trace' if global_trace else 'log'} records{svc_text}",
        content_type="json",
    )
    return key


def _render_log_evidence(
    records: list,
    evidence: list[str],
    structured_records: list[dict[str, Any]],
    *,
    global_trace: bool,
) -> str:
    if evidence:
        heading = "Exact trace evidence:" if global_trace else "Coralogix log evidence:"
        shown = evidence[:_MAX_TRACE_EVIDENCE_RECORDS]
        rendered = heading + "\n" + "\n".join(shown)
        omitted = len(records) - len(shown)
        truncated = len(rendered) > _MAX_SUMMARY_CHARS or omitted > 0
        if len(rendered) > _MAX_SUMMARY_CHARS:
            rendered = rendered[:_MAX_SUMMARY_CHARS]
        if omitted > 0:
            rendered += f"\n[{omitted} additional records omitted]"
        if truncated:
            evidence_key = _store_full_log_evidence(
                structured_records, global_trace=global_trace
            )
            if evidence_key:
                rendered += (
                    f"\n[Full structured log records saved under evidence_id={evidence_key}. "
                    "Use read_investigation_evidence to inspect remaining records or full fields.]"
                )
        return rendered
    if global_trace:
        return f"Trace records found ({len(records)}); no diagnostic fields or concrete backend error extracted."
    return f"Log records found ({len(records)}); no diagnostic fields or concrete backend error extracted."


def _summarize_log_evidence(
    raw_result: str, *, service: str = "", global_trace: bool = False
) -> str:  # noqa: C901
    """Extract safe diagnostic fields with reversible secret-scratchpad redaction."""
    if raw_result.startswith("Error:"):
        return raw_result
    records, fallback_summary = _parse_log_records(
        raw_result, service=service, global_trace=global_trace
    )
    if fallback_summary is not None:
        return fallback_summary
    if not records:
        if global_trace:
            return "No trace records found for the requested trace ID and time window."
        return "No log records found for the requested service and time window."

    state = _request_state()
    # Rank by diagnostic relevance so causal error records are never crowded out
    # by noisy request/response metadata.
    ranked_records = sorted(
        enumerate(records), key=lambda pair: (-_record_relevance(pair[1]), pair[0])
    )
    evidence: list[str] = []
    structured_records: list[dict[str, Any]] = []
    for idx, (_, record) in enumerate(ranked_records):
        summary, structured = _summarize_log_record(
            record, service=service, state=state, record_idx=idx
        )
        if structured is not None:
            structured_records.append(structured)
        if summary is not None and len(evidence) < _MAX_SUMMARY_RECORDS:
            evidence.append(summary)
    return _render_log_evidence(
        records, evidence, structured_records, global_trace=global_trace
    )


def _record_relevance(record: object) -> int:
    if not isinstance(record, dict):
        return 0
    user_data = _extract_user_data(record)
    message = (
        _extract_message(user_data)
        or json.dumps(user_data, ensure_ascii=False, default=str)[:500]
    )
    score = 0
    if _CONCRETE_ERROR_RE.search(message):
        score += 100
    if _DIAGNOSTIC_KEYWORD_RE.search(message):
        score += 60
    if _first_value(
        (user_data,),
        ("requestId", "traceId", "entityId", "id", "x-request-id", "x-hs-request-id"),
    ):
        score += 30
    metadata = _normalize_kv_container(record.get("metadata"))
    if _first_value(
        (metadata, user_data), ("severity", "level", "loglevel")
    ).upper() in {
        "ERROR",
        "FATAL",
        "WARN",
        "WARNING",
        "5",
        "6",
    }:
        score += 20
    return score


def _collect_important_fields(
    target: dict[str, str],
    data: object,
    *,
    state: dict[str, Any] | None = None,
    prefix: str = "coralogix.field",
) -> None:
    if not isinstance(data, dict):
        return
    for key, value in data.items():
        key_text = str(key)
        if isinstance(value, dict):
            if _is_sensitive_field(key_text):
                if len(target) < _MAX_SUMMARY_FIELDS:
                    encoded = json.dumps(value, ensure_ascii=False, default=str)
                    target[key_text] = _store_or_redact(
                        encoded, state, f"{prefix}.{key_text}"
                    )
            else:
                _collect_important_fields(
                    target, value, state=state, prefix=f"{prefix}.{key_text}"
                )
            continue
        if isinstance(value, list):
            for idx, item in enumerate(value):
                if isinstance(item, dict):
                    _collect_important_fields(
                        target, item, state=state, prefix=f"{prefix}.{key_text}.{idx}"
                    )
            continue
        if value is None:
            continue
        if _is_sensitive_field(key_text):
            if _is_important_field(key_text) and len(target) < _MAX_SUMMARY_FIELDS:
                target[key_text] = _store_or_redact(
                    value, state, f"{prefix}.{key_text}"
                )
            continue
        if not _is_important_field(key_text):
            continue
        rendered = re.sub(r"\s+", " ", str(value)).strip()
        if state is not None:
            rendered = redact_text_secrets(rendered, state, f"{prefix}.{key_text}")
        if rendered and len(rendered) <= 240 and len(target) < _MAX_SUMMARY_FIELDS:
            target[key_text] = rendered


def _collect_text_fields(
    target: dict[str, str],
    message: str,
    *,
    state: dict[str, Any] | None = None,
    prefix: str = "coralogix.text",
) -> None:
    # Extract explicitly named diagnostic fields without chopping quoted multi-word values.
    for match in _FIELD_IN_TEXT_RE.finditer(message):
        key = match.group(1)
        value = (
            match.group(2)
            if match.group(2) is not None
            else (
                match.group(3) if match.group(3) is not None else (match.group(4) or "")
            )
        ).strip()
        if not value:
            continue
        if _is_sensitive_field(key):
            if _is_important_field(key) and len(target) < _MAX_SUMMARY_FIELDS:
                target[key] = _store_or_redact(value, state, f"{prefix}.{key}")
            continue
        if not _is_important_field(key):
            continue
        if state is not None:
            value = redact_text_secrets(value, state, f"{prefix}.{key}")
        if len(target) < _MAX_SUMMARY_FIELDS:
            target[key] = value[:200]


def _first_value(sources: tuple[object, ...], keys: tuple[str, ...]) -> str:
    for source in sources:
        if isinstance(source, dict):
            for key in keys:
                value = source.get(key)
                if value is not None and str(value).strip():
                    return str(value).strip()[:100]
    return ""


def _extract_operation(message: str, user_data: dict) -> str:
    direct = _first_value(
        (user_data,),
        (
            "operation",
            "endpoint",
            "route",
            "method",
            "path",
            "topic",
            "event",
            "action",
        ),
    )
    if direct:
        return direct
    match = _OPERATION_RE.search(message)
    if not match:
        return ""
    val = match.group(1) or match.group(2) or match.group(3) or ""
    return val[:160]


def _safe_excerpt(
    message: str,
    *,
    state: dict[str, Any] | None = None,
    prefix: str = "coralogix.excerpt",
) -> str:
    excerpt = re.sub(r"\s+", " ", message).strip()
    excerpt = redact_text_secrets(excerpt, state, prefix)
    if state is not None:
        excerpt = str(redact_known_secrets(excerpt, state))
    return excerpt[:_MAX_TRACE_EVIDENCE_MESSAGE_CHARS]


def _is_important_field(key: str) -> bool:
    normalized = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", key)
    normalized = normalized.replace(".", "_")
    return bool(
        _IMPORTANT_FIELD_RE.search(normalized)
        or re.search(r"(?:^|[_-])id$", normalized, re.IGNORECASE)
    )


def _summarize_plain_text(
    raw_result: str, *, service: str = "", global_trace: bool = False
) -> str:
    stripped = (raw_result or "").strip()
    if not stripped or _ZERO_LOGS_TEXT_RE.fullmatch(stripped):
        if global_trace:
            return "No trace records found for the requested trace ID and time window."
        return "No log records found for the requested service and time window."
    state = _request_state()
    fields: dict[str, str] = {}
    _collect_text_fields(fields, stripped, state=state, prefix="coralogix.plain")
    parts = [f"service={service or 'unknown'}"]
    if fields:
        parts.append(
            "fields=" + ", ".join(f"{k}={v}" for k, v in sorted(fields.items()))
        )
    excerpt = _safe_excerpt(stripped, state=state, prefix="coralogix.plain")
    if excerpt:
        parts.append("finding=" + excerpt)
    if len(parts) == 1:
        return "Log response was unreadable; no diagnostic fields extracted."
    heading = "Exact trace evidence: " if global_trace else "Coralogix log evidence: "
    rendered = (heading + "; ".join(parts))[:_MAX_SUMMARY_CHARS]
    if (
        len(stripped) > _MAX_TRACE_EVIDENCE_MESSAGE_CHARS
        and state is not None
        and len(stripped) <= 2_000_000
    ):
        full_safe = redact_text_secrets(stripped, state, "coralogix.plain")
        full_safe = str(redact_known_secrets(full_safe, state))
        prefix_id = "trace-" if global_trace else "coralogix-"
        key = (
            prefix_id
            + hashlib.sha256(full_safe.encode("utf-8", errors="replace")).hexdigest()[
                :24
            ]
        )
        stored_eid = store_evidence(
            state,
            key,
            full_safe,
            source_tool="coralogix_trace_logs" if global_trace else "coralogix_logs",
            summary=f"Full Coralogix plain-text {'trace' if global_trace else 'log'} response ({len(full_safe):,} chars)",
            content_type="text",
        )
        if stored_eid:
            rendered += (
                f"\n[Full plain-text log response saved under evidence_id={stored_eid}; "
                "use read_investigation_evidence or run_local_python]"
            )
    return rendered


def _resolve_window(
    *, minutes: int, start_time: str | None, end_time: str | None
) -> tuple[tuple[datetime, datetime] | None, str | None]:
    """Return a bounded UTC query window without allowing unbounded log scans."""
    if bool(start_time) != bool(end_time):
        return None, "start_time and end_time must be supplied together"
    now = datetime.now(timezone.utc)
    if not start_time:
        return (now - timedelta(minutes=minutes), now), None
    try:
        start = datetime.fromisoformat(start_time.replace("Z", "+00:00"))
        end = datetime.fromisoformat(end_time.replace("Z", "+00:00"))
    except ValueError:
        return None, "start_time and end_time must be ISO-8601 timestamps"
    if start.tzinfo is None or end.tzinfo is None:
        return None, "start_time and end_time must include a timezone"
    start, end = start.astimezone(timezone.utc), end.astimezone(timezone.utc)
    if end <= start:
        return None, "end_time must be after start_time"
    if end - start > _MAX_HISTORICAL_WINDOW:
        return None, "historical log windows are limited to 24 hours"
    if now - start > _MAX_HISTORICAL_LOOKBACK:
        return None, "historical log windows are limited to the last 30 days"
    if end > now + timedelta(minutes=5):
        return None, "end_time cannot be more than five minutes in the future"
    return (start, end), None


def _resolve_trace_window(
    *,
    minutes: int,
    start_time: str | None,
    end_time: str | None,
    padding_hours: int,
) -> tuple[tuple[datetime, datetime] | None, str | None]:
    """Resolve an exact-trace window with bounded padding around the incident."""
    window, error = _resolve_window(
        minutes=minutes, start_time=start_time, end_time=end_time
    )
    if error or not padding_hours:
        return window, error
    start, end = window
    padding = timedelta(hours=padding_hours)
    expanded_start, expanded_end = start - padding, end + padding
    now = datetime.now(timezone.utc)
    if now - expanded_start > _MAX_HISTORICAL_LOOKBACK:
        return None, "expanded trace window is limited to the last 30 days"
    if expanded_end > now + timedelta(minutes=5):
        return (
            None,
            "expanded trace end_time cannot be more than five minutes in the future",
        )
    return (expanded_start, expanded_end), None
