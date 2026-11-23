"""Lightweight tool definition — replaces LangChain's StructuredTool.

Holds a callable, its name/description, and a Pydantic args_schema.
Provides ``.invoke(args)`` for execution. Its Pydantic JSON schema is passed
directly to the openai-agents SDK by ``to_function_tool``.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Callable

from pydantic import BaseModel

logger = logging.getLogger(__name__)

# Cap by characters, not words. A word count (str.split()) is blind to
# minified JSON — a large blob with no whitespace counts as a few "words"
# while being tens of thousands of tokens, sailing past the guard. Character
# length tracks true payload size regardless of whitespace. Large results are
# paged before being sent to an LLM when investigation evidence tools are available.
MAX_RESPONSE_CHARS = 500_000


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
        if char_count > MAX_RESPONSE_CHARS:
            logger.warning(
                "Tool %s response discarded: %d chars > %d limit",
                self.name,
                char_count,
                MAX_RESPONSE_CHARS,
            )
            return (
                f"Error: Response too large ({char_count} chars, max {MAX_RESPONSE_CHARS}). "
                f"Narrow the query (filters/limits/time range) and retry."
            )
        return result
