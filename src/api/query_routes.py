# pyright: reportUnusedFunction=false

import base64
import hashlib
import json
import logging
import mimetypes
import os
import queue
import re
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path

from flask import Response, jsonify, render_template, request, stream_with_context
from sqlalchemy import text

from src.agents.thread_context import (
    build_thread_query,
    compact_thread,
    thread_shared_findings,
    validated_note,
)
from src.api.query_jobs import JobCapacityError, JobConflictError, QueryJobs
from src.api.playground_conversations import PlaygroundConversations
from src.api.types import AgentFlask
from src.settings import setting

logger = logging.getLogger(__name__)

_EMPTY_TOKEN_USAGE = {
    "total_input_tokens": 0,
    "total_output_tokens": 0,
}

MAX_THREAD_MESSAGES = 80
MAX_THREAD_CHARACTERS = 120_000
MAX_PLAYGROUND_FILE_COUNT = 5
MAX_PLAYGROUND_TOTAL_FILE_BYTES = 250 * 1024 * 1024
MAX_PLAYGROUND_FILE_BYTES = MAX_PLAYGROUND_TOTAL_FILE_BYTES
MAX_PLAYGROUND_UPLOAD_BYTES = MAX_PLAYGROUND_TOTAL_FILE_BYTES + 2 * 1024 * 1024


def prepare_thread_question(body: dict) -> tuple[str, dict]:
    """Validate explicit client history; never infer or retrieve another session."""
    if (
        not isinstance(body, dict)
        or not isinstance(body.get("question"), str)
        or not body["question"].strip()
    ):
        raise ValueError("question must be a nonempty string")
    question = body["question"].strip()
    history = body.get("thread_history", [])
    if not isinstance(history, list) or len(history) > MAX_THREAD_MESSAGES:
        raise ValueError(
            f"thread_history must contain at most {MAX_THREAD_MESSAGES} messages; start a new thread"
        )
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
            raise ValueError(
                "thread_history messages require role user/assistant and nonempty content"
            )
        content = message["content"].strip()
        characters += len(content)
        transcript.append(f"[{message['role']}]: {content}")
        if (
            message["role"] == "assistant"
            and message.get("investigation_context") is not None
        ):
            notes[len(transcript) - 1] = validated_note(
                message["investigation_context"]
            )
    if characters > MAX_THREAD_CHARACTERS:
        raise ValueError(
            f"Conversation exceeds {MAX_THREAD_CHARACTERS} characters; start a new thread"
        )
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


