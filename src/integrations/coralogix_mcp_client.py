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

from src.config import CoralogixMcpConfig
from src.integrations.read_only_mcp_client import (
    _render_result,
    _resolve_linked_resources,
    is_read_only_tool_name,
)
from src.integrations.repository_diagnostics import repository_diagnostic
from src.llm.run_context import current_request_context
from src.services.metrics import call_mcp, mcp_connection

logger = logging.getLogger(__name__)

_MAX_HISTORICAL_WINDOW = timedelta(hours=24)
_MAX_HISTORICAL_LOOKBACK = timedelta(days=30)
_MAX_TRACE_WINDOW_PADDING = timedelta(hours=24)
_TRACE_ID_RE = re.compile(r"\b[a-fA-F0-9]{32}\b")
_CONCRETE_ERROR_RE = re.compile(
    r"data truncation|sql(?:state|exception| error)|constraint(?: violation)?|"
    r"caused by|stack ?trace|\bexception\b|\bfatal\b|\bpanic\b",
    re.IGNORECASE,
)
_DIAGNOSTIC_KEYWORD_RE = re.compile(
    r"\b(fail(?:ed|ure)?|error|exception|invalid|reject(?:ed|ion)?|timeout|timed out|"
    r"not found|missing|null|denied|unauthorized|forbidden|retry|dead.?letter|dlq|"
    r"validation|mismatch|truncation|unavailable)\b",
    re.IGNORECASE,
)
_MAX_TRACE_EVIDENCE_RECORDS = 8
_MAX_TRACE_EVIDENCE_MESSAGE_CHARS = 1200
_MAX_SUMMARY_RECORDS = 12
_MAX_SUMMARY_CHARS = 6000
_MAX_METRIC_OUTPUT_CHARS = 24000
_MAX_METRIC_SERIES = 20
_MAX_METRIC_SAMPLES = 50
_MAX_PROMQL_POINTS = 5000
_PROMQL_STEP_RE = re.compile(r"^\d+(?:ms|s|m|h|d|w)$")
_MAX_SUMMARY_FIELDS = 40
_IMPORTANT_FIELD_RE = re.compile(
    r"(?:^|[_-])(?:id|ids|key|code|type|status|name|operation|route|endpoint|topic|"
    r"error|exception|reason|correlation|trace|request|transaction|reference)(?:$|[_-])",
    re.IGNORECASE,
)
_SENSITIVE_FIELD_RE = re.compile(
    r"password|secret|token|authorization|cookie|email|phone|url|payload|body|"
    r"request.?data|response.?data|image|tracker|credential|private.?key",
    re.IGNORECASE,
)
_FIELD_IN_TEXT_RE = re.compile(
    r"[\"']?([A-Za-z][A-Za-z0-9_.-]{1,80})[\"']?\s*[:=]\s*"
    r"[\"']?([^\s,;\"'}]{1,160})"
)
_OPERATION_RE = re.compile(
    r"\b(?:operation|endpoint|route|method|path|topic|event|action)\b\s*[:=]\s*"
    r"[\"']?([^\s,;\"']{1,160})",
    re.IGNORECASE,
)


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
                _render_result(result, content_store=content_store)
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


def _sanitize_discovered_tool_result(raw: str) -> str:
    if not raw:
        return "(Coralogix MCP tool returned no text content)"
    refs = re.findall(r"\n\[mcp-content-for-model:[a-f0-9]{24}\]", raw)
    raw = re.sub(r"\n\[mcp-content-for-model:[a-f0-9]{24}\]", "", raw).strip()
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        rendered = _safe_excerpt(raw)[:_MAX_METRIC_OUTPUT_CHARS]
    else:
        safe = _sanitize_discovered_value(parsed)
        rendered = json.dumps(safe, ensure_ascii=False, default=str)
        if len(rendered) > _MAX_METRIC_OUTPUT_CHARS:
            rendered = rendered[:_MAX_METRIC_OUTPUT_CHARS] + "…[result truncated]"
    return rendered + "".join(refs)


def _sanitize_discovered_value(value: Any, field_name: str = "") -> Any:
    if field_name and _SENSITIVE_FIELD_RE.search(field_name):
        return "[redacted]"
    if isinstance(value, dict):
        return {
            str(key): _sanitize_discovered_value(item, str(key))
            for key, item in list(value.items())[:100]
            if not _SENSITIVE_FIELD_RE.search(str(key))
        }
    if isinstance(value, list):
        items = [_sanitize_discovered_value(item) for item in value[:50]]
        if len(value) > 50:
            items.append(f"[{len(value) - 50} additional items omitted]")
        return items
    if isinstance(value, str):
        return _safe_excerpt(value)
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


