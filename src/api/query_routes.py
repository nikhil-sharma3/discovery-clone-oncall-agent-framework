# pyright: reportUnusedFunction=false

import hashlib
import json
import logging
import queue
import threading
import uuid
from datetime import datetime, timezone

from flask import Response, jsonify, render_template, request, stream_with_context

from src.agents.agent_routing_config import AGENT_CATALOG, ALLOWED_KEYS
from src.agents.thread_context import build_thread_query, compact_thread, validated_note
from src.api.query_jobs import JobCapacityError, JobConflictError, QueryJobs
from src.api.types import AgentFlask
from src.settings import setting

logger = logging.getLogger(__name__)

_EMPTY_TOKEN_USAGE = {
    "total_input_tokens": 0,
    "total_output_tokens": 0,
}

MAX_THREAD_MESSAGES = 40
MAX_THREAD_CHARACTERS = 60_000


def prepare_thread_question(body: dict) -> tuple[str, dict]:
    """Validate explicit client history; never infer or retrieve another session."""
    if not isinstance(body, dict) or not isinstance(body.get("question"), str) or not body["question"].strip():
        raise ValueError("question must be a nonempty string")
    question = body["question"].strip()
    history = body.get("thread_history", [])
    if not isinstance(history, list) or len(history) > MAX_THREAD_MESSAGES:
        raise ValueError(f"thread_history must contain at most {MAX_THREAD_MESSAGES} messages; start a new thread")
    transcript = []
    notes = {}
    characters = len(question)
    for message in history:
        if (
            not isinstance(message, dict)
            or not isinstance(message.get("role"), str)
            or message["role"] not in {"user", "assistant"}
            or not isinstance(message.get("content"), str)
            or not message["content"].strip()
        ):
            raise ValueError("thread_history messages require role user/assistant and nonempty content")
        content = message["content"].strip()
        characters += len(content)
        transcript.append(f"[{message['role']}]: {content}")
        if message["role"] == "assistant" and message.get("investigation_context") is not None:
            notes[len(transcript) - 1] = validated_note(message["investigation_context"])
    if characters > MAX_THREAD_CHARACTERS:
        raise ValueError(f"Conversation exceeds {MAX_THREAD_CHARACTERS} characters; start a new thread")
    compact, replaced = compact_thread(transcript, notes)
    context_characters = len(question) + sum(map(len, compact))
    if transcript:
        question = build_thread_query(question, transcript, notes)
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    return (
        f"Current time: {now}. Use this as the reference for relative time calculations, not as a historical cutoff. "
        f"Live reads made during this investigation are current evidence.\n\n{question}",
        {
            "previous_messages": len(history),
            "approx_context_tokens": (context_characters + 3) // 4,
            "messages_compacted": replaced,
            "original_context_tokens": (characters + 3) // 4,
        },
    )


def _requested_agent_role(body: dict) -> str | None:
    """Validate the requested agent role."""
    value = str(body.get("agent_role") or "").strip().lower()
    if not value:
        return None
    return value if value in ALLOWED_KEYS else ""


def _record_query(
    app: AgentFlask,
    query_id: str,
    question: str,
    result: dict,
    email: str | None,
) -> None:
    if getattr(app.services.audit_log, "enabled", True) is False:
        return
    token_usage = result.get("token_usage") or _EMPTY_TOKEN_USAGE
    audit_token_usage = dict(token_usage)
    audit_requests = []
    for call in token_usage.get("llm_requests", []) or []:
        audit_call = {
            key: value for key, value in call.items() if key not in {"system_prompt", "input_items", "tools_available"}
        }
        response_text = audit_call.get("response_text")
        if isinstance(response_text, str) and len(response_text) > 2000:
            audit_call["response_text"] = response_text[:2000] + "…"
        elif response_text is not None and not isinstance(response_text, str):
            audit_call["response_text"] = str(response_text)[:2000] + "…"
        audit_requests.append(audit_call)
    audit_token_usage["llm_requests"] = audit_requests
    latency = sum(step.get("latency_ms") or 0 for step in result.get("trace", []))
    app.services.audit_log.record(
        query_id=query_id,
        question=question,
        response=result.get("response", ""),
        tool_calls=result.get("tool_calls", []),
        token_usage=audit_token_usage,
        total_latency_ms=latency or None,
        email=email,
        verifications=result.get("verifications"),
    )


