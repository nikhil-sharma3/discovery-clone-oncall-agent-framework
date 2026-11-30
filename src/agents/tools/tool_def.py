"""Lightweight tool definition — replaces LangChain's StructuredTool.

Holds a callable, its name/description, and a Pydantic args_schema.
Provides ``.invoke(args)`` for execution. Its Pydantic JSON schema is passed
directly to the openai-agents SDK by ``to_function_tool``.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable

from pydantic import BaseModel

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
    # Agent keys (e.g. core) allowed to use this tool.
    # Empty means excluded from all agent capability catalogs.
    agent_roles: list[str] = field(default_factory=list)
    strict_json_schema: bool = True
    # Successful responses from mapped API tools may authorize exact URLs for
    # the request-scoped fetch_urls tool.
    authorizes_returned_urls: bool = False

    def to_info(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "agent_roles": list(self.agent_roles),
            "args_schema": self.args_schema.model_json_schema(),
        }

    def invoke(self, args: dict) -> str:
        validated = self.args_schema(**args)
        result = str(self.func(**validated.model_dump()))
        char_count = len(result)
        if char_count > _PAGE_RESPONSE_CHARS:
            context = current_request_context.get(None)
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
            return cache_large_tool_output(
                context.request_state, evidence_id, result
            )
        return result