def _summarize_metric_evidence(raw_result: str) -> str:
    if raw_result.startswith("Error:"):
        return raw_result
    try:
        parsed = json.loads(raw_result)
    except (TypeError, ValueError):
        full = repository_diagnostic(raw_result, max_chars=2_000_000)
        preview = full[:_MAX_METRIC_OUTPUT_CHARS]
    else:
        full = json.dumps(
            _sanitize_metric_value(parsed, bounded=False),
            ensure_ascii=False,
            default=str,
        )
        preview = json.dumps(
            _sanitize_metric_value(parsed), ensure_ascii=False, default=str
        )[:_MAX_METRIC_OUTPUT_CHARS]
    if preview != full:
        run = current_request_context.get(None)
        if run is not None and len(raw_result) <= 2_000_000 and len(full) <= 2_000_000:
            key = "metric-" + hashlib.sha256(full.encode()).hexdigest()[:24]
            run.request_state.setdefault("_evidence_outputs", {})[key] = full
            preview += (
                f"\n[Metric preview shortened; full evidence_id={key}. Use read_investigation_evidence; "
                "do not calculate full-period totals from this preview.]"
            )
        else:
            preview += "\n[Metric preview shortened; aggregate or narrow the query. Full result is not retained.]"
    return preview


def _sanitize_metric_value(value: Any, field_name: str = "", *, bounded=True) -> Any:
    if field_name and _SENSITIVE_FIELD_RE.search(field_name):
        return "[redacted]"
    if isinstance(value, dict):
        return {
            str(key): _sanitize_metric_value(item, str(key), bounded=bounded)
            for key, item in value.items()
            if not _SENSITIVE_FIELD_RE.search(str(key))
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
            _sanitize_metric_value(item, bounded=bounded) for item in value[:maximum]
        ]
        if len(value) > maximum:
            items.append(f"[{len(value) - maximum} additional items omitted]")
        return items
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


def _parse_log_records(
    raw_result: str, *, service: str
) -> tuple[list | None, str | None]:
    try:
        parsed = json.loads(raw_result)
        if isinstance(parsed, dict):
            records = parsed.get("records", [])
            if not isinstance(records, list):
                records = [parsed]
        elif isinstance(parsed, list):
            records = parsed
        else:
            records = []
        return records, None
    except (TypeError, ValueError, AttributeError):
        # Some gateways return plain text instead of a records envelope. Keep
        # only recognized key/value pairs and concrete error context.
        return None, _summarize_plain_text(raw_result, service=service)


def _summarize_log_record(record: object, *, service: str) -> str | None:
    if not isinstance(record, dict):
        return None
    labels = record.get("labels") or {}
    metadata = record.get("metadata") or {}
    user_data = record.get("user_data") or {}
    if not isinstance(labels, dict):
        labels = {}
    if not isinstance(metadata, dict):
        metadata = {}
    if not isinstance(user_data, dict):
        user_data = {"message": user_data}
    message = str(user_data.get("message") or "")
    service_name = str(labels.get("subsystemname") or service or "unknown")
    timestamp = metadata.get("timestamp", "unknown")
    level = _first_value(
        (metadata, user_data, labels), ("severity", "level", "loglevel")
    )
    fields: dict[str, str] = {}
    _collect_important_fields(fields, labels)
    _collect_important_fields(fields, metadata)
    _collect_important_fields(fields, user_data)
    _collect_text_fields(fields, message)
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
    if message:
        parts.append("finding=" + _safe_excerpt(message))
    return "; ".join(parts)


def _render_log_evidence(
    records: list, evidence: list[str], *, global_trace: bool
) -> str:
    if evidence:
        heading = "Exact trace evidence:" if global_trace else "Coralogix log evidence:"
        rendered = heading + "\n" + "\n".join(evidence[:_MAX_TRACE_EVIDENCE_RECORDS])
        if len(records) > _MAX_SUMMARY_RECORDS:
            rendered += (
                f"\n[{len(records) - _MAX_SUMMARY_RECORDS} additional records omitted]"
            )
        return rendered[:_MAX_SUMMARY_CHARS]
    if global_trace:
        return f"Trace records found ({len(records)}); no diagnostic fields or concrete backend error extracted."
    return f"Log records found ({len(records)}); no diagnostic fields or concrete backend error extracted."


