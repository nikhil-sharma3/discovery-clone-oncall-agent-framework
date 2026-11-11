"""Prometheus metrics for monitoring tool, API, MCP, and DB calls."""

from flask import Response
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Histogram, generate_latest


TOOL_CALLS = Counter(
    "oncall_agent_tool_calls_total",
    "Total executed LLM tool and MCP calls",
    ["tool_name", "status"],  # status: success, failure
)

TOOL_LATENCY = Histogram(
    "oncall_agent_tool_latency_seconds",
    "Tool/MCP call latency",
    ["tool_name"],
    buckets=(0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0),
)

DB_CALLS = Counter(
    "oncall_agent_db_calls_total",
    "Total database calls",
    ["db_key", "status"],  # status: success, failure
)

DB_LATENCY = Histogram(
    "oncall_agent_db_latency_seconds",
    "Database call latency",
    ["db_key"],
    buckets=(0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0),
)

API_CALLS = Counter(
    "oncall_agent_api_calls_total",
    "Total API calls via api_tool_loader",
    ["tool_name", "status"],
)

API_LATENCY = Histogram(
    "oncall_agent_api_latency_seconds",
    "API call latency",
    ["tool_name"],
    buckets=(0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0),
)


def track_tool_call(tool_name: str, status: str, latency: float):
    TOOL_CALLS.labels(tool_name=tool_name, status=status).inc()
    TOOL_LATENCY.labels(tool_name=tool_name).observe(latency)


def track_db_call(db_key: str, status: str, latency: float):
    DB_CALLS.labels(db_key=db_key, status=status).inc()
    DB_LATENCY.labels(db_key=db_key).observe(latency)


def track_api_call(tool_name: str, status: str, latency: float):
    API_CALLS.labels(tool_name=tool_name, status=status).inc()
    API_LATENCY.labels(tool_name=tool_name).observe(latency)


def metrics_endpoint():
    return Response(generate_latest(), content_type=CONTENT_TYPE_LATEST)
