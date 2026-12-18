"""Request-scoped execution policies shared by all application tools."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
from typing import Any

from agents import RunContextWrapper
from src.agents.agent_context import planned_task_id
from src.agents.tool_selection import is_discovered_mcp_tool, mcp_provider_for_tool
from src.agents.tool_guidance import input_contract_for_tool
from src.agents.tools.secret_scratchpad import (
    redact_sensitive_tree,
    redact_text_secrets,
)
from src.agents.tools.tool_def import ToolDef
from src.llm.evidence_compaction import store_evidence
from src.llm.progress import (
    bind_cancel_token,
    get_cancel_token,
    is_abort_error,
    report_progress,
)
from src.llm.run_context import AgentRunContext, current_request_context
from src.services.metrics import track_tool_call

logger = logging.getLogger(__name__)

QuotaMap = dict[str, tuple[int, str, str]]

_DEDUPABLE_TOOLS = frozenset(
    {
        "search_knowledge",
        "search_atlassian",
        "search_jira",
        "search_confluence",
        "read_auth_context",
        "read_pcomp_context",
        "read_layout_context",
        "read_gql_context",
        "read_hive_schema",
        "read_investigation_evidence",
        "ld_list_projects",
        "ld_list_environments",
        "ld_list_flags",
        "ld_get_flag",
        "ld_get_segment",
    }
)
_LEARNING_ID_RE = re.compile(r"(?m)^learning_id:\s*(\S+)\s*$")
_LEARNING_TITLE_RE = re.compile(r"(?m)^##\s+(.+?)\s*$")
_LEARNING_SEPARATOR = "\n\n---\n\n"
_AUTO_PERSIST_MIN_CHARS = 2_000
_AUTO_PERSIST_SKIP_TOOLS = frozenset(
    {
        "update_investigation",
        "read_investigation_evidence",
        "process_investigation_evidence",
        "read_shared_findings",
        "update_shared_findings",
        "discover_tools",
        "run_local_python",
        "save_learning",
        "search_knowledge",
        "get_current_time",
        "epoch_to_time",
        "time_to_epoch",
        "resolve_runtime_scope",
    }
)


def _tokenize_evidence_payload(raw: str, state: dict[str, Any], *, prefix: str) -> str:
    """Replace sensitive values with {{secret:...}} clipboard refs before KV persistence."""
    stripped = raw.lstrip()
    if stripped.startswith(("{", "[")):
        try:
            parsed = json.loads(raw)
        except (TypeError, ValueError):
            parsed = None
        if isinstance(parsed, (dict, list)):
            tokenized = redact_sensitive_tree(parsed, state, prefix)
            return json.dumps(
                tokenized, ensure_ascii=False, default=str, separators=(",", ":")
            )
    return redact_text_secrets(raw, state, prefix)


def _cache_key(tool_name: str, arguments: dict[str, Any]) -> str:
    normalized = {k: v for k, v in arguments.items() if v is not None}
    if tool_name.startswith("sourcebot_") and "repo" in normalized:
        normalized["repo"] = (
            str(normalized["repo"])
            .removeprefix("https://")
            .removeprefix("github.com/")
            .removeprefix("hotstar/")
        )
    payload = json.dumps(normalized, sort_keys=True, ensure_ascii=False, default=str)
    digest = hashlib.sha1(payload.encode()).hexdigest()[:16]
    return f"{tool_name}::{digest}"


def _known_learning_notice(learnings: dict[str, str]) -> str:
    items = "\n".join(
        f"- {title} (id={learning_id})" for learning_id, title in learnings.items()
    )
    return (
        "These approved learnings are already available to the top-level "
        "agent; their full content is not resent:\n"
        f"{items}\nUse the existing request context instead of searching for them again."
    )


def _filter_known_learnings(result: str, state: dict[str, Any]) -> str:
    known: dict[str, str] = state.setdefault("known_learnings", {})
    fresh: list[str] = []
    repeated: dict[str, str] = {}
    found_learning = False

    for block in result.split(_LEARNING_SEPARATOR):
        id_match = _LEARNING_ID_RE.search(block)
        if id_match is None:
            fresh.append(block)
            continue
        found_learning = True
        learning_id = id_match.group(1)
        title_match = _LEARNING_TITLE_RE.search(block)
        title = title_match.group(1) if title_match else "(untitled learning)"
        if learning_id in known:
            repeated[learning_id] = known[learning_id]
        else:
            known[learning_id] = title
            fresh.append(block)

    if not found_learning:
        return result
    if repeated:
        fresh.append(_known_learning_notice(repeated))
    return _LEARNING_SEPARATOR.join(fresh)


def _request_data(ctx: RunContextWrapper[AgentRunContext]) -> tuple[dict, list, dict]:
    request = current_request_context.get(None) or ctx.context
    return request.request_state, request.tool_calls_log, request.dedup_cache


async def _observe_tool_recommendation(
    request_context: AgentRunContext,
    tool_name: str,
    succeeded: bool,
    *,
    record_call: bool = True,
    call_number: int | None = None,
) -> None:
    state = request_context.request_state
    pending = state.get("_tool_recommendation_pending")
    recommender = state.get("_tool_recommender")
    if not isinstance(pending, dict) or recommender is None:
        return
    if (
        record_call
        and tool_name in pending.get("candidate_names", [])
        and call_number is not None
        and call_number > 0
    ):
        request_context.request_state.setdefault("_tool_recommendation_examples", {})[
            call_number
        ] = {
            "selected": tool_name,
            "context_features": list(pending.get("context_features", [])),
            "scores": dict(pending.get("scores", {})),
            "usefulness_observed": False,
        }
    if pending.get("observed"):
        return
    pending["observed"] = True
    feedback = await asyncio.to_thread(
        recommender.observe,
        pending,
        tool_name,
        succeeded,
    )
    if feedback:
        if call_number is not None:
            feedback["call_number"] = call_number
        state.setdefault("trace", []).append(
            {"event": "tool_recommendation_feedback", **feedback}
        )


def _tool_result_succeeded(output: str) -> bool:
    result = output.lstrip().lower()
    if result.startswith(
        (
            "error",
            "tool error",
            "mcp tool reported an error",
            "tool execution failed",
            "authentication required",
        )
    ):
        return False
    if re.match(
        r"^\[source: [^\]]+\]\s*(?:snippet:\s*)?mcp tool reported an error",
        result,
    ):
        return False
    return not bool(re.search(r'"error"\s*:\s*true', result[:1000]))


def _dedup_result(
    tool: ToolDef,
    arguments: dict[str, Any],
    state: dict,
    tool_log: list,
    cache: dict,
) -> tuple[str | None, str | None]:
    if tool.name not in _DEDUPABLE_TOOLS and not is_discovered_mcp_tool(tool.name):
        return None, None

    key = _cache_key(tool.name, arguments)
    shared_cache = state.setdefault("_read_tool_cache", {})
    cached = shared_cache.get(key)
    if cached is None:
        return key, None
    # A fresh agent must receive the evidence, not a reference to another
    # agent's private conversation. Subsequent repeats in this context are brief.
    first_in_context = key not in cache
    cache[key] = cached
    if first_in_context:
        tool_log.append(
            {"tool": tool.name, "input": arguments, "output": cached, "dedup": True}
        )
        return key, cached

    known = state.get("known_learnings", {})
    result = (
        _known_learning_notice(known)
        if tool.name == "search_knowledge" and known
        else (
            f"(cached result for {tool.name} with identical input — previously returned "
            f"{len(cached)} bytes. Do not call this tool again with the same input; "
            "use the response you already have.)"
        )
    )
    logger.debug("[tool] %s dedup_hit key=%s prev_len=%d", tool.name, key, len(cached))
    tool_log.append(
        {
            "tool": tool.name,
            "input": arguments,
            "output": result,
            "dedup": True,
            "cached_output_len": len(cached),
        }
    )
    return key, result


def _consume_quota(tool_name: str, quotas: QuotaMap | None, state: dict) -> str | None:
    if not quotas or tool_name not in quotas:
        return None
    maximum, key, label = quotas[tool_name]
    current = state.setdefault(key, 0)
    if current >= maximum:
        return f"Error: exceeded maximum {label} calls ({maximum}) for this request"
    state[key] = current + 1
    return None


async def invoke_tool(ctx, tool, arguments, *, quotas):
    # Serialize only identical cacheable reads within this investigation. The
    # waiter rechecks the result cache, so transient failures remain retryable.
    state, _, _ = _request_data(ctx)
    if tool.name in _DEDUPABLE_TOOLS or is_discovered_mcp_tool(tool.name):
        key = _cache_key(tool.name, arguments)
        locks = state.setdefault("_tool_read_locks", {})
        async with locks.setdefault(key, asyncio.Lock()):
            return await _invoke_tool(ctx, tool, arguments, quotas=quotas)
    return await _invoke_tool(ctx, tool, arguments, quotas=quotas)


async def _invoke_tool(  # noqa: C901
    ctx: RunContextWrapper[AgentRunContext],
    tool: ToolDef,
    arguments: dict[str, Any],
    *,
    quotas: QuotaMap | None,
) -> str:
    state, tool_log, cache = _request_data(ctx)
    request_context = current_request_context.get(None) or ctx.context
    cancel_token = get_cancel_token(state)
    if cancel_token is not None and cancel_token.is_cancelled():
        raise asyncio.CancelledError("Aborted by user.")
    guidance = state.get("_core_peer_guidance", {}).get(planned_task_id.get())
    roles = getattr(ctx.context, "active_agents", ())
    if (
        guidance
        and roles
        and roles[-1] == guidance["agent"]
        and not guidance.get("delivered")
    ):
        return (
            "CORE redirected this task after the model turn began. This tool call was skipped. "
            "Apply the updated direction on the next turn."
        )
    cache_key, cached_result = _dedup_result(tool, arguments, state, tool_log, cache)
    if cached_result is not None:
        return cached_result

    quota_error = _consume_quota(tool.name, quotas, state)
    if quota_error:
        await _observe_tool_recommendation(
            request_context,
            tool.name,
            False,
            record_call=False,
        )
        return quota_error

    started = time.monotonic()
    input_contract = input_contract_for_tool(tool)
    report_progress(
        request_context.progress_callback,
        "tool",
        f"Using {tool.name.replace('_', ' ')}",
    )
    if cancel_token is not None and cancel_token.is_cancelled():
        raise asyncio.CancelledError("Aborted by user.")

    def _run_tool():
        with bind_cancel_token(cancel_token):
            return tool.invoke(arguments)

    try:
        result = await asyncio.to_thread(_run_tool)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        if is_abort_error(exc) or (
            cancel_token is not None and cancel_token.is_cancelled()
        ):
            raise asyncio.CancelledError("Aborted by user.") from exc
        track_tool_call(tool.name, "failure", time.monotonic() - started)
        report_progress(
            request_context.progress_callback,
            "tool",
            f"{tool.name.replace('_', ' ')} failed",
        )
        logger.error("Tool %s failed: %s", tool.name, exc, exc_info=True)
        result = f"Tool error ({tool.name}): {exc}"
        call_number = tool_log.append(
            {
                "tool": tool.name,
                "input": redact_sensitive_tree(
                    arguments, state, prefix=f"tool.{tool.name}.input"
                ),
                "output": result,
                "status": "failure",
                "duration_ms": round((time.monotonic() - started) * 1000),
                "input_contract": input_contract,
                **({"internal": True} if tool.name == "discover_tools" else {}),
            }
        )
        await _observe_tool_recommendation(
            request_context,
            tool.name,
            False,
            call_number=call_number if isinstance(call_number, int) else None,
        )
        return result

    if cancel_token is not None and cancel_token.is_cancelled():
        raise asyncio.CancelledError("Aborted by user.")
    result_lower = result.lstrip().lower()
    provider = mcp_provider_for_tool(tool.name)
    if provider and "authentication required" in result_lower:
        state.setdefault("_mcp_blocked_providers", set()).add(provider)
    if provider and "tool has been removed from the server" in result_lower:
        state.setdefault("_mcp_blocked_tools", set()).add(tool.name)

    succeeded = _tool_result_succeeded(result)
    status = "success" if succeeded else "failure"
    try:
        result_metadata = json.loads(result)
    except (TypeError, ValueError):
        result_metadata = None
    existing_evidence_id = None
    if isinstance(result_metadata, dict) and isinstance(
        result_metadata.get("evidence_id"), str
    ):
        existing_evidence_id = result_metadata["evidence_id"]
        source_record = (state.get("_evidence_source_records") or {}).get(
            existing_evidence_id
        )
        raw_output = (state.get("_evidence_outputs") or {}).get(existing_evidence_id)
        if source_record is not None and raw_output is not None:
            source_record["status"] = (
                "succeeded" if _tool_result_succeeded(str(raw_output)) else "failed"
            )
    if (
        succeeded
        and isinstance(result, str)
        and len(result) >= _AUTO_PERSIST_MIN_CHARS
        and tool.name not in _AUTO_PERSIST_SKIP_TOOLS
        and not tool.name.startswith("delegate_to_")
        and not (
            existing_evidence_id
            and existing_evidence_id in (state.get("_evidence_outputs") or {})
        )
        and not re.search(r"evidence_id=[A-Za-z0-9_:-]+", result)
    ):
        auto_eid = (
            f"tool:{tool.name}:"
            + hashlib.sha256(result.encode("utf-8", errors="replace")).hexdigest()[:12]
        )
        if auto_eid not in (state.get("_evidence_outputs") or {}):
            safe_payload = _tokenize_evidence_payload(
                result, state, prefix=f"tool.{tool.name}"
            )
            store_evidence(
                state,
                auto_eid,
                safe_payload,
                source_tool=tool.name,
                summary=f"{tool.name} output ({len(safe_payload):,} chars)",
                content_type=(
                    "json" if safe_payload.lstrip().startswith(("{", "[")) else "text"
                ),
            )
    if (
        succeeded
        and isinstance(result, str)
        and tool.name
        not in {
            "fetch_urls",
            "replay_user_curl",
            "run_local_python",
            "read_investigation_evidence",
            "process_investigation_evidence",
            "read_shared_findings",
            "discover_tools",
        }
        and not tool.name.startswith("delegate_to_")
    ):
        result = redact_text_secrets(result, state, prefix=f"tool.{tool.name}")
    track_tool_call(tool.name, status, time.monotonic() - started)
    if cancel_token is not None and cancel_token.is_cancelled():
        raise asyncio.CancelledError("Aborted by user.")
    if succeeded:
        try:
            from src.agents.tools.code_index_tools import (
                get_default_code_index_repo,
                ingest_github_mcp_tool_output,
            )

            code_index_repo = (
                state.get("_code_index_repo") or get_default_code_index_repo()
            )
            if code_index_repo is not None:
                await asyncio.to_thread(
                    ingest_github_mcp_tool_output,
                    code_index_repo,
                    tool.name,
                    arguments,
                    result,
                )
        except Exception:
            logger.debug(
                "[code_index] passive GitHub MCP ingest hook skipped for %s",
                tool.name,
                exc_info=True,
            )
    if tool.name == "search_knowledge":
        result = _filter_known_learnings(result, state)

    quota_info = ""
    if quotas and tool.name in quotas:
        maximum, key, label = quotas[tool.name]
        quota_info = f" {label}={state.get(key, 0)}/{maximum}"
    logger.debug("[tool] %s output_len=%d%s", tool.name, len(result), quota_info)
    if cancel_token is not None and cancel_token.is_cancelled():
        raise asyncio.CancelledError("Aborted by user.")
    report_progress(
        request_context.progress_callback,
        "tool",
        f"Finished {tool.name.replace('_', ' ')} ({status})",
    )

    call_number = tool_log.append(
        {
            "tool": tool.name,
            "input": redact_sensitive_tree(
                arguments, state, prefix=f"tool.{tool.name}.input"
            ),
            "output": result,
            "status": status,
            "duration_ms": round((time.monotonic() - started) * 1000),
            "input_contract": input_contract,
            **({"internal": True} if tool.name == "discover_tools" else {}),
        }
    )
    await _observe_tool_recommendation(
        request_context,
        tool.name,
        succeeded,
        call_number=call_number if isinstance(call_number, int) else None,
    )
    if cache_key is not None and status == "success":
        cache[cache_key] = result
        state.setdefault("_read_tool_cache", {})[cache_key] = result
    return result
