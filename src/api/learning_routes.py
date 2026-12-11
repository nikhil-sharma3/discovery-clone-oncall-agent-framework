# pyright: reportUnusedFunction=false

import hashlib
import json
import logging
import time
import uuid
from datetime import datetime, timezone

from flask import Response, jsonify, render_template, request

from src.agents.tools.learning_facts import (
    facts_content,
    framework_auto_approval_blocker,
    has_independent_source_evidence,
)
from src.agents.tools.learning_quality import evaluate_learning_assessment
from src.api.query_jobs import JobCapacityError, JobConflictError
from src.api.types import AgentFlask
from src.integrations.code_index_graph import cached_repositories, code_index_graph
from src.integrations.repository_sessions import (
    close_repository_session,
    resolve_snapshot,
    snapshot_reader,
)
from src.services.memory.agent_memory_postgres import KNOWLEDGE_DB_KEY
from src.services.memory.learning_repository import (
    ExistingLearning,
    LearningRevisionConflict,
)
from src.services.online_learning_control import (
    HISTORICAL_PREFILL_KEY,
    OnlineLearningControlService,
)
from src.settings import setting

logger = logging.getLogger(__name__)

_LIST_STATUSES = frozenset({"pending", "approved", "rejected"})
_UPDATE_STATUSES = frozenset({"approved", "rejected"})


def _pagination() -> tuple[int, int] | None:
    try:
        limit = min(max(int(request.args.get("limit", "50")), 1), 200)
        offset = max(int(request.args.get("offset", "0")), 0)
        return limit, offset
    except ValueError:
        return None


