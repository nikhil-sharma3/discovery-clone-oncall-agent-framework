"""Lightweight tool definition — replaces LangChain's StructuredTool.

Holds a callable, its name/description, and a Pydantic args_schema.
Provides ``.invoke(args)`` for execution. Its Pydantic JSON schema is passed
directly to the openai-agents SDK by ``to_function_tool``.
"""

from __future__ import annotations

import json
import logging
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable

from pydantic import BaseModel

from src.agents.tool_selection import is_discovered_mcp_tool, mcp_provider_for_tool
from src.agents.tools.secret_scratchpad import (
    redact_known_secrets,
    redact_sensitive_tree,
    redact_text_secrets,
    redact_tool_payload,
    resolve_secret_refs,
)
from src.llm.evidence_compaction import cache_large_tool_output
from src.llm.run_context import current_request_context

logger = logging.getLogger(__name__)

# Page very large results by characters, not words. Minified JSON may have no
# whitespace while still being large. Ordinary large results are compacted by
# evidence_compaction before the next model call.
_PAGE_RESPONSE_CHARS = 500_000


@dataclass
class ToolDef:
    name: str
    description: str
    func: Callable[..., Any]
    args_schema: type[BaseModel]
    # Preferred roles for shared reads, allowed roles for other tools.
    # Empty means excluded from all agent capability catalogs.
    agent_roles: list[str] = field(default_factory=list)
    strict_json_schema: bool = True
    # Successful responses from mapped API tools may authorize exact URLs for
    # the request-scoped fetch_urls tool.
    authorizes_returned_urls: bool = False

    shared_read: bool = False

    def available_to(self, role: str) -> bool:
        return role in self.agent_roles or (self.shared_read and bool(self.agent_roles))

    def needs_discovery(self, scope: str) -> bool:
        role = scope.removeprefix("knowledge:")
        return is_discovered_mcp_tool(self.name) or (
            self.shared_read
            and role not in {"core", "verification"}
            and role not in self.agent_roles
        )

    def to_info(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "agent_roles": list(self.agent_roles),
            "shared_read": self.shared_read,
            "args_schema": self.args_schema.model_json_schema(),
        }

    def invoke(self, args: dict) -> str:  # noqa: C901
        context = current_request_context.get(None)
        request_state = context.request_state if context is not None else {}
        raw_args = dict(args)
        resolved_args = resolve_secret_refs(raw_args, request_state)
        validated = self.args_schema(**resolved_args)
        resolved_input = validated.model_dump()
        tool_input = redact_sensitive_tree(
            raw_args, request_state, prefix=f"tool.{self.name}.input"
        )
        call_log_start = len(context.tool_calls_log) if context is not None else 0
        try:
            result = str(self.func(**resolved_input))
        except Exception as error:
            safe_error = redact_text_secrets(
                str(error), request_state, prefix=f"tool.{self.name}.error"
            )
            raise RuntimeError(f"{type(error).__name__}: {safe_error}") from None
        finally:
            if context is not None:
                for call in context.tool_calls_log[call_log_start:]:
                    for key in ("input", "output"):
                        if key in call:
                            call[key] = redact_known_secrets(call[key], request_state)
        result = redact_tool_payload(
            str(redact_known_secrets(result, request_state)),
            request_state,
            prefix=f"tool.{self.name}",
        )

        def remember_cached_source(evidence_id: str) -> None:
            if context is None or evidence_id not in context.request_state.get(
                "_evidence_outputs", {}
            ):
                return
            sources = context.request_state.setdefault("_evidence_source_records", {})
            sources.setdefault(
                evidence_id,
                {
                    "tool": self.name,
                    "input": tool_input,
                    "status": "succeeded",
                    "provider": mcp_provider_for_tool(self.name) or "local",
                },
            )

        char_count = len(result)
        if char_count > _PAGE_RESPONSE_CHARS:
            if context is None:
                logger.warning(
                    "Tool %s response has no request context for evidence paging: %d chars",
                    self.name,
                    char_count,
                )
                return (
                    f"Error: Response too large ({char_count} chars) and no request context "
                    "is available to page it. Narrow the query and retry."
                )
            evidence_id = f"tool-output-{uuid.uuid4().hex}"
            page = cache_large_tool_output(
                context.request_state,
                evidence_id,
                result,
                source_tool=self.name,
                summary=f"{self.name} large output ({char_count:,} chars)",
            )
            remember_cached_source(evidence_id)
            return page
        if context is not None:
            try:
                response = json.loads(result)
            except (TypeError, ValueError):
                response = None
            if isinstance(response, dict) and isinstance(
                response.get("evidence_id"), str
            ):
                remember_cached_source(response["evidence_id"])
        return result
