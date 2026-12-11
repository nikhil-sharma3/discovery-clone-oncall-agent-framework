"""API middleware for request tracking, error handling, and rate limiting."""
# pyright: reportUnusedFunction=false

import logging

from flask import g, jsonify, request

from src.api.types import AgentFlask
from src.services.llm.token_tracker import (
    bind_token_tracker,
    reset_token_tracker,
)

logger = logging.getLogger(__name__)


class _HealthCheckFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        msg = record.getMessage()
        return "/healthz" not in msg and "/healthy" not in msg


def setup_middleware(app: AgentFlask) -> None:  # noqa: C901
    logging.getLogger("werkzeug").addFilter(_HealthCheckFilter())

    services = getattr(app, "services", None)
    if services is None:
        raise RuntimeError("setup_middleware requires app.services to be initialized")

    @app.before_request
    def check_requests():
        if request.path in ("/health", "/healthz", "/healthy"):
            g.health_check = True
            return

        if request.method == "POST" and request.path in {"/query", "/query/stream"}:
            # Start a fresh tracker for every request. ContextVars persist on a
            # worker thread across requests, so reusing a prior request's tracker
            # would accumulate counts and inflate the audit row / rate limiter.
            _tracker, tracker_token = bind_token_tracker()
            g.token_tracker_token = tracker_token

        if request.method == "POST" and request.path in {
            "/query",
            "/query/stream",
            "/query/jobs",
        }:
            if (
                request.path == "/query/jobs"
                and request.mimetype == "multipart/form-data"
            ):
                estimated_chars = len(request.form.get("question", "")) + len(
                    request.form.get("thread_history", "")
                )
            else:
                estimated_chars = len(request.get_data(as_text=True) or "")
            estimated = max(50, estimated_chars // 4)
            can_proceed, usage = services.rate_limiter.can_accept_request(estimated)
            if not can_proceed:
                logger.warning(
                    "[rate_limit] rejected: %d/%d tokens",
                    usage["tokens_used_this_hour"],
                    usage["hourly_limit"],
                )
                if request.path == "/query/jobs":
                    return jsonify(
                        {
                            "error": "Token budget reached. Try again later.",
                            "rate_limited": True,
                        }
                    ), 429
                return jsonify(
                    {
                        "response": (
                            "I'm receiving too many requests right now. Please try again in a few minutes."
                        ),
                        "rate_limited": True,
                        "token_usage": usage,
                    }
                ), 200

    @app.teardown_request
    def reset_request_token_tracker(_error):
        token = getattr(g, "token_tracker_token", None)
        if token is not None:
            reset_token_tracker(token)
            g.token_tracker_token = None

    @app.after_request
    def log_non_health_requests(response):
        if not getattr(g, "health_check", False):
            log = (
                logger.debug
                if request.endpoint == "get_query_job" and response.status_code < 400
                else logger.info
            )
            log(
                "[%s] %s %s → %s",
                request.method,
                request.path,
                response.status_code,
                "OK" if response.status_code < 400 else "ERROR",
            )
        return response