def register_learning_routes(app: AgentFlask) -> None:  # noqa: C901
    @app.get("/learnings/review")
    def learning_review():
        return render_template("learnings.html")

    @app.get("/learnings/graph")
    def learning_graph():
        return render_template("knowledge_graph.html")

    @app.get("/learnings/graph/code-index/repositories")
    def code_index_repositories():
        cache = getattr(
            getattr(app.services.agent, "_team", None), "_repository_cache", None
        )
        if cache is None:
            return jsonify({"error": "Repository cache is disabled."}), 503
        try:
            return jsonify({"repositories": cached_repositories(cache)})
        except Exception:
            logger.exception("[code_index] failed to list cached repositories")
            return jsonify({"error": "Could not list indexed repositories."}), 500

    @app.get("/learnings/graph/code-index/data")
    def code_index_graph_data():
        team = getattr(app.services.agent, "_team", None)
        cache = getattr(team, "_repository_cache", None)
        repo = request.args.get("repo", "").strip().removeprefix("hotstar/")
        ref = request.args.get("ref", "HEAD")
        state = {}
        if cache is None:
            return jsonify({"error": "Repository cache is disabled."}), 503
        if not repo:
            return jsonify({"error": "Select a cached repository."}), 400
        try:
            commit = resolve_snapshot(
                cache,
                getattr(team, "_repository_sessions", None),
                repo,
                ref,
                state,
                getattr(team, "_github_reader", None),
            )
            cache = snapshot_reader(cache, state, repo, commit)
            return jsonify(code_index_graph(cache, repo, commit=commit))
        except ValueError as error:
            return jsonify({"error": str(error)}), 400
        except Exception:
            logger.exception("[code_index] failed to build graph for repo=%s", repo)
            return jsonify({"error": "Could not build the code index graph."}), 500
        finally:
            close_repository_session(state)

    memory_db = app.services.memory_db_manager.get()
    jobs = app.extensions.get("core_query_jobs")
    session_factory = getattr(app.services, "session_factory", None)
    prefill_control = (
        OnlineLearningControlService(session_factory) if session_factory else None
    )
    if memory_db is None:

        def unavailable(**_params):
            return jsonify(
                {
                    "error": "Database is disabled; learning storage and approval are unavailable."
                }
            ), 503

        app.add_url_rule(
            "/learnings", "learnings_disabled", unavailable, methods=["GET", "POST"]
        )
        app.add_url_rule(
            "/learnings/<learning_id>",
            "learning_disabled",
            unavailable,
            methods=["PATCH", "DELETE"],
        )
        app.add_url_rule(
            "/learnings/<learning_id>/refinement",
            "learning_refinement_disabled",
            unavailable,
            methods=["GET", "POST"],
        )
        app.add_url_rule(
            "/learnings/<learning_id>/refinement/apply",
            "learning_refinement_apply_disabled",
            unavailable,
            methods=["POST"],
        )
        app.add_url_rule(
            "/learnings/refinement/jobs/<uuid:job_id>",
            "learning_refinement_job_disabled",
            unavailable,
            methods=["GET"],
        )
        app.add_url_rule(
            "/learnings/graph/data",
            "learning_graph_data_disabled",
            unavailable,
            methods=["GET"],
        )
        app.add_url_rule(
            "/learnings/prefill",
            "learning_prefill_disabled",
            unavailable,
            methods=["GET", "POST"],
        )
        app.add_url_rule(
            "/learnings/prefill/reset",
            "learning_prefill_reset_disabled",
            unavailable,
            methods=["POST"],
        )
        app.add_url_rule(
            "/learnings/prefill/control",
            "learning_prefill_control_disabled",
            unavailable,
            methods=["POST"],
        )
        return

    def historical_prefill_enabled() -> bool:
        return prefill_control is None or prefill_control.is_enabled(
            HISTORICAL_PREFILL_KEY
        )

    def set_historical_prefill_enabled(enabled: bool) -> dict:
        if prefill_control is None:
            raise RuntimeError(
                "Historical prefill control requires database persistence."
            )
        return prefill_control.set_enabled(enabled, HISTORICAL_PREFILL_KEY)

    def pending_learning_prefill_ids(job_id: str | None = None):
        learning_ids = []
        offset = 0
        stale_before = datetime.now(timezone.utc).timestamp() - 1800
        while True:
            page, _total = memory_db.list_learnings(
                status="pending",
                db_key=KNOWLEDGE_DB_KEY,
                limit=200,
                offset=offset,
                category="knowledge",
            )
            for item in page:
                state = (item.get("provenance") or {}).get("historical_prefill") or {}
                if state.get("status") == "complete":
                    continue
                if (
                    state.get("status") == "failed"
                    and int(state.get("attempts", 0)) >= 3
                ):
                    continue
                if state.get("status") == "processing" and state.get("job_id"):
                    if state.get("job_id") == job_id:
                        learning_ids.append(item["memory_id"])
                        continue
                    if int(state.get("attempts", 0)) >= 3:
                        continue
                    if state.get("job_id") and state.get("updated_at"):
                        try:
                            if (
                                datetime.fromisoformat(state["updated_at"]).timestamp()
                                >= stale_before
                            ):
                                continue
                        except (TypeError, ValueError):
                            pass
                learning_ids.append(item["memory_id"])
            if len(page) < 200:
                break
            offset += len(page)
        return learning_ids

    def run_learning_refinement(payload, job_id, publish):
        learning_id = payload["learning_id"]
        try:
            learning = memory_db.get_learning_for_refinement(learning_id)
            if learning is None or learning["status"] not in {"pending", "approved"}:
                return {"error": "This learning is no longer available for discussion."}
            original_status = learning["status"]
            result = app.services.agent.refine_learning(
                learning,
                payload["messages"],
                payload["message"],
                progress_callback=publish,
            )
            proposal = result.get("proposal")
            proposal_metadata = (
                proposal.get("metadata") if isinstance(proposal, dict) else None
            )
            if not (
                isinstance(proposal_metadata, dict)
                and proposal_metadata.get("evidence_checked") is True
                and has_independent_source_evidence(proposal_metadata.get("facts"))
            ):
                proposal = None
            try:
                app.services.rate_limiter.record_tokens(result.get("input_tokens", 0))
            except Exception:
                logger.exception(
                    "[learnings] failed to record refinement token usage for %s",
                    learning_id,
                )
            revision = memory_db.save_learning_refinement_turn(
                learning_id,
                expected_revision=payload["revision"],
                user_message=payload["message"],
                assistant_message=result["reply"],
                proposal=proposal,
            )
            updated = memory_db.get_learning_for_refinement(learning_id)
            auto_applied = False
            auto_apply_error = None
            auto_approved = False
            auto_approval_reason = None
            if (
                payload.get("verify_user_submission")
                and original_status == "pending"
                and proposal is not None
            ):
                proposal_metadata = proposal.get("metadata") or {}
                proposal_facts = proposal_metadata.get("facts") or []
                blocker = framework_auto_approval_blocker(proposal_facts)
                if blocker:
                    auto_approval_reason = blocker
                else:
                    config = getattr(app.services.agent, "_config", None)
                    assessment, quality_reason = evaluate_learning_assessment(
                        getattr(
                            getattr(app.services.agent, "_team", None), "_llm", None
                        ),
                        proposal.get("title", ""),
                        facts_content(proposal_facts),
                        proposal.get("when_to_use", ""),
                        model_id=getattr(
                            getattr(config, "llm", None), "knowledge_model_id", ""
                        ),
                        category=proposal.get("category", "knowledge"),
                    )
                    if assessment != "verified":
                        auto_approval_reason = quality_reason
                    else:
                        try:
                            applied = memory_db.apply_learning_refinement(
                                learning_id,
                                expected_revision=revision,
                                proposal_id=f"r{revision}",
                            )
                            if applied is None:
                                auto_approval_reason = (
                                    "verified proposal could not be applied"
                                )
                            else:
                                approved = memory_db.update_learning_status(
                                    learning_id,
                                    "approved",
                                    approval_source="framework",
                                )
                                auto_approved = bool(approved)
                                if not auto_approved:
                                    auto_approval_reason = (
                                        "learning could not be marked approved"
                                    )
                        except (
                            LearningRevisionConflict,
                            ExistingLearning,
                            ValueError,
                        ) as error:
                            auto_approval_reason = str(error)
            if (
                original_status == "approved"
                and updated["status"] == "approved"
                and proposal is not None
            ):
                try:
                    applied = memory_db.apply_learning_refinement(
                        learning_id,
                        expected_revision=revision,
                        proposal_id=f"r{revision}",
                    )
                    auto_applied = applied is not None
                except (
                    LearningRevisionConflict,
                    ExistingLearning,
                    ValueError,
                ) as error:
                    auto_apply_error = str(error)
            updated = memory_db.get_learning_for_refinement(learning_id)
            return {
                "revision": updated["refinement"]["revision"],
                "auto_applied": auto_applied,
                "auto_apply_error": auto_apply_error,
                "auto_approved": auto_approved,
                "auto_approval_reason": auto_approval_reason,
                **updated["refinement"],
            }
        except (LearningRevisionConflict, LookupError, ValueError) as error:
            return {"error": f"{error} (request ID: {job_id})"}
        except Exception:
            logger.exception(
                "[learnings] CORE refinement failed learning_id=%s request_id=%s",
                learning_id,
                job_id,
            )
            return {
                "error": (
                    "CORE could not complete the discussion. Your pending learning is unchanged. "
                    f"Reference ID: {job_id}."
                )
            }

    if jobs is not None:
        jobs.register_handler("learning_refinement", run_learning_refinement)

        def run_historical_learning_prefill(payload, job_id, publish):
            audit_log = app.services.audit_log
            team = getattr(app.services.agent, "_team", None)
            if team is None or not hasattr(
                audit_log, "claim_historical_learning_prefill"
            ):
                return {"error": "Historical learning sources are unavailable."}

            job_started_at = payload["job_started_at"]
            result = {
                "historical_processed": 0,
                "historical_saved": 0,
                "historical_auto_approved": 0,
                "tokens_used": 0,
                "historical_skipped": 0,
                "historical_failed": 0,
                "paused_for_budget": False,
                "pending_reviewed": 0,
                "pending_auto_approved": 0,
                "pending_still_pending": 0,
                "pending_failed": 0,
            }

            def pause_if_requested() -> bool:
                if historical_prefill_enabled():
                    return False
                audit_log.defer_historical_learning_prefill_for_job(job_id)
                memory_db.release_historical_learning_prefill_claims(job_id)
                result["paused_by_user"] = True
                publish(
                    {
                        "type": "progress",
                        "stage": "paused",
                        "message": "Prefill paused after the current learning. Resume to continue.",
                    }
                )
                return True

            if pause_if_requested():
                return result
            pending_ids = (
                pending_learning_prefill_ids(job_id)
                if payload.get("include_pending", True)
                else []
            )
            historical_total = audit_log.historical_learning_prefill_counts(
                before=datetime.fromisoformat(job_started_at)
            )["eligible"]
            total_steps = historical_total + len(pending_ids)
            publish(
                {
                    "type": "progress",
                    "stage": "historical_audits",
                    "current": 0,
                    "total": total_steps,
                    "message": (
                        f"Starting {historical_total} historical investigations and "
                        f"{len(pending_ids)} pending learnings, one at a time"
                    ),
                }
            )
            while True:
                if pause_if_requested():
                    break
                record = audit_log.claim_historical_learning_prefill(
                    job_started_at=job_started_at, job_id=job_id
                )
                if record is None:
                    break
                completed = result["historical_processed"] + result["pending_reviewed"]
                if completed:
                    publish(
                        {
                            "type": "progress",
                            "stage": "historical_audits",
                            "current": completed,
                            "total": total_steps,
                            "message": f"Waiting 5 seconds before item {completed + 1} of {total_steps}",
                        }
                    )
                    time.sleep(5)
                query_id = record["query_id"]
                try:
                    calls = []
                    for call in record.get("tool_calls", []):
                        if (
                            not isinstance(call, dict)
                            or call.get("success") is not True
                        ):
                            continue
                        output = call.get("output")
                        if not isinstance(output, str):
                            output = json.dumps(output, ensure_ascii=False, default=str)
                        calls.append(
                            {
                                "tool": call.get("tool", ""),
                                "input": call.get("input") or {},
                                "output": output,
                                "status": "succeeded",
                                "internal": bool(call.get("internal")),
                                "dedup": bool(call.get("dedup")),
                            }
                        )
                    estimated_tokens = max(
                        50,
                        len(
                            json.dumps(
                                {
                                    "question": record.get("question", ""),
                                    "response": record.get("response", ""),
                                    "tool_calls": calls,
                                },
                                ensure_ascii=False,
                            )
                        )
                        // 4,
                    )
                    can_proceed, _usage = app.services.rate_limiter.can_accept_request(
                        estimated_tokens
                    )
                    if not can_proceed:
                        audit_log.defer_historical_learning_prefill(query_id)
                        result["paused_for_budget"] = True
                        break
                    finding = team.prefill_historical_investigation(
                        record.get("question", ""),
                        record.get("response", ""),
                        calls,
                    )
                    audit_log.finish_historical_learning_prefill(
                        query_id, result=finding
                    )
                    result["historical_processed"] += 1
                    result["historical_saved"] += int(finding.get("saved", 0))
                    result["historical_auto_approved"] += int(
                        finding.get("approved", 0)
                    )
                    input_tokens = int(finding.get("input_tokens", 0) or 0)
                    result["tokens_used"] += input_tokens
                    if input_tokens:
                        try:
                            app.services.rate_limiter.record_tokens(input_tokens)
                        except Exception:
                            logger.exception(
                                "[learning_prefill] failed to record token usage"
                            )
                    if finding.get("outcome") == "no_usable_evidence":
                        result["historical_skipped"] += 1
                except Exception as error:
                    audit_log.finish_historical_learning_prefill(
                        query_id,
                        result={"outcome": "review_failed"},
                        error=type(error).__name__,
                    )
                    result["historical_processed"] += 1
                    result["historical_failed"] += 1
                    logger.exception(
                        "[learning_prefill] historical query failed query_id=%s",
                        query_id,
                    )
                publish(
                    {
                        "type": "progress",
                        "stage": "historical_audits",
                        "current": result["historical_processed"],
                        "total": total_steps,
                        "message": (
                            f"Historical investigation {result['historical_processed']} of {historical_total}: "
                            f"{result['historical_saved']} learnings saved so far"
                        ),
                    }
                )

            if payload.get("include_pending", True) and not result["paused_for_budget"]:
                for index, learning_id in enumerate(pending_ids, start=1):
                    if pause_if_requested():
                        break
                    learning = memory_db.get_learning_for_refinement(learning_id)
                    if learning is None or learning.get("status") != "pending":
                        continue
                    refinement = learning.get("refinement") or {}
                    estimate = max(
                        50,
                        (
                            len(learning.get("content", ""))
                            + len(learning.get("title", ""))
                        )
                        // 4,
                    )
                    can_proceed, _usage = app.services.rate_limiter.can_accept_request(
                        estimate
                    )
                    if not can_proceed:
                        result["paused_for_budget"] = True
                        break
                    if not memory_db.claim_historical_learning_prefill(
                        learning_id,
                        revision=int(refinement.get("revision", 0)),
                        job_id=job_id,
                    ):
                        continue
                    completed = (
                        result["historical_processed"] + result["pending_reviewed"]
                    )
                    if completed:
                        publish(
                            {
                                "type": "progress",
                                "stage": "pending_learnings",
                                "current": completed,
                                "total": total_steps,
                                "message": f"Waiting 5 seconds before item {completed + 1} of {total_steps}",
                            }
                        )
                        time.sleep(5)
                    pending_result = None
                    provenance = learning.get("provenance") or {}
                    stored_facts = provenance.get("facts") or []
                    if provenance.get(
                        "evidence_checked"
                    ) is True and has_independent_source_evidence(stored_facts):
                        blocker = framework_auto_approval_blocker(stored_facts)
                        if blocker is None:
                            config = getattr(app.services.agent, "_config", None)
                            assessment, _reason = evaluate_learning_assessment(
                                getattr(
                                    getattr(app.services.agent, "_team", None),
                                    "_llm",
                                    None,
                                ),
                                learning.get("title", ""),
                                facts_content(stored_facts),
                                learning.get("when_to_use", ""),
                                model_id=getattr(
                                    getattr(config, "llm", None),
                                    "knowledge_model_id",
                                    "",
                                ),
                                category=learning.get("category", "knowledge"),
                            )
                            if assessment == "verified":
                                try:
                                    approved = memory_db.update_learning_status(
                                        learning_id,
                                        "approved",
                                        approval_source="framework",
                                    )
                                except (ValueError, LookupError):
                                    approved = False
                                    logger.exception(
                                        "[learning_prefill] existing facts could not be approved id=%s",
                                        learning_id,
                                    )
                                if approved:
                                    pending_result = {"auto_approved": True}
                    if pending_result is None:
                        pending_result = run_learning_refinement(
                            {
                                "learning_id": learning_id,
                                "revision": int(refinement.get("revision", 0)),
                                "messages": refinement.get("messages", []),
                                "message": (
                                    "Re-check this historical pending learning against its independent source evidence. "
                                    "Investigate material gaps with read-only tools. Propose a source-supported "
                                    "observation only when verified; retain unsupported, conflicting, or uncertain "
                                    "claims as pending and explain why."
                                ),
                                "verify_user_submission": True,
                            },
                            job_id,
                            publish,
                        )
                    result["pending_reviewed"] += 1
                    if pending_result.get("error"):
                        result["pending_failed"] += 1
                    elif pending_result.get("auto_approved"):
                        result["pending_auto_approved"] += 1
                    else:
                        result["pending_still_pending"] += 1
                    checked = memory_db.get_learning_for_refinement(learning_id)
                    memory_db.finish_historical_learning_prefill(
                        learning_id,
                        revision=int(
                            ((checked or {}).get("refinement") or {}).get("revision", 0)
                        ),
                        approved=bool(checked and checked.get("status") == "approved"),
                        error="verification failed"
                        if pending_result.get("error")
                        else None,
                    )
                    publish(
                        {
                            "type": "progress",
                            "stage": "pending_learnings",
                            "current": result["historical_processed"]
                            + result["pending_reviewed"],
                            "total": total_steps,
                            "message": (
                                f"Pending learning {index} of {len(pending_ids)} checked"
                            ),
                        }
                    )
            return result

        jobs.register_handler(
            "historical_learning_prefill", run_historical_learning_prefill
        )

    @app.get("/learnings/prefill")
    def historical_learning_prefill_status():
        try:
            audit_counts = app.services.audit_log.historical_learning_prefill_counts()
            return jsonify(
                {
                    "historical_investigations": audit_counts["eligible"],
                    "historical_rows_retained": audit_counts["retained"],
                    "pending_learnings": len(pending_learning_prefill_ids()),
                    "audit_retention_days": max(
                        1, min(int(setting("DB_AUDIT_RETENTION_DAYS", "14")), 3650)
                    ),
                    "enabled": historical_prefill_enabled(),
                }
            )
        except Exception:
            logger.exception("[learning_prefill] failed to count historical sources")
            return jsonify(
                {"error": "Could not inspect historical learning sources."}
            ), 503

    @app.post("/learnings/prefill/control")
    def set_historical_learning_prefill_control():
        body = request.get_json(silent=True) or {}
        enabled = body.get("enabled") if isinstance(body, dict) else None
        if not isinstance(enabled, bool):
            return jsonify({"error": "enabled must be a boolean."}), 400
        try:
            return jsonify(set_historical_prefill_enabled(enabled))
        except Exception:
            logger.exception("[learning_prefill] failed to update pause state")
            return jsonify({"error": "Could not update historical prefill state."}), 500

    @app.post("/learnings/prefill/reset")
    def reset_historical_learning_prefill():
        try:
            result = memory_db.clear_learning_refinements_and_requeue_pending()
            return jsonify(result)
        except ValueError as error:
            if "still processing a learning" in str(error):
                if prefill_control is None:
                    return jsonify({"error": str(error)}), 409
                try:
                    set_historical_prefill_enabled(False)
                except Exception:
                    logger.exception("[learning_prefill] could not pause before reset")
                    return jsonify(
                        {"error": "Could not pause historical prefill before reset."}
                    ), 503
                return jsonify(
                    {
                        "paused": True,
                        "enabled": False,
                        "message": (
                            "Pause requested. The current learning will finish; "
                            "retry the reset after prefill stops."
                        ),
                    }
                ), 202
            return jsonify({"error": str(error)}), 409
        except Exception:
            logger.exception(
                "[learning_prefill] failed to reset pending learning reviews"
            )
            return jsonify(
                {"error": "Could not reset learning reviews for prefill."}
            ), 500

    @app.post("/learnings/prefill")
    def start_historical_learning_prefill():
        if jobs is None or not hasattr(
            app.services.audit_log, "claim_historical_learning_prefill"
        ):
            return jsonify(
                {"error": "Historical learning prefill is unavailable."}
            ), 503
        if not historical_prefill_enabled():
            return jsonify(
                {"error": "Historical prefill is paused. Resume it to continue."}
            ), 409
        try:
            request_id = request.headers.get("Idempotency-Key")
            if request_id:
                request_id = str(uuid.UUID(request_id))
        except ValueError:
            return jsonify({"error": "Idempotency-Key must be a UUID"}), 400
        job_started_at = datetime.now(timezone.utc).isoformat()
        fingerprint = hashlib.sha256(
            b"historical-learning-prefill:v1:audits-and-pending"
        ).hexdigest()
        job_payload = {
            "job_started_at": job_started_at,
            "include_pending": True,
        }
        try:
            query_id = jobs.start(
                None,
                request_id,
                fingerprint,
                job_type="historical_learning_prefill",
                payload=job_payload,
                exclusive=True,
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

    @app.get("/learnings/graph/data")
    def learning_graph_data():
        try:
            snapshot = memory_db.knowledge_graph_snapshot(
                db_key=KNOWLEDGE_DB_KEY,
                limit=2000,
                max_nodes=250,
                max_edges=500,
            )
            return jsonify(snapshot)
        except Exception:
            logger.exception("[learnings] failed to build knowledge graph snapshot")
            return jsonify({"error": "Internal error"}), 500

    @app.post("/learnings")
    def create_learning():
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return jsonify({"error": "A JSON object is required"}), 400
        statement = body.get("statement")
        if not isinstance(statement, str) or not 15 <= len(statement.strip()) <= 480:
            return jsonify({"error": "statement must contain 15–480 characters"}), 400
        statement = statement.strip()
        title = body.get("title")
        if title is None or (isinstance(title, str) and not title.strip()):
            title = statement[:157].rstrip() + ("…" if len(statement) > 160 else "")
        if not isinstance(title, str) or len(title.strip()) > 160:
            return jsonify({"error": "title must contain at most 160 characters"}), 400
        title = title.strip()
        category = body.get("category", "general")
        when_to_use = body.get("when_to_use", "")
        if not isinstance(category, str) or not 1 <= len(category.strip()) <= 50:
            return jsonify({"error": "category must contain 1–50 characters"}), 400
        if category.strip().casefold() == "tool_usage":
            return jsonify(
                {"error": "This learning category is no longer available."}
            ), 422
        if not isinstance(when_to_use, str) or len(when_to_use) > 300:
            return jsonify(
                {"error": "when_to_use must contain at most 300 characters"}
            ), 400
        if jobs is None:
            return jsonify(
                {"error": "Background refinement service is unavailable."}
            ), 503
        can_proceed, usage = app.services.rate_limiter.can_accept_request(
            max(50, len(statement) // 4)
        )
        if not can_proceed:
            return jsonify(
                {
                    "error": "Token budget reached. Try again later.",
                    "rate_limited": True,
                    "tokens_used_this_hour": usage.get("tokens_used_this_hour"),
                    "hourly_limit": usage.get("hourly_limit"),
                }
            ), 429
        try:
            request_id = request.headers.get("Idempotency-Key")
            if request_id:
                request_id = str(uuid.UUID(request_id))
        except ValueError:
            return jsonify({"error": "Idempotency-Key must be a UUID"}), 400

        fact = {
            "kind": "inference",
            "statement": "User-reported: " + statement,
            "evidence": [
                {
                    "tool": "user_query",
                    "quote": statement,
                    "location": "user_query",
                    "source": {
                        "kind": "user_provided_claim",
                        "status": "unverified_pending_review",
                        "message_index": 0,
                    },
                }
            ],
        }
        job_payload = {
            "revision": 0,
            "message": (
                "Run a first-pass refinement and verification of this user-submitted learning. "
                "Treat the claim as a hypothesis "
                "and check relevant authoritative sources independently. If a source confirms it, propose a "
                "concise reusable observation with exact source citations. If no source confirms it or sources "
                "conflict, preserve it as an explicitly user-reported inference and explain the gap."
            ),
            "messages": [],
            "verify_user_submission": True,
        }
        fingerprint = hashlib.sha256(
            json.dumps(
                {
                    "statement": statement,
                    "title": title,
                    "category": category.strip(),
                    "when_to_use": when_to_use,
                },
                sort_keys=True,
            ).encode()
        ).hexdigest()
        learning_id = None
        existing_status = None
        try:
            learning_id = memory_db.save_learning(
                title,
                "User-reported: " + statement,
                category.strip(),
                "agent",
                when_to_use.strip(),
                facts=[fact],
            )
        except ExistingLearning as error:
            if error.status != "pending":
                return jsonify(
                    {
                        "error": str(error),
                        "memory_id": error.memory_id,
                        "status": error.status,
                    }
                ), 409
            # Reuse the existing pending record so a retried POST with the same
            # idempotency key can return the durable first-pass job.
            learning_id = error.memory_id
            existing_status = error.status
        except ValueError as error:
            return jsonify({"error": str(error)}), 422
        except Exception:
            logger.exception("[learnings] failed to persist user-submitted learning")
            return jsonify({"error": "Could not create the learning."}), 500
        try:
            job_payload["learning_id"] = learning_id
            query_id = jobs.start(
                lambda job_id, publish: run_learning_refinement(
                    job_payload, job_id, publish
                ),
                request_id,
                fingerprint,
                job_type="learning_refinement",
                payload=job_payload,
            )
        except JobCapacityError as error:
            if learning_id and not existing_status:
                memory_db.delete_learning(learning_id)
            return jsonify({"error": str(error)}), 429, {"Retry-After": "5"}
        except JobConflictError as error:
            if learning_id and not existing_status:
                memory_db.delete_learning(learning_id)
            return jsonify({"error": str(error)}), 409
        except ValueError as error:
            if learning_id and not existing_status:
                memory_db.delete_learning(learning_id)
            return jsonify({"error": str(error)}), 422
        except Exception:
            if learning_id and not existing_status:
                memory_db.delete_learning(learning_id)
            logger.exception("[learnings] failed to create learning")
            return jsonify({"error": "Could not create the learning."}), 500
        status_url = f"/learnings/refinement/jobs/{query_id}"
        return (
            jsonify(
                {
                    "memory_id": learning_id,
                    "query_id": query_id,
                    "status_url": status_url,
                    "status": "pending",
                }
            ),
            202,
            {"Location": status_url, "Cache-Control": "no-store"},
        )

    @app.get("/learnings")
    def list_learnings():
        status = request.args.get("status", "").strip() or None
        db_key = request.args.get("db_key", "").strip() or None
        if status and status not in _LIST_STATUSES:
            return jsonify(
                {"error": "status must be 'pending', 'approved', or 'rejected'"}
            ), 400
        pagination = _pagination()
        if pagination is None:
            return jsonify({"error": "limit and offset must be integers"}), 400
        limit, offset = pagination

        try:
            list_options = {
                "status": status,
                "db_key": db_key,
                "limit": limit,
                "offset": offset,
            }
            learnings, total = memory_db.list_learnings(
                **list_options,
            )
            return jsonify(
                {
                    "status": status,
                    "category": "knowledge",
                    "db_key": db_key,
                    "limit": limit,
                    "offset": offset,
                    "total": total,
                    "count": len(learnings),
                    "learnings": learnings,
                }
            )
        except Exception:
            logger.exception("[learnings] failed to list learnings")
            return jsonify({"error": "Internal error"}), 500

    @app.get("/learnings/<learning_id>/refinement")
    def get_learning_refinement(learning_id: str):
        try:
            learning = memory_db.get_learning_for_refinement(learning_id)
            if learning is None:
                return jsonify({"error": f"Learning not found: {learning_id}"}), 404
            return jsonify(
                {
                    "memory_id": learning["memory_id"],
                    "status": learning["status"],
                    **learning["refinement"],
                }
            )
        except Exception:
            logger.exception(
                "[learnings] failed to load refinement chat for %s", learning_id
            )
            return jsonify({"error": "Could not load the learning discussion."}), 500

    @app.post("/learnings/<learning_id>/refinement")
    def refine_learning(learning_id: str):
        body = request.get_json(silent=True) or {}
        if not isinstance(body, dict):
            return jsonify({"error": "A JSON object is required"}), 400
        message = body.get("message")
        expected_revision = body.get("revision")
        if not isinstance(message, str) or not message.strip() or len(message) > 2000:
            return jsonify({"error": "message must contain 1–2000 characters"}), 400
        if (
            not isinstance(expected_revision, int)
            or isinstance(expected_revision, bool)
            or expected_revision < 0
        ):
            return jsonify({"error": "revision must be a nonnegative integer"}), 400

        try:
            learning = memory_db.get_learning_for_refinement(learning_id)
            if learning is None:
                return jsonify({"error": f"Learning not found: {learning_id}"}), 404
            if learning["status"] not in {"pending", "approved"}:
                return jsonify(
                    {"error": "Only pending or approved learnings can be refined."}
                ), 409
            estimate_text = message + "".join(
                str(item.get("content") or "")
                for item in learning["refinement"]["messages"]
            )
            can_proceed, usage = app.services.rate_limiter.can_accept_request(
                max(50, len(estimate_text) // 4)
            )
            if not can_proceed:
                return jsonify(
                    {
                        "error": "Token budget reached. Try again later.",
                        "rate_limited": True,
                        "tokens_used_this_hour": usage.get("tokens_used_this_hour"),
                        "hourly_limit": usage.get("hourly_limit"),
                    }
                ), 429
            if jobs is None:
                return jsonify(
                    {"error": "Background discussion service is unavailable."}
                ), 503
            try:
                request_id = request.headers.get("Idempotency-Key")
                if request_id:
                    request_id = str(uuid.UUID(request_id))
            except ValueError:
                return jsonify({"error": "Idempotency-Key must be a UUID"}), 400
            fingerprint = hashlib.sha256(
                json.dumps(
                    {
                        "learning_id": learning_id,
                        "revision": expected_revision,
                        "message": message.strip(),
                    },
                    sort_keys=True,
                ).encode()
            ).hexdigest()

            try:
                job_payload = {
                    "learning_id": learning_id,
                    "revision": expected_revision,
                    "message": message.strip(),
                    "messages": learning["refinement"]["messages"],
                }
                query_id = jobs.start(
                    lambda job_id, publish: run_learning_refinement(
                        job_payload, job_id, publish
                    ),
                    request_id,
                    fingerprint,
                    job_type="learning_refinement",
                    payload=job_payload,
                )
            except JobCapacityError as error:
                return jsonify({"error": str(error)}), 429, {"Retry-After": "5"}
            except JobConflictError as error:
                return jsonify({"error": str(error)}), 409
            status_url = f"/learnings/refinement/jobs/{query_id}"
            return (
                jsonify({"query_id": query_id, "status_url": status_url}),
                202,
                {"Location": status_url, "Cache-Control": "no-store"},
            )
        except LearningRevisionConflict as error:
            return jsonify({"error": str(error)}), 409
        except LookupError as error:
            return jsonify({"error": str(error)}), 404
        except ValueError as error:
            return jsonify({"error": str(error)}), 422
        except Exception:
            logger.exception("[learnings] CORE refinement failed for %s", learning_id)
            return (
                jsonify(
                    {
                        "error": "CORE could not complete the refinement. The learning is unchanged."
                    }
                ),
                500,
            )

    @app.get("/learnings/refinement/jobs/<uuid:job_id>")
    def get_learning_refinement_job(job_id):
        if jobs is None:
            return jsonify(
                {"error": "Background discussion service is unavailable."}
            ), 503
        try:
            cursor = int(request.args.get("after", "0"))
            if cursor < 0:
                raise ValueError
        except ValueError:
            return jsonify({"error": "after must be a nonnegative integer"}), 400
        snapshot = jobs.snapshot(str(job_id), cursor)
        if snapshot is None:
            return jsonify(
                {"error": "Discussion unavailable: it expired or this pod restarted."}
            ), 404
        response = Response(
            json.dumps(snapshot, ensure_ascii=False, default=str),
            mimetype="application/json",
        )
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.post("/learnings/<learning_id>/refinement/apply")
    def apply_learning_refinement(learning_id: str):
        body = request.get_json(silent=True) or {}
        if not isinstance(body, dict):
            return jsonify({"error": "A JSON object is required"}), 400
        expected_revision = body.get("revision")
        proposal_id = body.get("proposal_id")
        if (
            not isinstance(expected_revision, int)
            or isinstance(expected_revision, bool)
            or expected_revision < 0
        ):
            return jsonify({"error": "revision must be a nonnegative integer"}), 400
        if proposal_id is not None and (
            not isinstance(proposal_id, str) or not proposal_id or len(proposal_id) > 32
        ):
            return jsonify({"error": "proposal_id must be a nonempty string"}), 400
        try:
            learning = memory_db.apply_learning_refinement(
                learning_id,
                expected_revision=expected_revision,
                proposal_id=proposal_id,
            )
            if learning is None:
                return jsonify({"error": f"Learning not found: {learning_id}"}), 404
            return jsonify(
                {
                    "memory_id": learning["memory_id"],
                    "title": learning["title"],
                    "status": learning["status"],
                    "revision": learning["refinement"]["revision"],
                    "message": (
                        "Correction applied. The learning remains approved."
                        if learning["status"] == "approved"
                        else "Revision applied. The learning is still pending approval."
                    ),
                }
            )
        except LearningRevisionConflict as error:
            return jsonify({"error": str(error)}), 409
        except ExistingLearning as error:
            return jsonify({"error": str(error)}), 409
        except ValueError as error:
            return jsonify({"error": str(error)}), 422
        except Exception:
            logger.exception(
                "[learnings] failed to apply refinement for %s", learning_id
            )
            return jsonify({"error": "Could not apply the suggested revision."}), 500

    @app.patch("/learnings/<learning_id>")
    def update_learning(learning_id: str):
        status = ((request.get_json(silent=True) or {}).get("status") or "").strip()
        if not status:
            return jsonify({"error": "status is required"}), 400
        if status not in _UPDATE_STATUSES:
            return jsonify({"error": "status must be 'approved' or 'rejected'"}), 400

        try:
            if not memory_db.update_learning_status(learning_id, status):
                return jsonify({"error": f"Learning not found: {learning_id}"}), 404
            if status == "rejected":
                logger.info("[learnings] rejected learning deleted: id=%s", learning_id)
            else:
                logger.info("[learnings] updated: id=%s status=%s", learning_id, status)
            return jsonify(
                {
                    "memory_id": learning_id,
                    "status": status,
                    "message": (
                        "Learning rejected and deleted"
                        if status == "rejected"
                        else "Learning approved"
                    ),
                }
            )
        except ValueError as error:
            return jsonify({"error": str(error)}), 400
        except Exception:
            logger.exception("[learnings] failed to update learning %s", learning_id)
            return jsonify({"error": "Internal error"}), 500

    @app.delete("/learnings/<learning_id>")
    def delete_learning(learning_id: str):
        try:
            if not memory_db.delete_learning(learning_id):
                return jsonify({"error": f"Learning not found: {learning_id}"}), 404
            logger.info("[learnings] deleted: id=%s", learning_id)
            return jsonify({"message": "Learning deleted", "memory_id": learning_id})
        except Exception:
            logger.exception("[learnings] failed to delete learning %s", learning_id)
            return jsonify({"error": "Internal error"}), 500