def _record_rate_limit(app: AgentFlask, token_usage: dict) -> None:
    tokens = int(token_usage.get("total_input_tokens", 0) or 0)
    usage = app.services.rate_limiter.record_tokens(tokens)
    logger.debug(
        "[rate_limit] recorded tokens=%d, total_this_hour=%d limit=%s",
        tokens,
        usage["tokens_used_this_hour"],
        usage["hourly_limit"],
    )


def register_query_routes(app: AgentFlask) -> None:  # noqa: C901
    services = app.services
    jobs = QueryJobs(
        ttl_seconds=max(1, int(setting("PLAYGROUND_JOB_TTL_SECONDS", "1800"))),
        max_active=max(1, int(setting("PLAYGROUND_MAX_ACTIVE_JOBS", "4"))),
    )

    @app.post("/query/jobs")
    def start_query_job():
        body = request.get_json(silent=True) or {}
        try:
            question, thread_context = prepare_thread_question(body)
        except ValueError as error:
            return jsonify({"error": str(error)}), 400
        agent_role = _requested_agent_role(body)
        if agent_role == "":
            return jsonify({"error": "agent_role must be one of: " + ", ".join(ALLOWED_KEYS)}), 400
        email = request.headers.get("X-User-Email", "").strip() or None

        def investigate(query_id, publish):
            try:
                result = services.agent.process_query(
                    question, agent_role=agent_role or None, progress_callback=publish
                ).to_dict()
            except Exception:
                logger.exception("[query_job] failed query_id=%s", query_id)
                raise
            token_usage = result.get("token_usage") or _EMPTY_TOKEN_USAGE
            try:
                _record_query(app, query_id, question, result, email)
            except Exception:
                logger.exception("[audit_log] failed to record query_id=%s", query_id)
            try:
                _record_rate_limit(app, token_usage)
            except Exception:
                logger.exception("[rate_limit] failed to record tokens query_id=%s", query_id)
            return {
                **result,
                "query_id": query_id,
                "question": question,
                "thread_context": thread_context,
                "token_usage": token_usage,
            }

        try:
            request_id = request.headers.get("Idempotency-Key")
            if request_id:
                request_id = str(uuid.UUID(request_id))
        except ValueError:
            return jsonify({"error": "Idempotency-Key must be a UUID"}), 400
        fingerprint = hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()
        try:
            query_id = jobs.start(investigate, request_id, fingerprint)
        except JobCapacityError as error:
            return jsonify({"error": str(error)}), 429, {"Retry-After": "5"}
        except JobConflictError as error:
            return jsonify({"error": str(error)}), 409
        status_url = f"/query/jobs/{query_id}"
        return (
            jsonify({"query_id": query_id, "status_url": status_url}),
            202,
            {"Location": status_url, "Cache-Control": "no-store"},
        )

    @app.get("/query/jobs/<uuid:query_id>")
    def get_query_job(query_id):
        try:
            cursor = int(request.args.get("after", "0"))
            if cursor < 0:
                raise ValueError
        except ValueError:
            return jsonify({"error": "after must be a nonnegative integer"}), 400
        data = jobs.snapshot(str(query_id), cursor)
        if data is None:
            return jsonify(
                {"error": "Investigation unavailable: it expired, the pod restarted, or this is another replica."}
            ), 404
        response = Response(json.dumps(data, ensure_ascii=False, default=str), mimetype="application/json")
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/")
    @app.get("/playground")
    def playground():
        agent_labels = {
            "pcomp": "Page Compositor",
            "gql_router": "GQL Router",
            "layout_service": "Layout",
            "auth_services": "Auth Services",
            "deployment": "Deployment",
            "launchdarkly": "LaunchDarkly",
            "atlassian": "Atlassian",
            "coralogix": "Coralogix",
            "core": "CORE coordinator",
        }
        return render_template(
            "playground.html",
            agent_roles=[{"key": key, "label": agent_labels.get(key, key)} for key in AGENT_CATALOG],
        )

    @app.get("/health")
    @app.get("/healthz")
    @app.get("/healthy")
    def health():
        return jsonify(
            {
                "status": "ok",
                "databases": services.registry.keys(),
                "database_enabled": bool(getattr(getattr(services, "config", None), "database_enabled", False)),
            }
        )

    @app.post("/query")
    def query():
        body = request.get_json(silent=True) or {}
        try:
            question, thread_context = prepare_thread_question(body)
        except ValueError as error:
            return jsonify({"error": str(error)}), 400
        agent_role = _requested_agent_role(body)
        if agent_role == "":
            return jsonify({"error": "agent_role must be one of: " + ", ".join(ALLOWED_KEYS)}), 400

        logger.debug("[query] received chars=%d", len(question))

        try:
            result = services.agent.process_query(question, agent_role=agent_role or None).to_dict()
            query_id = str(uuid.uuid4())
            token_usage = result.get("token_usage") or _EMPTY_TOKEN_USAGE

            try:
                _record_query(
                    app,
                    query_id,
                    question,
                    result,
                    request.headers.get("X-User-Email", "").strip() or None,
                )
            except Exception:
                logger.exception("[audit_log] failed to record query_id=%s", query_id)
            try:
                _record_rate_limit(app, token_usage)
            except Exception:
                logger.exception("[rate_limit] failed to record tokens query_id=%s", query_id)

            response_text = result.get("response", "")
            logger.debug(
                "[query] query_id=%s response_len=%s tool_calls=%d tokens_in=%d tokens_out=%d cache_creation=%d cache_read=%d",
                query_id,
                len(response_text) if isinstance(response_text, str) else None,
                len(result.get("tool_calls", []) or []),
                token_usage["total_input_tokens"],
                token_usage["total_output_tokens"],
                token_usage.get("total_cache_creation_input_tokens", 0) or 0,
                token_usage.get("total_cache_read_input_tokens", 0) or 0,
            )
            if not response_text:
                logger.warning(
                    "[query] empty response body for query_id=%s — result keys=%s",
                    query_id,
                    list(result),
                )

            return jsonify(
                {
                    "query_id": query_id,
                    "question": question,
                    **result,
                    "thread_context": thread_context,
                    "token_usage": token_usage,
                }
            )
        except Exception:
            logger.exception("[query] unhandled error")
            return jsonify({"error": "Internal error"}), 500

    @app.post("/query/stream")
    def stream_query():
        body = request.get_json(silent=True) or {}
        try:
            question, thread_context = prepare_thread_question(body)
        except ValueError as error:
            return jsonify({"error": str(error)}), 400
        agent_role = _requested_agent_role(body)
        if agent_role == "":
            return jsonify({"error": "agent_role must be one of: " + ", ".join(ALLOWED_KEYS)}), 400

        query_id = str(uuid.uuid4())
        email = request.headers.get("X-User-Email", "").strip() or None
        events: queue.Queue[dict] = queue.Queue()

        def publish(event: dict) -> None:
            events.put(event)

        def run_query() -> None:
            try:
                result = services.agent.process_query(
                    question,
                    agent_role=agent_role or None,
                    progress_callback=publish,
                ).to_dict()
                token_usage = result.get("token_usage") or _EMPTY_TOKEN_USAGE
                try:
                    _record_query(app, query_id, question, result, email)
                except Exception:
                    logger.exception("[audit_log] failed to record query_id=%s", query_id)
                try:
                    _record_rate_limit(app, token_usage)
                except Exception:
                    logger.exception("[rate_limit] failed to record tokens query_id=%s", query_id)
                publish(
                    {
                        "type": "complete",
                        "result": {
                            "query_id": query_id,
                            "question": question,
                            **result,
                            "thread_context": thread_context,
                            "token_usage": token_usage,
                        },
                    }
                )
            except Exception:
                logger.exception("[query_stream] failed query_id=%s", query_id)
                publish({"type": "error", "message": "Internal error"})

        threading.Thread(
            target=run_query,
            name=f"query-{query_id[:8]}",
            daemon=True,
        ).start()

        def generate_events():
            while True:
                try:
                    event = events.get(timeout=15)
                except queue.Empty:
                    yield ": keepalive\n\n"
                    continue
                yield f"data: {json.dumps(event, ensure_ascii=False, default=str)}\n\n"
                if event.get("type") in {"complete", "error"}:
                    break

        response = Response(
            stream_with_context(generate_events()),
            mimetype="text/event-stream",
        )
        response.headers["Cache-Control"] = "no-cache, no-transform"
        response.headers["X-Accel-Buffering"] = "no"
        return response

    @app.get("/rate-limit/status")
    def get_rate_limit_status():
        try:
            return jsonify(
                {
                    "enabled": bool(getattr(services.rate_limiter, "enabled", False)),
                    **services.rate_limiter.get_current_usage(),
                }
            )
        except Exception:
            logger.exception("[rate-limit/status] failed to get status")
            return jsonify({"error": "Internal error"}), 500

    @app.get("/tools")
    def list_tools():
        try:
            tools = services.agent.get_tools_info()
            return jsonify({"total": len(tools), "tools": tools})
        except Exception:
            logger.exception("[tools] failed to get tools info")
            return jsonify({"error": "Internal error"}), 500
