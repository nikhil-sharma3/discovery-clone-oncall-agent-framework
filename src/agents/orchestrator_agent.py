from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import os
import re
import tempfile
import time
from collections.abc import Callable
from typing import Any

from src.agents.agent_context import AgentContext
from src.agents.agent_team import AgentTeam
from src.agents.conversation import social_reply
from src.agents.core_coordinator import CoreCoordinator
from src.agents.db_registry import DBRegistry
from src.agents.file_inspection import (
    classify_file_bytes,
    extract_video_keyframes,
    is_local_capture_extension,
)
from src.agents.identity_profile import IDENTITY_PLANNER_CONTEXT, IDENTITY_TEAM
from src.agents.configured_team_profile import team_planner_context
from src.agents.team_config import is_configured_team
from src.agents.learning_refinement import refine_learning as run_learning_refinement
from src.agents.query_result import QueryResult
from src.agents.research_policy import allows_external_documentation
from src.agents.shared_findings import restore_shared_findings, shared_findings
from src.agents.team_labels import coordinator_label
from src.agents.thread_context import investigation_note
from src.agents.tools.secret_scratchpad import (
    clear_scratchpad,
    decrypt_clipboard,
    encrypt_clipboard,
    reconcile_secret_clipboard,
    redact_sensitive_tree,
    redact_text_secrets,
    resolve_known_secret_refs,
)
from src.agents.tools.url_tools import (
    initialize_curl_evidence,
    prepare_user_curl_context,
)
from src.config import Config
from src.integrations.mcp_auth import append_authentication_note, authentication_notes
from src.integrations.read_only_mcp_client import _store_mcp_content
from src.integrations.repository_sessions import close_repository_session
from src.llm.evidence_compaction import (
    clear_request_evidence_cache,
    export_evidence_store,
    hydrate_evidence_store,
)
from src.llm.progress import (
    JobAbortedError,
    ProgressCallback,
    current_cancel_token,
    is_abort_error,
    is_job_cancelled,
    raise_if_cancelled,
    report_progress,
)
from src.services.audit.capture import compact_tool_calls
from src.services.llm.token_tracker import get_token_tracker, token_tracker_scope
from src.services.metrics import QUERY_IN_PROGRESS, record_query

logger = logging.getLogger(__name__)

_PAGING_CONTROL_ARGS = frozenset(
    {
        "page",
        "offset",
        "cursor",
        "after",
        "before",
        "page_token",
        "pageToken",
        "next_token",
        "nextToken",
        "batch",
        "start_line",
        "end_line",
        "max_pages",
        "all_pages",
    }
)
_PAGE_SIZE_ARGS = frozenset(
    {
        "size",
        "page_size",
        "pageSize",
        "limit",
        "per_page",
        "perPage",
        "max_items",
        "maxItems",
    }
)
_BOOKKEEPING_AND_META_TOOLS = frozenset(
    {
        "discover_tools",
        "read_shared_findings",
        "update_shared_findings",
        "update_investigation",
        "resolve_runtime_scope",
        "save_learning",
        "search_knowledge",
    }
)
_SECRET_KEY_RE = re.compile(
    r"(?i)(password|secret|credential|authorization|api[_-]?key|access[_-]?token|refresh[_-]?token)"
)
_NEXT_CURSOR_FIELDS = (
    "next_offset",
    "nextOffset",
    "next_cursor",
    "nextCursor",
    "endCursor",
    "next_page",
    "nextPage",
    "next_page_token",
    "nextPageToken",
    "next_token",
    "nextToken",
    "next_batch",
    "nextBatch",
)
_LARGE_OUTPUT_CHARS = 24_000


def _call_succeeded(call: dict[str, Any]) -> bool:
    status = str(call.get("status") or "").strip().lower()
    if status == "success":
        return True
    if status == "failure":
        return False
    return call.get("success") is True