def _summarize_log_evidence(
    raw_result: str, *, service: str = "", global_trace: bool = False
) -> str:  # noqa: C901
    """Extract safe diagnostic fields; never pass arbitrary request payloads through."""
    if raw_result.startswith("Error:"):
        return raw_result
    records, fallback_summary = _parse_log_records(raw_result, service=service)
    if fallback_summary is not None:
        return fallback_summary
    if not records:
        if global_trace:
            return "No trace records found for the requested trace ID and time window."
        return "No log records found for the requested service and time window."

    # Log gateways often order trace records by ingestion time, putting noisy
    # request/response metadata before the actual exception. Rank first so the
    # bounded summary does not silently drop the causal record.
    ranked_records = sorted(
        enumerate(records), key=lambda pair: (-_record_relevance(pair[1]), pair[0])
    )
    evidence = [
        summary
        for _, record in ranked_records[:_MAX_SUMMARY_RECORDS]
        if (summary := _summarize_log_record(record, service=service)) is not None
    ]
    return _render_log_evidence(records, evidence, global_trace=global_trace)


def _record_relevance(record: object) -> int:
    if not isinstance(record, dict):
        return 0
    user_data = record.get("user_data") or {}
    if isinstance(user_data, dict):
        message = str(user_data.get("message") or "")
    else:
        message = str(user_data)
    score = 0
    if _CONCRETE_ERROR_RE.search(message):
        score += 100
    if _DIAGNOSTIC_KEYWORD_RE.search(message):
        score += 60
    if isinstance(user_data, dict) and _first_value(
        (user_data,),
        ("requestId", "traceId", "entityId", "id"),
    ):
        score += 30
    if isinstance(user_data, dict) and _first_value(
        (user_data,), ("severity", "level", "loglevel")
    ).upper() in {
        "ERROR",
        "FATAL",
        "WARN",
        "WARNING",
    }:
        score += 20
    return score


def _collect_important_fields(target: dict[str, str], data: object) -> None:
    if not isinstance(data, dict):
        return
    for key, value in data.items():
        key_text = str(key)
        if _SENSITIVE_FIELD_RE.search(key_text):
            continue
        if isinstance(value, dict):
            _collect_important_fields(target, value)
            continue
        if isinstance(value, list):
            for item in value:
                if isinstance(item, dict):
                    _collect_important_fields(target, item)
            continue
        if not _is_important_field(key_text) or value is None:
            continue
        rendered = re.sub(r"\s+", " ", str(value)).strip()
        if rendered and len(rendered) <= 160 and len(target) < _MAX_SUMMARY_FIELDS:
            target[key_text] = rendered


def _collect_text_fields(target: dict[str, str], message: str) -> None:
    # Logs frequently serialize a request object inside `message`; extract only
    # explicitly named diagnostic fields and discard everything else.
    for match in _FIELD_IN_TEXT_RE.finditer(message):
        key, value = match.groups()
        if _SENSITIVE_FIELD_RE.search(key) or not _is_important_field(key):
            continue
        if len(target) < _MAX_SUMMARY_FIELDS:
            target[key] = value[:160]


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
    return match.group(1)[:160] if match else ""


def _safe_excerpt(message: str) -> str:
    excerpt = re.sub(r"\s+", " ", message).strip()
    excerpt = re.sub(
        r"\{[^{}]{0,2000}\}|\[[^\[\]]{0,2000}\]", "[structured data omitted]", excerpt
    )
    excerpt = re.sub(r"https?://\S+", "[url]", excerpt, flags=re.IGNORECASE)
    excerpt = re.sub(r"[\w.+-]+@[\w.-]+", "[email]", excerpt)
    excerpt = re.sub(
        r"(?i)(token|password|secret|authorization)\s*[:=]\s*\S+",
        r"\1=[redacted]",
        excerpt,
    )
    return excerpt[:_MAX_TRACE_EVIDENCE_MESSAGE_CHARS]


def _is_important_field(key: str) -> bool:
    normalized = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", key)
    normalized = normalized.replace(".", "_")
    return bool(
        _IMPORTANT_FIELD_RE.search(normalized)
        or re.search(r"(?:^|[_-])id$", normalized, re.IGNORECASE)
    )


def _summarize_plain_text(raw_result: str, *, service: str = "") -> str:
    fields: dict[str, str] = {}
    _collect_text_fields(fields, raw_result)
    parts = [f"service={service or 'unknown'}"]
    if fields:
        parts.append(
            "fields=" + ", ".join(f"{k}={v}" for k, v in sorted(fields.items()))
        )
    if _CONCRETE_ERROR_RE.search(raw_result):
        parts.append("error=" + _safe_excerpt(raw_result))
    if len(parts) == 1:
        return "Log response was unreadable; no diagnostic fields extracted."
    return "Coralogix log evidence: " + "; ".join(parts)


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
