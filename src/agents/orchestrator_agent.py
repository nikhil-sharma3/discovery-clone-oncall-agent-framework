from __future__ import annotations

import base64
import logging
import time
from typing import Any

from src.agents.agent_context import AgentContext
from src.agents.agent_team import AgentTeam
from src.agents.conversation import social_reply
from src.agents.core_coordinator import CoreCoordinator
from src.agents.db_registry import DBRegistry
from src.agents.learning_refinement import refine_learning as run_learning_refinement
from src.agents.query_result import QueryResult
from src.agents.research_policy import allows_external_documentation
from src.agents.shared_findings import restore_shared_findings, shared_findings
from src.agents.thread_context import investigation_note
from src.config import Config
from src.integrations.mcp_auth import append_authentication_note, authentication_notes
from src.integrations.read_only_mcp_client import _store_mcp_content
from src.integrations.repository_sessions import close_repository_session
from src.llm.progress import ProgressCallback, report_progress
from src.services.audit.capture import compact_tool_calls
from src.services.llm.token_tracker import get_token_tracker, token_tracker_scope
from src.services.metrics import QUERY_IN_PROGRESS, record_query

logger = logging.getLogger(__name__)


class OrchestratorAgent:
    def __init__(
        self,
        *,
        config: Config,
        registry: DBRegistry,
        llm: Any,
        memory_db: Any,
    ):
        self._config = config
        self._team = AgentTeam(
            config=config,
            registry=registry,
            llm=llm,
            memory_db=memory_db,
        )
        self._core = CoreCoordinator(
            config=config,
            llm=llm,
            team=self._team,
        )

    def refine_learning(
        self,
        learning: dict[str, Any],
        messages: list[dict[str, str]],
        reviewer_message: str,
        progress_callback: ProgressCallback | None = None,
    ) -> dict[str, Any]:
        """Run a read-only CORE discussion for one pending learning proposal."""
        return run_learning_refinement(
            core=self._core,
            config=self._config,
            team=self._team,
            learning=learning,
            messages=messages,
            reviewer_message=reviewer_message,
            progress_callback=progress_callback,
        )

    def process_query(
        self,
        query: str,
        *,
        progress_callback: ProgressCallback | None = None,
        user_statements: list[str] | None = None,
        user_attachments: list[dict[str, Any]] | None = None,
        prior_findings: list[dict[str, Any]] | None = None,
    ) -> QueryResult:
        """Process a query with an isolated tracker when the caller has none.

        CORE plans, coordinates, reconciles the evidence, and prepares the answer.
        """
        with token_tracker_scope() as tracker:
            before = tracker.get_totals()
            started, result = time.monotonic(), None
            QUERY_IN_PROGRESS.inc()
            try:
                result = self._process_query(
                    query,
                    progress_callback=progress_callback,
                    user_statements=user_statements,
                    user_attachments=user_attachments,
                    prior_findings=prior_findings,
                )
                return result
            finally:
                usage = {
                    key: max(0, value - before.get(key, 0))
                    for key, value in tracker.get_totals().items()
                    if key != "llm_requests"
                }
                QUERY_IN_PROGRESS.dec()
                record_query(
                    usage,
                    int(
                        (result.get("collaboration", {}) if result else {}).get(
                            "rounds_used", 0
                        )
                    ),
                    "error" if result is None or result.get("error") else "success",
                    time.monotonic() - started,
                )
                logger.info(
                    "Investigation finished status=%s elapsed_ms=%d tokens_in=%d tokens_out=%d rounds=%d",
                    "error" if result is None or result.get("error") else "success",
                    (time.monotonic() - started) * 1000,
                    usage.get("total_input_tokens", 0),
                    usage.get("total_output_tokens", 0),
                    (result.get("collaboration", {}) if result else {}).get(
                        "rounds_used", 0
                    ),
                )

    def _process_query(  # noqa: C901
        self,
        query: str,
        *,
        progress_callback: ProgressCallback | None = None,
        user_statements: list[str] | None = None,
        user_attachments: list[dict[str, Any]] | None = None,
        prior_findings: list[dict[str, Any]] | None = None,
    ) -> QueryResult:
        content_outputs: dict[str, dict[str, str]] = {}
        attachment_entries = []
        for item in user_attachments or []:
            stored = _store_mcp_content(
                content_outputs,
                base64.b64encode(item["data"]).decode("ascii"),
                item["mime_type"],
                item["mime_type"].startswith("image/"),
                item["filename"],
            )
            if stored.startswith("[mcp-content-for-model:"):
                content_id = stored.split(":", 1)[1][:-1]
                attachment_entries.append(
                    {
                        "filename": item["filename"],
                        "mime_type": content_outputs[content_id]["mime_type"],
                        "reference": stored,
                    }
                )
            else:
                attachment_entries.append(
                    {
                        "filename": item["filename"],
                        "mime_type": item["mime_type"],
                        "reference": stored,
                    }
                )
        if attachment_entries:
            names = ", ".join(item["filename"] for item in attachment_entries)
            query = (
                f"{query}\n\nFiles attached to this request: {names}. "
                "Read them when they are relevant to the investigation."
            )
        ctx = AgentContext(
            query=query or "",
            agent_role="core",
            request_state={
                "query": query or "",
                "_learning_user_statements": user_statements
                or ([query] if query else []),
                "_external_documentation_allowed": allows_external_documentation(
                    query or ""
                ),
                "agent_role": "core",
                "trace": [],
                "rovo_mcp_calls": 0,
                "db_calls": 0,
                "verify_followups_requested": 0,
                "_available_tool_names": self._team.available_tool_names(),
                "_investigation_max_input_tokens": self._config.investigation_max_input_tokens,
                "_core_collation_max_input_tokens": getattr(
                    self._config, "core_collation_max_input_tokens", 500_000
                ),
                "_playground_attachments": attachment_entries,
                "_mcp_content_outputs": content_outputs,
            },
            progress_callback=progress_callback,
        )
        try:
            return self._run_investigation(
                ctx, user_statements, prior_findings, attachment_entries
            )
        finally:
            close_repository_session(ctx.request_state)

    def _run_investigation(  # noqa: C901
        self, ctx, user_statements, prior_findings, attachment_entries
    ):
        query = ctx.query
        progress_callback = ctx.progress_callback
        restore_shared_findings(ctx.request_state, prior_findings or [])
        if not attachment_entries and (reply := social_reply(query)):
            ctx.request_state["_short_circuit"] = "social_reply"
            report_progress(progress_callback, "complete", "Reply ready")
            return self._build_result(
                ctx,
                reply,
                agent_info={
                    "agent": "conversation",
                    "model": None,
                    "orchestrator": True,
                },
            )
        report_progress(
            progress_callback,
            "knowledge_search",
            "Searching approved reusable knowledge",
        )
        knowledge_queries = [*(user_statements or [])[-3:], query]
        learning_search = getattr(self._team, "search_approved_learnings", None)
        learning_context, known_learnings = (
            learning_search(knowledge_queries) if learning_search else ("", {})
        )
        if learning_context:
            ctx.request_state["_approved_learning_context"] = learning_context
            ctx.request_state.setdefault("known_learnings", {}).update(known_learnings)
        selections = ctx.request_state.setdefault("_mcp_tool_selection", {})
        for scope, initial in self._team.prepare_tool_selection(query).items():
            selections.setdefault(scope, set()).update(initial)
        report_progress(
            progress_callback,
            "tool_selection",
            "Preparing query-relevant tools for CORE's initial evidence pass",
        )
        report_progress(
            progress_callback,
            "routing",
            "CORE is reviewing context and planning team work",
        )
        try:
            plan = self._core.plan(query, ctx=ctx)
            ctx.request_state["_task_plan"] = plan.to_dict()
            route_key = plan.tasks[0].agent if len(plan.tasks) == 1 else "core"
            agent_info = self._core.get_info()
            agent_info.update(orchestrator=True, routed_agent=route_key)
        except Exception:
            self._clear_mcp_attachment_store(ctx)
            raise
        report_progress(
            progress_callback,
            "routed",
            f"Planned {len(plan.tasks)} focused agent task(s)",
        )
        learning_scheduled = False

        def schedule_learning(solution: str) -> None:
            nonlocal learning_scheduled
            if learning_scheduled:
                return
            learning_scheduled = True
            try:
                self._team.schedule_learning_review(
                    ctx.agent_role,
                    ctx.query,
                    solution,
                    ctx.tool_calls_log,
                    user_statements=ctx.request_state.get(
                        "_learning_user_statements", []
                    ),
                    shared_findings=shared_findings(ctx.request_state),
                )
            except Exception as exc:
                logger.warning(
                    "[orchestrator] learning review was not scheduled: %s", exc
                )

        try:
            findings = self._core.execute_plan(ctx, plan)
            report_progress(
                progress_callback,
                "collating",
                "CORE is connecting the team's findings and checking material gaps",
            )
            draft = self._core.collate(ctx, findings)
            if not draft:
                draft = findings or "No answer produced."
            ctx.draft = draft

            report_progress(
                progress_callback,
                "formatting",
                "Preparing the final response",
            )
            formatted = self._team.formatting.format_answer(
                ctx.query,
                draft,
                ctx.request_state,
                progress_callback=progress_callback,
                internal_tool_names={
                    str(call.get("tool", ""))
                    for call in ctx.tool_calls_log
                    if call.get("tool")
                },
            )
            # The learning pipeline validates proposed facts against
            # successful source evidence and leaves them pending approval.
            schedule_learning(draft)
            return self._build_result(ctx, formatted, agent_info=agent_info)
        except Exception as e:
            report_progress(
                progress_callback, "error", "The investigation hit an error"
            )
            logger.error("process_query error: %s", e, exc_info=True)
            # Keep independent facts from successful earlier calls even if a
            # later model/tool step failed or exhausted the research budget.
            schedule_learning(ctx.draft or "")
            result = self._build_result(
                ctx,
                ctx.draft
                or "Sorry, I ran into a problem while answering that. Please try again.",
                agent_info=agent_info,
                error=True,
            )
            return result

    def get_tools_info(self) -> list:
        return self._team.get_tools_info()

    def _build_result(
        self,
        ctx: AgentContext,
        response_text: str,
        *,
        agent_info: dict[str, Any],
        error: bool = False,
    ) -> QueryResult:
        auth_notes = authentication_notes(ctx.request_state)
        response_text = append_authentication_note(response_text, auth_notes)
        audit_calls, audit_info = compact_tool_calls(ctx.tool_calls_log)
        tracker = get_token_tracker()
        if tracker:
            audit_info.update(
                llm_payload_chars=tracker.capture_used,
                llm_payload_limit=tracker.capture_limit,
                llm_payload_shortened=tracker.capture_shortened,
            )
        result: dict = {
            "response": response_text,
            "tool_calls": audit_calls,
            "audit_capture": audit_info,
            "trace": ctx.request_state.get("trace", []),
            "token_usage": self._token_usage(),
            "rovo_mcp_calls": int(ctx.request_state.get("rovo_mcp_calls", 0) or 0),
            "agent": agent_info,
            "collaboration": {
                "rounds_used": ctx.request_state.get("collaboration_rounds_used", 0),
                "max_rounds": self._config.collaboration_max_rounds,
                "stop_reason": ctx.request_state.get("_short_circuit"),
            },
            "task_plan": ctx.request_state.get("_task_plan", {}),
            "investigation": ctx.request_state.get("_investigations", {}),
            "research_budget": {
                "max_input_tokens": self._config.investigation_max_input_tokens,
                "exhausted": bool(ctx.request_state.get("_research_budget_exhausted")),
                "core_collation_max_input_tokens": getattr(
                    self._config, "core_collation_max_input_tokens", 500_000
                ),
                "core_collation_input_tokens": int(
                    ctx.request_state.get("_core_collation_input_tokens", 0) or 0
                ),
                "core_collation_exhausted": bool(
                    ctx.request_state.get("_core_collation_budget_exhausted")
                ),
                "collation_continued_after_limit": bool(
                    ctx.request_state.get("_core_collation_after_limit")
                ),
            },
        }
        if note := investigation_note(ctx):
            result["investigation_context"] = note
        if error:
            result["error"] = True
        if auth_notes:
            result["authentication_required"] = auth_notes
        if ctx.request_state.get("_needs_clarification"):
            result["needs_clarification"] = True
        self._clear_mcp_attachment_store(ctx)
        return QueryResult(result)

    @staticmethod
    def _clear_mcp_attachment_store(ctx: AgentContext) -> None:
        """Drop request-local attachment bytes before the query result is retained."""
        content = ctx.request_state.pop("_mcp_content_outputs", None)
        if isinstance(content, dict):
            content.clear()

    @staticmethod
    def _token_usage() -> dict[str, Any]:
        tracker = get_token_tracker()
        if tracker:
            return tracker.get_totals()
        return {
            "total_input_tokens": 0,
            "total_output_tokens": 0,
            "total_cache_creation_input_tokens": 0,
            "total_cache_read_input_tokens": 0,
            "llm_requests": [],
        }
