"""Per-tool counters, bounded aggregate histograms; never label individual queries."""

from __future__ import annotations

import asyncio
import time
from contextlib import contextmanager

from prometheus_client import (
    Counter,
    Gauge,
    Histogram,
    disable_created_metrics,
    start_http_server,
)

# Avoid an extra creation-timestamp series for every labeled counter child.
disable_created_metrics()

_SECONDS = (0.01, 0.05, 0.1, 0.5, 1, 5, 15, 30, 60, 180, 600)
_PROVIDERS = {
    "github",
    "sourcebot",
    "harness",
    "eks",
    "rovo_jira",
    "rovo_confluence",
    "coralogix_prod",
    "coralogix_nonprod",
}
_TOKENS = (
    100,
    1000,
    5000,
    10000,
    25000,
    50000,
    100000,
    250000,
    500000,
    1000000,
    1200000,
    2000000,
)

TOOL_CALLS = Counter(
    "oncall_agent_tool_calls_total", "Executed agent tools", ["tool_name", "status"]
)
TOOL_LATENCY = Histogram(
    "oncall_agent_tool_latency_seconds",
    "Agent tool latency by fixed category",
    ["category"],
    buckets=_SECONDS,
)
DB_CALLS = Counter("oncall_agent_db_calls_total", "Database calls", ["status"])
DB_LATENCY = Histogram(
    "oncall_agent_db_latency_seconds", "Database call latency", buckets=_SECONDS
)
API_CALLS = Counter(
    "oncall_agent_api_calls_total",
    "Configured external API calls",
    ["tool_name", "status"],
)
API_LATENCY = Histogram(
    "oncall_agent_api_latency_seconds",
    "Configured external API latency",
    buckets=_SECONDS,
)
QUERY_CALLS = Counter(
    "oncall_agent_queries_total", "Finished investigations", ["status"]
)
QUERY_IN_PROGRESS = Gauge(
    "oncall_agent_queries_in_progress", "Currently running investigations"
)
QUERY_LATENCY = Histogram(
    "oncall_agent_query_duration_seconds", "Investigation duration", buckets=_SECONDS
)
QUERY_TOKENS = Histogram(
    "oncall_agent_query_tokens",
    "Tokens per query; cache types are input subsets",
    ["type"],
    buckets=_TOKENS,
)
TOKENS = Counter(
    "oncall_agent_tokens_total", "Query tokens; cache types are input subsets", ["type"]
)
QUERY_ROUNDS = Histogram(
    "oncall_agent_query_collaboration_rounds",
    "Rounds per query",
    buckets=(0, 1, 2, 3, 5, 10, 20, 50),
)
MCP_CALLS = Counter(
    "oncall_agent_mcp_calls_total",
    "Actual MCP calls counted once at client boundary",
    ["provider", "tool_name", "status"],
)
MCP_ERRORS = Counter(
    "oncall_agent_mcp_errors_total",
    "MCP failure reasons aggregated by provider",
    ["provider", "reason"],
)
MCP_LATENCY = Histogram(
    "oncall_agent_mcp_duration_seconds",
    "Actual MCP call duration",
    ["provider"],
    buckets=_SECONDS,
)
MCP_CONNECTED = Gauge(
    "oncall_agent_mcp_connected",
    "MCP catalog connected; does not prove downstream login",
    ["provider"],
)
MCP_TOOLS = Gauge(
    "oncall_agent_mcp_available_tools",
    "Discovered approved MCP tool count",
    ["provider"],
)
REPO_LAST_REFRESH = Gauge(
    "oncall_agent_repository_cache_last_success_timestamp_seconds",
    "Last verified refresh",
    ["repository"],
)
REPO_COUNT = Gauge(
    "oncall_agent_repository_cache_repositories",
    "Repositories with/without cached snapshots",
    ["state"],
)
REPO_REFRESH = Counter(
    "oncall_agent_repository_cache_refresh_total",
    "Initial clone and subsequent fetch attempts",
    ["operation", "status"],
)
REPO_LATENCY = Histogram(
    "oncall_agent_repository_cache_refresh_seconds",
    "Clone/fetch duration",
    ["operation"],
    buckets=_SECONDS,
)

for _kind in ("input", "output", "cache_read", "cache_write"):
    TOKENS.labels(_kind)
    QUERY_TOKENS.labels(_kind)
for _outcome in ("success", "error"):
    QUERY_CALLS.labels(_outcome)
    for _operation in ("clone", "fetch"):
        REPO_REFRESH.labels(_operation, _outcome)