def _decode_json_dict(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        stripped = raw.lstrip()
        if stripped.startswith("[Large result batch; "):
            _, _, stripped = stripped.partition("]\n")
        if stripped.startswith("{") and len(stripped) <= 250_000:
            try:
                parsed = json.loads(stripped)
                if isinstance(parsed, dict):
                    return parsed
            except (TypeError, ValueError):
                return {}
    return {}


def _canonical_fingerprint(tool_name: str, mapping: dict[str, Any]) -> str:
    safe = {
        str(k): v
        for k, v in mapping.items()
        if not _SECRET_KEY_RE.search(str(k)) and v is not None
    }
    encoded = json.dumps(
        {"tool": tool_name, "args": safe},
        sort_keys=True,
        ensure_ascii=False,
        default=str,
    )
    return hashlib.sha256(encoded.encode("utf-8", errors="replace")).hexdigest()


def _output_has_more(parsed_out: dict[str, Any], raw_out: str) -> bool:
    def _mapping_incomplete(d: dict[str, Any]) -> bool:
        if d.get("complete") is False:
            return True
        if any(d.get(k) is True for k in ("has_more", "hasMore", "hasNextPage")):
            return True
        return any(
            d.get(k) is not None and d.get(k) != "" and d.get(k) is not False
            for k in _NEXT_CURSOR_FIELDS
        )

    if parsed_out:
        if _mapping_incomplete(parsed_out):
            return True
        for val in list(parsed_out.values())[:12]:
            if isinstance(val, dict) and _mapping_incomplete(val):
                return True
        return False
    lowered = raw_out.lower()
    return (
        '"complete": false' in lowered
        or '"complete":false' in lowered
        or '"has_more": true' in lowered
        or '"hasmore": true' in lowered
        or '"hasnextpage": true' in lowered
    )


def _extract_fetched_pages(
    args: dict[str, Any], parsed_out: dict[str, Any]
) -> set[int]:
    containers = [parsed_out] + [
        v for v in list(parsed_out.values())[:12] if isinstance(v, dict)
    ]
    for container in containers:
        first_p = container.get("firstPage", container.get("first_page"))
        last_p = container.get("lastPage", container.get("last_page"))
        if (
            isinstance(first_p, int)
            and not isinstance(first_p, bool)
            and isinstance(last_p, int)
            and not isinstance(last_p, bool)
            and 0 <= first_p <= last_p
            and (last_p - first_p) <= 100
        ):
            return set(range(first_p, last_p + 1))
    page_arg = args.get("page")
    if isinstance(page_arg, int) and not isinstance(page_arg, bool) and page_arg >= 0:
        return {page_arg}
    return set()


def _extract_interval(
    args: dict[str, Any], parsed_out: dict[str, Any]
) -> tuple[int, int] | None:
    start_line = args.get("start_line")
    end_line = args.get("end_line")
    if (
        isinstance(start_line, int)
        and not isinstance(start_line, bool)
        and isinstance(end_line, int)
        and not isinstance(end_line, bool)
        and end_line >= start_line
    ):
        return (start_line, end_line + 1)
    if args.get("batch") is None and "offset" in args:
        off = args.get("offset")
        if isinstance(off, int) and not isinstance(off, bool) and off >= 0:
            next_off = parsed_out.get("next_offset", parsed_out.get("nextOffset"))
            if (
                isinstance(next_off, int)
                and not isinstance(next_off, bool)
                and next_off > off
            ):
                return (off, next_off)
            return (off, off + 1)
    return None


def _intervals_overlap(candidate: tuple[int, int], seen: list[tuple[int, int]]) -> bool:
    c_start, c_end = candidate
    c_width = max(1, c_end - c_start)
    for s_start, s_end in seen:
        overlap = min(c_end, s_end) - max(c_start, s_start)
        if overlap > 0 and (
            overlap >= int(0.5 * c_width) or (c_start >= s_start and c_end <= s_end)
        ):
            return True
    return False


def _score_generic_call_inefficiencies(  # noqa: C901
    calls: list[dict[str, Any]],
    *,
    explicitly_cited: set[int],
    supported_finding_tools: set[str],
    budget_exhausted: bool,
) -> dict[int, float]:
    """Score duplicate calls, overlapping pagination, fragmented small-page loops, and uncited oversized dumps generically."""
    penalties: dict[int, float] = {}
    seen_full_calls: set[str] = set()
    seen_pages_by_scope: dict[tuple[str, Any], set[int]] = {}
    seen_batches_by_scope: dict[str, set[int]] = {}
    seen_intervals_by_scope: dict[str, list[tuple[int, int]]] = {}
    paging_calls_by_scope: dict[str, int] = {}
    small_page_incomplete_by_tool: dict[str, int] = {}

    for index, call in enumerate(calls, start=1):
        if not isinstance(call, dict) or call.get("internal") or call.get("dedup"):
            continue
        tool_name = str(call.get("tool") or "")
        if (
            not tool_name
            or tool_name in _BOOKKEEPING_AND_META_TOOLS
            or tool_name.startswith("delegate_to_")
            or not _call_succeeded(call)
        ):
            continue

        raw_args = (
            call.get("input")
            if call.get("input") is not None
            else call.get("arguments")
        )
        args = (
            _decode_json_dict(raw_args) if not isinstance(raw_args, dict) else raw_args
        )
        raw_out = str(call.get("output") or "")
        parsed_out = _decode_json_dict(call.get("output"))

        full_fp = _canonical_fingerprint(tool_name, args)
        if full_fp in seen_full_calls:
            call["_efficiency_issue"] = "duplicate_call"
            penalties[index] = 0.1
            continue
        seen_full_calls.add(full_fp)

        scope_args = {
            k: v
            for k, v in args.items()
            if k not in _PAGING_CONTROL_ARGS and k not in _PAGE_SIZE_ARGS
        }
        scope_fp = _canonical_fingerprint(tool_name, scope_args)
        size_entry = next(
            (
                (k, args[k])
                for k in _PAGE_SIZE_ARGS
                if isinstance(args.get(k), int) and not isinstance(args.get(k), bool)
            ),
            None,
        )
        size_key = size_entry[0] if size_entry else None
        requested_size = size_entry[1] if size_entry else None

        # 1. Page-number overlap for identical non-paging scope and page size.
        pages = _extract_fetched_pages(args, parsed_out)
        if pages:
            page_scope_key = (scope_fp, requested_size)
            prior_pages = seen_pages_by_scope.setdefault(page_scope_key, set())
            if pages & prior_pages:
                call["_efficiency_issue"] = "overlapping_pagination"
                penalties[index] = 0.15
            prior_pages.update(pages)

        # 2. Batch-index overlap for identical non-paging scope.
        batch_arg = args.get("batch")
        if isinstance(batch_arg, int) and not isinstance(batch_arg, bool):
            prior_batches = seen_batches_by_scope.setdefault(scope_fp, set())
            if batch_arg in prior_batches:
                call["_efficiency_issue"] = "overlapping_pagination"
                penalties[index] = 0.15
            prior_batches.add(batch_arg)

        # 3. Offset or line-range overlap for identical non-paging scope.
        interval = _extract_interval(args, parsed_out)
        if interval is not None:
            prior_intervals = seen_intervals_by_scope.setdefault(scope_fp, [])
            if _intervals_overlap(interval, prior_intervals):
                call["_efficiency_issue"] = "overlapping_pagination"
                penalties[index] = 0.15
            prior_intervals.append(interval)

        # 4. Fragmented multi-slice scanning on the same scope, or repeatedly requesting
        # far below the tool's live schema maximum when results remain incomplete.
        used_paging_arg = any(
            args.get(k) is not None
            for k in ("page", "offset", "cursor", "page_token", "pageToken", "batch")
        )
        has_more = _output_has_more(parsed_out, raw_out)
        if used_paging_arg or has_more:
            paging_calls_by_scope[scope_fp] = paging_calls_by_scope.get(scope_fp, 0) + 1
            if paging_calls_by_scope[scope_fp] >= 4 and index not in penalties:
                call["_efficiency_issue"] = "fragmented_pagination"
                penalties[index] = 0.25
        raw_contract = call.get("input_contract")
        field_spec = (
            raw_contract.get(size_key)
            if isinstance(raw_contract, dict) and size_key is not None
            else None
        )
        schema_max = field_spec.get("maximum") if isinstance(field_spec, dict) else None
        is_suboptimal_page_size = (
            isinstance(requested_size, int)
            and requested_size > 0
            and isinstance(schema_max, (int, float))
            and not isinstance(schema_max, bool)
            and requested_size * 2 <= schema_max
        )
        if is_suboptimal_page_size and has_more:
            small_page_incomplete_by_tool[tool_name] = (
                small_page_incomplete_by_tool.get(tool_name, 0) + 1
            )
            if small_page_incomplete_by_tool[tool_name] >= 2 and index not in penalties:
                call["_efficiency_issue"] = "fragmented_pagination"
                penalties[index] = 0.25

        # 5. Uncited oversized output when the run exhausted its research token budget.
        if (
            budget_exhausted
            and index not in penalties
            and index not in explicitly_cited
            and tool_name not in supported_finding_tools
            and len(raw_out) > _LARGE_OUTPUT_CHARS
        ):
            call["_efficiency_issue"] = "uncited_large_output"
            penalties[index] = 0.25

    return penalties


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
        team: str = "core",
        progress_callback: ProgressCallback | None = None,
        user_statements: list[str] | None = None,
        user_attachments: list[dict[str, Any]] | None = None,
        user_attachment_paths: list[dict[str, Any]] | None = None,
        prior_findings: list[dict[str, Any]] | None = None,
        conversation_id: str | None = None,
        prior_secret_clipboard: str | None = None,
        on_secret_clipboard: Callable[[str | None], None] | None = None,
        prior_evidence_store: str | None = None,
        on_evidence_store: Callable[[str | None], None] | None = None,
    ) -> QueryResult:
        """Process a query with an isolated tracker when the caller has none.

        CORE plans, coordinates, reconciles the evidence, and prepares the answer.
        """
        if not is_configured_team(team):
            raise ValueError(f"Unknown on-call team: {team}")
        with token_tracker_scope() as tracker:
            before = tracker.get_totals()
            started, result = time.monotonic(), None
            QUERY_IN_PROGRESS.inc()
            try:
                result = self._process_query(
                    query,
                    team=team,
                    progress_callback=progress_callback,
                    user_statements=user_statements,
                    user_attachments=user_attachments,
                    user_attachment_paths=user_attachment_paths,
                    prior_findings=prior_findings,
                    conversation_id=conversation_id,
                    prior_secret_clipboard=prior_secret_clipboard,
                    on_secret_clipboard=on_secret_clipboard,
                    prior_evidence_store=prior_evidence_store,
                    on_evidence_store=on_evidence_store,
                )
                return result
            finally:
                totals = tracker.get_totals()
                usage: dict[str, Any] = {
                    key: max(0, value - before.get(key, 0))
                    for key, value in totals.items()
                    if key not in {"llm_requests", "effective_cache_hit_pct"}
                    and isinstance(value, (int, float))
                }
                delta_in = usage.get("total_input_tokens", 0) or 0
                delta_read = usage.get("total_cache_read_input_tokens", 0) or 0
                usage["effective_cache_hit_pct"] = (
                    round((delta_read / delta_in) * 100.0, 1) if delta_in > 0 else 0.0
                )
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
                    "Investigation finished status=%s elapsed_ms=%d tokens_in=%d tokens_out=%d cache_hit_pct=%.1f cost_usd=%.6f rounds=%d",
                    "error" if result is None or result.get("error") else "success",
                    (time.monotonic() - started) * 1000,
                    usage.get("total_input_tokens", 0),
                    usage.get("total_output_tokens", 0),
                    float(usage.get("effective_cache_hit_pct", 0.0) or 0.0),
                    float(usage.get("estimated_cost_usd", 0.0) or 0.0),
                    (result.get("collaboration", {}) if result else {}).get(
                        "rounds_used", 0
                    ),
                )

    def _process_query(  # noqa: C901
        self,
        query: str,
        *,
        team: str = "core",
        progress_callback: ProgressCallback | None = None,
        user_statements: list[str] | None = None,
        user_attachments: list[dict[str, Any]] | None = None,
        user_attachment_paths: list[dict[str, Any]] | None = None,
        prior_findings: list[dict[str, Any]] | None = None,
        conversation_id: str | None = None,
        prior_secret_clipboard: str | None = None,
        on_secret_clipboard: Callable[[str | None], None] | None = None,
        prior_evidence_store: str | None = None,
        on_evidence_store: Callable[[str | None], None] | None = None,
    ) -> QueryResult:
        (
            query,
            user_statements,
            user_curl_commands,
            local_secret_scratchpad,
        ) = prepare_user_curl_context(query or "", user_statements)
        content_outputs: dict[str, dict[str, str]] = {}
        attachment_entries = []
        local_attachments: dict[str, dict[str, Any]] = {}
        temp_local_files: list[str] = []
        skipped_attachments: list[str] = []

        def _store_verified_attachment(
            filename: str, verified_mime: str, raw_bytes: bytes
        ) -> None:
            stored = _store_mcp_content(
                content_outputs,
                base64.b64encode(raw_bytes).decode("ascii"),
                verified_mime,
                verified_mime.startswith("image/"),
                filename,
            )
            if stored.startswith("[mcp-content-for-model:"):
                content_id = stored.split(":", 1)[1][:-1]
                attachment_entries.append(
                    {
                        "filename": filename,
                        "mime_type": content_outputs[content_id]["mime_type"],
                        "reference": stored,
                    }
                )
            else:
                attachment_entries.append(
                    {
                        "filename": filename,
                        "mime_type": verified_mime,
                        "reference": stored,
                    }
                )

        for item in user_attachments or []:
            raw_data = item.get("data")
            filename = str(item.get("filename") or "attachment")
            declared_mime = str(item.get("mime_type") or "")
            if not isinstance(raw_data, (bytes, bytearray)) or not raw_data:
                continue
            raw_bytes = bytes(raw_data)
            info = classify_file_bytes(
                raw_bytes, filename=filename, declared_mime=declared_mime
            )
            kind = info["kind"]
            verified_mime = info["mime_type"]
            if kind == "audio":
                logger.info(
                    "[orchestrator] ignoring audio attachment filename=%s (%s)",
                    filename,
                    info["reason"],
                )
                continue
            if kind == "video":
                temp_video_path: str | None = None
                try:
                    with tempfile.NamedTemporaryFile(
                        prefix="attach-video-", delete=False
                    ) as tmp:
                        temp_video_path = tmp.name
                        tmp.write(raw_bytes)
                    frames = extract_video_keyframes(
                        temp_video_path, source_name=filename
                    )
                finally:
                    if temp_video_path:
                        try:
                            os.unlink(temp_video_path)
                        except OSError:
                            pass
                if frames:
                    for frame in frames:
                        _store_verified_attachment(
                            frame["filename"], frame["mime_type"], frame["data"]
                        )
                else:
                    skipped_attachments.append(
                        f"{filename} (video; keyframe extraction unavailable)"
                    )
                continue
            if kind in {"protobuf", "charles"}:
                suffix = os.path.splitext(filename)[1] or (
                    ".chls" if kind == "charles" else ".pb"
                )
                try:
                    with tempfile.NamedTemporaryFile(
                        prefix=f"attach-{kind}-", suffix=suffix, delete=False
                    ) as tmp:
                        tmp.write(raw_bytes)
                        local_path = tmp.name
                    temp_local_files.append(local_path)
                    local_attachments[filename] = {
                        "path": local_path,
                        "mime_type": verified_mime,
                        "size": len(raw_bytes),
                    }
                    ref_msg = (
                        "[request-local Charles session (.chls); inspect locally with run_local_python]"
                        if kind == "charles"
                        else "[request-local protobuf binary; inspect locally with run_local_python]"
                    )
                    attachment_entries.append(
                        {
                            "filename": filename,
                            "mime_type": verified_mime,
                            "reference": ref_msg,
                        }
                    )
                except OSError:
                    skipped_attachments.append(f"{filename} ({info['reason']})")
                continue
            if kind == "binary" or verified_mime in {
                "application/octet-stream",
                "binary/octet-stream",
            }:
                logger.info(
                    "[orchestrator] skipping opaque binary attachment filename=%s (%s)",
                    filename,
                    info["reason"],
                )
                skipped_attachments.append(f"{filename} ({info['reason']})")
                continue
            _store_verified_attachment(filename, verified_mime, raw_bytes)
        for item in user_attachment_paths or []:
            filename = str(item.get("filename") or "slack-attachment.har")
            if not is_local_capture_extension(filename):
                continue
            lower_name = filename.lower()
            default_mime = (
                "application/vnd.charles-session"
                if lower_name.endswith(".chls")
                else (
                    "application/x-protobuf"
                    if lower_name.endswith((".pb", ".protobuf", ".binpb", ".protobin"))
                    else "application/json"
                )
            )
            local_attachments[filename] = {
                "path": str(item["path"]),
                "mime_type": str(item.get("mime_type") or default_mime),
                "size": int(item.get("size") or 0),
            }
            ref_msg = (
                "[request-local HAR; analyze_har_attachments reads it locally]"
                if lower_name.endswith(".har")
                else (
                    "[request-local Charles session (.chls); inspect locally with run_local_python]"
                    if lower_name.endswith(".chls")
                    else "[request-local protobuf binary; inspect locally with run_local_python]"
                )
            )
            attachment_entries.append(
                {
                    "filename": filename,
                    "mime_type": local_attachments[filename]["mime_type"],
                    "reference": ref_msg,
                }
            )
        if attachment_entries:
            names = ", ".join(item["filename"] for item in attachment_entries)
            query = (
                f"{query}\n\nFiles attached to this request: {names}. "
                "Use local attachment analysis tools when relevant; do not copy raw file contents into the model context."
            )
        if skipped_attachments:
            skipped_str = "; ".join(skipped_attachments)
            query = f"{query}\n\nSkipped unsupported binary/video attachments (not sent to model): {skipped_str}."
        ctx = AgentContext(
            query=query or "",
            agent_role="core",
            request_state={
                "team": team,
                "_team_planner_context": (
                    ""
                    if team == "core"
                    else (
                        IDENTITY_PLANNER_CONTEXT
                        if team == IDENTITY_TEAM
                        else team_planner_context(team)
                    )
                ),
                "query": query or "",
                "_conversation_id": conversation_id,
                "_user_curl_commands": user_curl_commands,
                "_local_secret_scratchpad": local_secret_scratchpad,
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
                "_tool_recommender": getattr(self._team, "_tool_recommender", None),
                "_tool_guidance": getattr(self._team, "_tool_guidance", None),
                "_investigation_max_input_tokens": self._config.investigation_max_input_tokens,
                "_playground_attachments": attachment_entries,
                "_mcp_content_outputs": content_outputs,
                "_local_attachments": local_attachments,
                "_cancel_token": current_cancel_token(),
            },
            progress_callback=progress_callback,
        )
        if prior_secret_clipboard:
            try:
                decrypt_clipboard(
                    prior_secret_clipboard,
                    ctx.request_state,
                    aad=conversation_id or "",
                )
            except Exception:
                logger.warning(
                    "[orchestrator] could not hydrate retained secret clipboard conversation_id=%s",
                    conversation_id,
                    exc_info=True,
                )
        ctx.query = redact_text_secrets(ctx.query, ctx.request_state, prefix="prompt")
        ctx.request_state["query"] = ctx.query
        if user_statements:
            user_statements = [
                redact_text_secrets(stmt, ctx.request_state, prefix="prompt")
                for stmt in user_statements
            ]
            ctx.request_state["_learning_user_statements"] = user_statements
        if prior_evidence_store:
            try:
                parsed_evidence = (
                    json.loads(prior_evidence_store)
                    if isinstance(prior_evidence_store, str)
                    else prior_evidence_store
                )
                already_tokenized = (
                    isinstance(parsed_evidence, dict)
                    and parsed_evidence.get("_tokenized") is True
                )
                if already_tokenized:
                    safe_prior_evidence = {
                        k: v for k, v in parsed_evidence.items() if k != "_tokenized"
                    }
                    raw_entries = safe_prior_evidence.get("entries")
                    if not isinstance(raw_entries, dict):
                        raw_entries = safe_prior_evidence.get("outputs")
                    ctx.request_state["_pre_tokenized_evidence_ids"] = set(
                        raw_entries.keys() if isinstance(raw_entries, dict) else ()
                    )
                else:
                    safe_prior_evidence = redact_sensitive_tree(
                        parsed_evidence, ctx.request_state, prefix="prior_evidence"
                    )
                hydrate_evidence_store(ctx.request_state, safe_prior_evidence)
            except Exception:
                logger.warning(
                    "[orchestrator] could not hydrate retained evidence store conversation_id=%s",
                    conversation_id,
                    exc_info=True,
                )
        query_result: QueryResult | None = None
        aborted = False
        try:
            result = self._run_investigation(
                ctx, user_statements, prior_findings, attachment_entries
            )
            query_result = result
            return result
        except asyncio.CancelledError as exc:
            if is_job_cancelled(ctx.request_state):
                aborted = True
                raise JobAbortedError("Aborted by user.") from exc
            raise
        except Exception as exc:
            if is_abort_error(exc) or is_job_cancelled(ctx.request_state):
                aborted = True
            raise
        finally:
            evidence_snapshot = None
            if not aborted and on_evidence_store is not None:
                try:
                    raw_snapshot = export_evidence_store(ctx.request_state)
                    if isinstance(raw_snapshot, dict):
                        pre_tokenized = ctx.request_state.get(
                            "_pre_tokenized_evidence_ids"
                        )
                        entries_key = (
                            "entries"
                            if isinstance(raw_snapshot.get("entries"), dict)
                            else (
                                "outputs"
                                if isinstance(raw_snapshot.get("outputs"), dict)
                                else None
                            )
                        )
                        if (
                            isinstance(pre_tokenized, set)
                            and pre_tokenized
                            and entries_key is not None
                        ):
                            entries = {}
                            for eid, payload in raw_snapshot[entries_key].items():
                                if eid in pre_tokenized:
                                    entries[eid] = payload
                                else:
                                    entries[eid] = redact_sensitive_tree(
                                        payload,
                                        ctx.request_state,
                                        prefix=f"evidence.{eid}",
                                    )
                            evidence_snapshot = {
                                **{
                                    k: (
                                        entries
                                        if k == entries_key
                                        else (
                                            v
                                            if k in {"version", "tombstones"}
                                            else redact_sensitive_tree(
                                                v,
                                                ctx.request_state,
                                                prefix=f"evidence.{k}",
                                            )
                                        )
                                    )
                                    for k, v in raw_snapshot.items()
                                },
                                "_tokenized": True,
                            }
                        else:
                            tokenized = {
                                k: (
                                    v
                                    if k in {"version", "tombstones"}
                                    else redact_sensitive_tree(
                                        v, ctx.request_state, prefix=f"evidence.{k}"
                                    )
                                )
                                for k, v in raw_snapshot.items()
                            }
                            tokenized["_tokenized"] = True
                            evidence_snapshot = tokenized
                    elif raw_snapshot is not None:
                        evidence_snapshot = redact_sensitive_tree(
                            raw_snapshot, ctx.request_state, prefix="evidence"
                        )
                except Exception:
                    logger.warning(
                        "[orchestrator] could not prepare redacted evidence store conversation_id=%s",
                        conversation_id,
                        exc_info=True,
                    )
            if not aborted and on_secret_clipboard is not None:
                try:
                    live_roots: list[Any] = [
                        ctx.query,
                        ctx.request_state.get("_learning_user_statements"),
                        shared_findings(ctx.request_state),
                    ]
                    if query_result is not None:
                        live_roots.append(query_result.get("investigation_context"))
                    if evidence_snapshot is not None:
                        live_roots.append(evidence_snapshot)
                    reconcile_secret_clipboard(
                        ctx.request_state,
                        live_roots=live_roots,
                        include_evidence_outputs=(evidence_snapshot is None),
                    )
                    encrypted_blob = encrypt_clipboard(
                        ctx.request_state,
                        aad=conversation_id or "",
                    )
                    if encrypted_blob is not None:
                        on_secret_clipboard(encrypted_blob)
                except Exception:
                    logger.warning(
                        "[orchestrator] could not persist encrypted secret clipboard conversation_id=%s",
                        conversation_id,
                        exc_info=True,
                    )
            if not aborted and on_evidence_store is not None and evidence_snapshot is not None:
                try:
                    on_evidence_store(
                        json.dumps(
                            evidence_snapshot,
                            ensure_ascii=False,
                            separators=(",", ":"),
                        )
                    )
                except Exception:
                    logger.warning(
                        "[orchestrator] could not persist conversation evidence store conversation_id=%s",
                        conversation_id,
                        exc_info=True,
                    )
            close_repository_session(ctx.request_state)
            self._clear_mcp_attachment_store(ctx)
            for temp_path in temp_local_files:
                try:
                    os.unlink(temp_path)
                except OSError:
                    pass
            # Source payload caches can be much larger than audit excerpts.
            # Release them before returning the query job result.
            clear_request_evidence_cache(ctx.request_state)
            # Curl credentials and response bodies are request-local only.
            curl_commands = ctx.request_state.pop("_user_curl_commands", None)
            if hasattr(curl_commands, "clear"):
                curl_commands.clear()
            curl_results = ctx.request_state.pop("_user_curl_results", None)
            if hasattr(curl_results, "clear"):
                curl_results.clear()
            clear_scratchpad(ctx.request_state)
            # The result contains bounded copies; raw tool outputs are no longer
            # needed after the learning review has synchronously extracted evidence.
            ctx.tool_calls_log.clear()

    def _run_investigation(  # noqa: C901
        self, ctx, user_statements, prior_findings, attachment_entries
    ) -> QueryResult:
        query = ctx.query
        progress_callback = ctx.progress_callback
        lead_label = coordinator_label(ctx.request_state)
        safe_prior_findings = redact_sensitive_tree(
            prior_findings or [], ctx.request_state, prefix="shared_findings"
        )
        restore_shared_findings(ctx.request_state, safe_prior_findings)
        initialize_curl_evidence(ctx.request_state)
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
            "Searching approved domain and architecture learnings",
        )
        knowledge_queries = [*(user_statements or [])[-3:], query]
        learning_search = getattr(self._team, "search_approved_learnings", None)
        learning_context, known_learnings = (
            learning_search(knowledge_queries) if learning_search else ("", {})
        )
        if learning_context:
            ctx.request_state["_approved_learning_context"] = learning_context
        if known_learnings:
            known = ctx.request_state.setdefault("known_learnings", {})
            known.update(known_learnings)
        selections = ctx.request_state.setdefault("_mcp_tool_selection", {})
        for scope, initial in self._team.prepare_tool_selection(query).items():
            selections.setdefault(scope, set()).update(initial)
        report_progress(
            progress_callback,
            "tool_selection",
            f"Preparing query-relevant tools for {lead_label}'s initial evidence pass",
        )
        report_progress(
            progress_callback,
            "routing",
            f"{lead_label} is reviewing context and planning team work",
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
                self._finalize_tool_usefulness(ctx)
                self._team.schedule_learning_review(
                    ctx.agent_role,
                    ctx.query,
                    solution,
                    list(ctx.tool_calls_log),
                    user_statements=ctx.request_state.get(
                        "_learning_user_statements", []
                    ),
                    shared_findings=redact_sensitive_tree(
                        shared_findings(ctx.request_state),
                        ctx.request_state,
                        prefix="shared_findings",
                    ),
                    team_name=str(ctx.request_state.get("team", "core")),
                )
            except Exception as exc:
                logger.warning(
                    "[orchestrator] learning review was not scheduled: %s", exc
                )

        try:
            raise_if_cancelled(ctx.request_state)
            findings = self._core.execute_plan(ctx, plan)
            raise_if_cancelled(ctx.request_state)
            ctx.draft = findings or None
            report_progress(
                progress_callback,
                "collating",
                f"{lead_label} is connecting the team's findings and checking material gaps",
            )
            try:
                draft = self._core.collate(ctx, findings)
            except Exception as collate_err:
                if is_abort_error(collate_err) or is_job_cancelled(ctx.request_state):
                    raise
                logger.warning(
                    "[orchestrator] CORE collation interrupted (%s); preserving gathered team findings",
                    collate_err,
                )
                draft = findings
            raise_if_cancelled(ctx.request_state)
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
            raise_if_cancelled(ctx.request_state)
            # The learning pipeline validates proposed facts against successful
            # source evidence and auto-approves only claims the judge verifies.
            schedule_learning(draft)
            return self._build_result(ctx, formatted, agent_info=agent_info)
        except Exception as e:
            if is_abort_error(e) or is_job_cancelled(ctx.request_state):
                raise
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
        self._finalize_tool_usefulness(ctx)
        auth_notes = authentication_notes(ctx.request_state)
        response_text = str(resolve_known_secret_refs(response_text, ctx.request_state))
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
                "core_collation_input_tokens": int(
                    ctx.request_state.get("_core_collation_input_tokens", 0) or 0
                ),
                "collation_continued_after_limit": bool(
                    ctx.request_state.get("_core_collation_after_limit")
                ),
            },
        }
        if note := investigation_note(ctx):
            result["investigation_context"] = redact_sensitive_tree(
                note, ctx.request_state, prefix="investigation_context"
            )
        if error:
            result["error"] = True
        if auth_notes:
            result["authentication_required"] = auth_notes
        if ctx.request_state.get("_needs_clarification"):
            result["needs_clarification"] = True
        self._clear_mcp_attachment_store(ctx)
        return QueryResult(result)

    @staticmethod
    def _finalize_tool_usefulness(ctx: AgentContext) -> None:  # noqa: C901 - reconciles evidence labels
        """Apply graded usefulness signals from completed evidence checks."""
        state = ctx.request_state
        if state.get("_tool_usefulness_finalized"):
            return
        state["_tool_usefulness_finalized"] = True
        recommender = state.get("_tool_recommender")
        examples = state.get("_tool_recommendation_examples", {})
        investigations = state.get("_investigations", {})
        labels: dict[int, list[float]] = {}
        calls = ctx.tool_calls_log
        ledgers = investigations.values() if isinstance(investigations, dict) else []
        for ledger in ledgers:
            if not isinstance(ledger, dict):
                continue
            for check in ledger.get("checks", []):
                if not isinstance(check, dict) or check.get("status") != "checked":
                    continue
                usefulness = check.get("evidence_usefulness", "unclear")
                target = {
                    "useful": 1.0,
                    "not_useful": 0.0,
                    # A cited successful result in a completed check is weak
                    # evidence of usefulness even when the reviewer is unsure.
                    "unclear": 0.6,
                }.get(usefulness)
                if target is None:
                    continue
                numbers = check.get("evidence_call_numbers", [])
                if not numbers:
                    # Older/terse check updates may name tools without exact
                    # references. Attribute successful calls for cited tools.
                    for tool_name in check.get("evidence_tools", []):
                        matching = [
                            index
                            for index, call in enumerate(calls, start=1)
                            if call.get("tool") == tool_name
                            and _call_succeeded(call)
                            and not call.get("internal")
                            and not call.get("dedup")
                        ]
                        if len(matching) == 1:
                            labels.setdefault(matching[0], []).append(target)
                        elif matching and target >= 0.75:
                            for index in matching:
                                labels.setdefault(index, []).append(0.8)
                    continue
                for number in numbers:
                    try:
                        call_number = int(number)
                    except (TypeError, ValueError):
                        continue
                    if (
                        call_number < 1
                        or call_number > len(calls)
                        or not _call_succeeded(calls[call_number - 1])
                        or calls[call_number - 1].get("internal")
                        or calls[call_number - 1].get("dedup")
                    ):
                        continue
                    labels.setdefault(call_number, []).append(target)

        # Credit exact call_id references in supported findings first, then score
        # generic call inefficiencies before broad tool-name attribution so redundant
        # or overlapping calls are not falsely rewarded with 0.8.
        call_index_by_id = {
            str(call.get("call_id")): idx
            for idx, call in enumerate(calls, start=1)
            if isinstance(call, dict) and call.get("call_id")
        }
        supported_finding_tools: set[str] = set()
        for finding in shared_findings(state):
            if finding.get("carried_forward") or finding.get("status") != "supported":
                continue
            for tool_name in finding.get("evidence_tools", []):
                if isinstance(tool_name, str) and tool_name:
                    supported_finding_tools.add(tool_name)
            for eid in finding.get("evidence_ids", []) or []:
                idx = call_index_by_id.get(str(eid))
                if (
                    idx is not None
                    and _call_succeeded(calls[idx - 1])
                    and not calls[idx - 1].get("internal")
                    and not calls[idx - 1].get("dedup")
                ):
                    labels.setdefault(idx, []).append(0.9)

        inefficiency_penalties = _score_generic_call_inefficiencies(
            calls,
            explicitly_cited=set(labels.keys()),
            supported_finding_tools=supported_finding_tools,
            budget_exhausted=bool(state.get("_research_budget_exhausted")),
        )
        for index, penalty_score in inefficiency_penalties.items():
            if index not in labels:
                labels[index] = [penalty_score]

        # Also credit clean successful calls cited by current-run supported findings
        # when no completed check or efficiency signal already labeled them.
        for finding in shared_findings(state):
            if finding.get("carried_forward") or finding.get("status") != "supported":
                continue
            for tool_name in finding.get("evidence_tools", []):
                matching = [
                    index
                    for index, call in enumerate(calls, start=1)
                    if call.get("tool") == tool_name
                    and _call_succeeded(call)
                    and not call.get("internal")
                    and not call.get("dedup")
                    and index not in labels
                ]
                for index in matching:
                    labels.setdefault(index, []).append(0.8)

        usefulness = {
            number: sum(judgments) / len(judgments)
            for number, judgments in labels.items()
            if judgments
        }
        guidance = state.get("_tool_guidance")
        if guidance is not None:
            try:
                queued = guidance.observe_run(calls, usefulness)
                if queued["calls"] or queued.get("dropped_calls", 0):
                    state.setdefault("trace", []).append(
                        {"event": "tool_guidance_feedback", **queued}
                    )
            except Exception:
                logger.exception("[tool_guidance] could not enqueue run observations")

        observed = 0
        for number, judgments in labels.items():
            if recommender is None or not isinstance(examples, dict):
                break
            example = examples.get(number) or examples.get(str(number))
            if not isinstance(example, dict) or example.get("usefulness_observed"):
                continue
            # Averaging preserves the direction of repeated judgments while
            # pulling disagreement toward neutral instead of dropping the call.
            recommender.observe_usefulness(example, sum(judgments) / len(judgments))
            example["usefulness_observed"] = True
            observed += 1
        if observed:
            state.setdefault("trace", []).append(
                {
                    "event": "tool_usefulness_feedback",
                    "labeled_calls": observed,
                }
            )

    @staticmethod
    def _clear_mcp_attachment_store(ctx: AgentContext) -> None:
        """Drop request-local attachment bytes before the query result is retained."""
        content = ctx.request_state.pop("_mcp_content_outputs", None)
        if isinstance(content, dict):
            content.clear()
        ctx.request_state.pop("_local_attachments", None)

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
            "effective_cache_hit_pct": 0.0,
            "estimated_cost_usd": 0.0,
            "llm_requests": [],
        }