def learning_user_statements(body: dict) -> list[str]:
    """Keep user-authored turns separate from assistant thread context for attribution."""
    statements = [
        message["content"].strip()
        for message in body.get("thread_history", [])
        if message.get("role") == "user"
    ]
    statements.append(body["question"].strip())
    return statements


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
            key: value
            for key, value in call.items()
            if key not in {"system_prompt", "input_items", "tools_available"}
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
    @app.get("/version")
    def version():
        return jsonify({"commit": os.environ.get("SERVICE_COMMIT_SHA", "unknown")})

    app.config["MAX_CONTENT_LENGTH"] = MAX_PLAYGROUND_UPLOAD_BYTES

    @app.errorhandler(413)
    def upload_too_large(_error):
        return jsonify({"error": "Uploads must total 250 MB or less."}), 413

    services = app.services
    jobs = QueryJobs(
        ttl_seconds=max(1, int(setting("PLAYGROUND_JOB_TTL_SECONDS", "1800"))),
        max_active=max(1, int(setting("PLAYGROUND_MAX_ACTIVE_JOBS", "4"))),
        max_completed=max(0, int(setting("PLAYGROUND_MAX_COMPLETED_JOBS", "100"))),
        session_factory=getattr(services, "session_factory", None),
        cleanup_interval_seconds=max(
            30, int(setting("PLAYGROUND_JOB_CLEANUP_INTERVAL_SECONDS", "300"))
        ),
    )
    app.extensions["core_query_jobs"] = jobs
    conversations = PlaygroundConversations(
        session_factory=getattr(services, "session_factory", None),
        ttl_seconds=max(
            60, int(setting("PLAYGROUND_CONVERSATION_TTL_SECONDS", "2592000"))
        ),
    )
    app.extensions["core_playground_conversations"] = conversations

    def run_query_job(payload, query_id, publish):
        uploads = [
            {
                "filename": item["filename"],
                "mime_type": item["mime_type"],
                "data": base64.b64decode(item["data"]),
            }
            for item in payload.get("uploads", [])
        ]
        try:
            result = services.agent.process_query(
                payload["question"],
                progress_callback=publish,
                user_statements=payload["user_statements"],
                user_attachments=uploads,
                prior_findings=payload["prior_findings"],
            ).to_dict()
        except Exception:
            logger.exception("[query_job] failed query_id=%s", query_id)
            raise
        conversation_id = payload.get("conversation_id")
        conversation_saved = False
        if conversation_id and isinstance(result.get("response"), str):
            messages = list(payload.get("thread_history") or [])
            user_content = payload.get("user_question", payload["question"])
            attachment_names = [item["filename"] for item in uploads]
            if attachment_names:
                user_content += "\n\nAttached files: " + ", ".join(attachment_names)
            messages.extend(
                [
                    {"role": "user", "content": user_content},
                    {
                        "role": "assistant",
                        "content": result["response"],
                        "query_id": query_id,
                        "investigation_context": result.get("investigation_context"),
                    },
                ]
            )
            try:
                conversations.save(conversation_id, messages)
                conversation_saved = True
            except Exception:
                logger.exception(
                    "[playground_conversation] failed to save conversation_id=%s",
                    conversation_id,
                )
        token_usage = result.get("token_usage") or _EMPTY_TOKEN_USAGE
        try:
            _record_query(
                app, query_id, payload["question"], result, payload.get("email")
            )
        except Exception:
            logger.exception("[audit_log] failed to record query_id=%s", query_id)
        try:
            _record_rate_limit(app, token_usage)
        except Exception:
            logger.exception(
                "[rate_limit] failed to record tokens query_id=%s", query_id
            )
        return {
            **result,
            "query_id": query_id,
            "question": payload["question"],
            "thread_context": payload["thread_context"],
            "conversation_id": conversation_id,
            "conversation_saved": conversation_saved,
            "attachment_names": [item["filename"] for item in uploads],
            "token_usage": token_usage,
        }

    jobs.register_handler("playground_query", run_query_job)

    @app.post("/query/jobs")
    def start_query_job():
        uploads = []
        if request.mimetype == "multipart/form-data":
            if (
                request.content_length
                and request.content_length > MAX_PLAYGROUND_UPLOAD_BYTES
            ):
                return jsonify({"error": "Uploads must total 250 MB or less."}), 413
            try:
                body = {
                    "question": request.form.get("question", ""),
                    "conversation_id": request.form.get("conversation_id"),
                    "thread_history": json.loads(
                        request.form.get("thread_history", "[]")
                    ),
                }
            except (TypeError, ValueError):
                return jsonify({"error": "thread_history must be valid JSON."}), 400
            files = request.files.getlist("files")
            if len(files) > MAX_PLAYGROUND_FILE_COUNT:
                return jsonify(
                    {"error": f"Attach at most {MAX_PLAYGROUND_FILE_COUNT} files."}
                ), 400
            total_size = 0
            for upload in files:
                submitted_name = (upload.filename or "").replace("\\", "/")
                filename = re.sub(
                    r"[\x00-\x1f\x7f]", "", Path(submitted_name).name
                ).strip()[:160]
                if not filename:
                    continue
                data = upload.read(MAX_PLAYGROUND_FILE_BYTES + 1)
                if len(data) > MAX_PLAYGROUND_FILE_BYTES:
                    return jsonify(
                        {
                            "error": f"{filename} is larger than the 250 MB per-file limit."
                        }
                    ), 413
                total_size += len(data)
                if total_size > MAX_PLAYGROUND_TOTAL_FILE_BYTES:
                    return jsonify({"error": "Uploads must total 250 MB or less."}), 413
                mime_type = (
                    upload.mimetype
                    or mimetypes.guess_type(filename)[0]
                    or "application/octet-stream"
                )
                uploads.append(
                    {"filename": filename, "mime_type": mime_type, "data": data}
                )
        else:
            body = request.get_json(silent=True) or {}
        try:
            question, thread_context = prepare_thread_question(body)
        except ValueError as error:
            return jsonify({"error": str(error)}), 400
        user_statements = learning_user_statements(body)
        prior_findings = thread_shared_findings(body.get("thread_history", []))
        email = request.headers.get("X-User-Email", "").strip() or None
        try:
            request_id = request.headers.get("Idempotency-Key")
            if request_id:
                request_id = str(uuid.UUID(request_id))
        except ValueError:
            return jsonify({"error": "Idempotency-Key must be a UUID"}), 400
        try:
            default_conversation_id = request_id or str(uuid.uuid4())
            conversation_id = str(
                uuid.UUID(body.get("conversation_id") or default_conversation_id)
            )
        except (TypeError, ValueError):
            return jsonify({"error": "conversation_id must be a UUID"}), 400
        fingerprint_payload = {
            "body": body,
            "conversation_id": conversation_id,
            "files": [
                {
                    "filename": item["filename"],
                    "sha256": hashlib.sha256(item["data"]).hexdigest(),
                }
                for item in uploads
            ],
        }
        fingerprint = hashlib.sha256(
            json.dumps(fingerprint_payload, sort_keys=True).encode()
        ).hexdigest()
        job_payload = {
            "question": question,
            "user_question": body["question"].strip(),
            "conversation_id": conversation_id,
            "thread_history": body.get("thread_history", []),
            "thread_context": thread_context,
            "user_statements": user_statements,
            "prior_findings": prior_findings,
            "email": email,
            "uploads": [
                {
                    "filename": item["filename"],
                    "mime_type": item["mime_type"],
                    "data": base64.b64encode(item["data"]).decode("ascii"),
                }
                for item in uploads
            ],
        }
        try:
            query_id = jobs.start(
                lambda job_id, publish: run_query_job(job_payload, job_id, publish),
                request_id,
                fingerprint,
                job_type="playground_query",
                payload=job_payload,
            )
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
                {
                    "error": "Investigation is no longer available. It may have expired; start a new query if needed."
                }
            ), 404
        response = Response(
            json.dumps(data, ensure_ascii=False, default=str),
            mimetype="application/json",
        )
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/")
    @app.get("/playground")
    def playground():
        try:
            conversations.cleanup_expired()
        except Exception:
            logger.exception("[playground_conversation] expired conversation cleanup failed")
        return render_template("playground.html", conversation_id=None)

    @app.get("/playground/<uuid:conversation_id>")
    def playground_conversation(conversation_id):
        try:
            conversations.cleanup_expired()
        except Exception:
            logger.exception("[playground_conversation] expired conversation cleanup failed")
        return render_template(
            "playground.html", conversation_id=str(conversation_id)
        )

    @app.get("/playground/api/conversations/<uuid:conversation_id>")
    def get_playground_conversation(conversation_id):
        try:
            messages = conversations.load(str(conversation_id))
        except Exception:
            logger.exception(
                "[playground_conversation] failed to load conversation_id=%s",
                conversation_id,
            )
            return jsonify({"error": "Could not load this conversation."}), 500
        if messages is None:
            return jsonify(
                {"error": "This conversation link is invalid or has expired."}
            ), 404
        response = jsonify(
            {"conversation_id": str(conversation_id), "messages": messages}
        )
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.put("/playground/api/conversations/<uuid:conversation_id>")
    def save_playground_conversation(conversation_id):
        body = request.get_json(silent=True) or {}
        messages = body.get("messages")
        if not isinstance(messages, list):
            return jsonify({"error": "messages must be a list"}), 400
        try:
            prepare_thread_question(
                {"question": "Save this conversation", "thread_history": messages}
            )
        except ValueError as error:
            return jsonify({"error": str(error)}), 400
        normalized = []
        for message in messages:
            item = {"role": message["role"], "content": message["content"].strip()}
            if message["role"] == "assistant":
                if message.get("query_id"):
                    item["query_id"] = str(message["query_id"])
                if message.get("investigation_context") is not None:
                    item["investigation_context"] = validated_note(
                        message["investigation_context"]
                    )
            normalized.append(item)
        try:
            conversations.save(str(conversation_id), normalized)
        except Exception:
            logger.exception(
                "[playground_conversation] failed to save conversation_id=%s",
                conversation_id,
            )
            return jsonify({"error": "Could not save this conversation."}), 500
        response = jsonify({"conversation_id": str(conversation_id), "saved": True})
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/health")
    @app.get("/healthz")
    @app.get("/healthy")
    def health():
        return jsonify(
            {
                "status": "ok",
                "databases": services.registry.keys(),
                "database_enabled": bool(
                    getattr(
                        getattr(services, "config", None), "database_enabled", False
                    )
                ),
            }
        )

    @app.get("/readyz")
    def ready():
        session_factory = getattr(services, "session_factory", None)
        if session_factory is not None:
            try:
                with session_factory() as session:
                    session.execute(text("SELECT 1"))
            except Exception:
                logger.warning(
                    "[readiness] shared PostgreSQL is unavailable", exc_info=True
                )
                return jsonify({"status": "not_ready", "database_enabled": True}), 503
        return jsonify(
            {
                "status": "ready",
                "database_enabled": session_factory is not None,
            }
        )

    @app.post("/query")
    def query():
        body = request.get_json(silent=True) or {}
        try:
            question, thread_context = prepare_thread_question(body)
        except ValueError as error:
            return jsonify({"error": str(error)}), 400
        user_statements = learning_user_statements(body)
        prior_findings = thread_shared_findings(body.get("thread_history", []))
        logger.debug("[query] received chars=%d", len(question))

        try:
            result = services.agent.process_query(
                question,
                user_statements=user_statements,
                prior_findings=prior_findings,
            ).to_dict()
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
                logger.exception(
                    "[rate_limit] failed to record tokens query_id=%s", query_id
                )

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
        user_statements = learning_user_statements(body)
        prior_findings = thread_shared_findings(body.get("thread_history", []))
        query_id = str(uuid.uuid4())
        email = request.headers.get("X-User-Email", "").strip() or None
        events: queue.Queue[dict] = queue.Queue()

        def publish(event: dict) -> None:
            events.put(event)

        def run_query() -> None:
            try:
                result = services.agent.process_query(
                    question,
                    progress_callback=publish,
                    user_statements=user_statements,
                    prior_findings=prior_findings,
                ).to_dict()
                token_usage = result.get("token_usage") or _EMPTY_TOKEN_USAGE
                try:
                    _record_query(app, query_id, question, result, email)
                except Exception:
                    logger.exception(
                        "[audit_log] failed to record query_id=%s", query_id
                    )
                try:
                    _record_rate_limit(app, token_usage)
                except Exception:
                    logger.exception(
                        "[rate_limit] failed to record tokens query_id=%s", query_id
                    )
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