for _state in ("ready", "missing"):
    REPO_COUNT.labels(_state).set(0)


def _status(status: str) -> str:
    return "success" if status == "success" else "error"


def _provider(provider: str) -> str:
    return provider if provider in _PROVIDERS else "other"


def _category(name: str) -> str:
    if name.startswith("delegate_to_"):
        return "collaboration"
    if name.startswith("repository_"):
        return "repository"
    if name.startswith(
        (
            "github_",
            "sourcebot_",
            "harness_",
            "eks_",
            "rovo_",
            "coralogix_",
            "query_coralogix_",
        )
    ) or name in {
        "search_atlassian",
        "search_jira",
        "search_confluence",
    }:
        return "mcp"
    if name.startswith("ld_"):
        return "launchdarkly"
    if name.startswith("read_") and name.endswith("_context"):
        return "context"
    return "other"


def track_tool_call(tool_name: str, status: str, latency: float):
    category = _category(tool_name)
    TOOL_CALLS.labels(tool_name, _status(status)).inc()
    TOOL_LATENCY.labels(category).observe(latency)


def track_db_call(db_key: str, status: str, latency: float):
    DB_CALLS.labels(_status(status)).inc()
    DB_LATENCY.observe(latency)


def track_api_call(tool_name: str, status: str, latency: float):
    API_CALLS.labels(tool_name, _status(status)).inc()
    API_LATENCY.observe(latency)


def record_query(usage: dict, rounds: int, status: str, elapsed: float):
    QUERY_CALLS.labels(_status(status)).inc()
    QUERY_LATENCY.observe(elapsed)
    QUERY_ROUNDS.observe(max(0, rounds))
    for kind, key in [
        ("input", "total_input_tokens"),
        ("output", "total_output_tokens"),
        ("cache_read", "total_cache_read_input_tokens"),
        ("cache_write", "total_cache_creation_input_tokens"),
    ]:
        value = max(0, int(usage.get(key, 0) or 0))
        TOKENS.labels(kind).inc(value)
        QUERY_TOKENS.labels(kind).observe(value)


def mcp_connection(provider: str, connected: bool, tools: int = 0):
    provider = _provider(provider)
    MCP_CONNECTED.labels(provider).set(int(connected))
    MCP_TOOLS.labels(provider).set(tools if connected else 0)


async def call_mcp(
    session, name: str, arguments: dict, *, provider: str, timeout: float = 59
):
    """Count actual calls once, including downstream login responses/timeouts."""
    started, status = time.monotonic(), "error"
    try:
        result = await asyncio.wait_for(
            session.call_tool(name=name, arguments=arguments), timeout=timeout
        )
        from src.integrations.mcp_auth import capture_authentication_failure

        auth_required = capture_authentication_failure(provider, result)
        text = " ".join(
            str(getattr(item, "text", "")) for item in getattr(result, "content", [])
        ).lower()
        is_error = bool(getattr(result, "isError", False))
        error_response = is_error or text.lstrip().startswith(
            ("authentication required", "unauthorized", "error:")
        )
        if auth_required:
            status = "auth_required"
        elif error_response and "tool has been removed" in text:
            status = "removed"
        else:
            status = "error" if error_response else "success"
        return result
    except (TimeoutError, asyncio.CancelledError):
        status = "timeout"
        raise
    except Exception as error:
        from src.integrations.mcp_auth import capture_authentication_failure

        if capture_authentication_failure(provider, error):
            status = "auth_required"
        raise
    finally:
        provider = _provider(provider)
        MCP_CALLS.labels(provider, name, _status(status)).inc()
        if status != "success":
            MCP_ERRORS.labels(provider, status).inc()
        MCP_LATENCY.labels(provider).observe(time.monotonic() - started)


@contextmanager
def repository_refresh(operation: str):
    operation = "clone" if operation == "clone" else "fetch"
    started, status = time.monotonic(), "error"
    try:
        yield
        status = "success"
    finally:
        REPO_REFRESH.labels(operation, status).inc()
        REPO_LATENCY.labels(operation).observe(time.monotonic() - started)


def repository_last_refresh(repo: str, timestamp: float):
    REPO_LAST_REFRESH.labels(repo).set(timestamp)


def repository_counts(ready: int, total: int, stale: int = 0):
    REPO_COUNT.labels("ready").set(ready - stale)
    REPO_COUNT.labels("stale").set(stale)
    REPO_COUNT.labels("missing").set(max(0, total - ready))


def start_metrics_server(port: int, host: str = "0.0.0.0"):
    return start_http_server(port, addr=host)
