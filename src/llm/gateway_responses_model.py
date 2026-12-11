"""Normalize gateway aliases only to tools advertised in this model request."""

import logging
import re

from agents.models.openai_responses import OpenAIResponsesModel

from src.integrations.read_only_mcp_client import _canonical_remote_name
from src.llm.investigation_budget import run_with_investigation_budget

logger = logging.getLogger(__name__)
_PROVIDERS = ("harness", "github", "sourcebot", "coralogix", "rovo", "eks")


def normalize_tool_names(output: list, advertised_names: set[str]) -> None:
    for item in output:
        if (
            getattr(item, "type", None) != "function_call"
            or item.name in advertised_names
        ):
            continue
        original = item.name
        normalized = re.sub(r"[^a-zA-Z0-9]+", "_", original).strip("_").lower()
        matches = set()
        for name in advertised_names:
            if normalized == name.lower():
                matches.add(name)
            for provider in _PROVIDERS:
                if name.startswith(provider + "_") and normalized.startswith(
                    provider + "_"
                ):
                    if _canonical_remote_name(
                        provider, original
                    ) == _canonical_remote_name(provider, name):
                        matches.add(name)
        if len(matches) == 1:
            item.name = matches.pop()
            logger.info("Normalized gateway tool alias %s -> %s", original, item.name)


class GatewayResponsesModel(OpenAIResponsesModel):
    """The application uses non-streaming Runner.run; SSE carries progress only."""

    async def get_response(self, *args, **kwargs):
        # Stable tool ordering keeps otherwise identical prompt prefixes aligned
        # across requests, improving provider-side prompt-cache reuse.
        args = list(args)
        tools = list(kwargs.get("tools", args[3] if len(args) > 3 else []) or [])
        tools.sort(
            key=lambda tool: (str(getattr(tool, "name", "")), type(tool).__name__)
        )
        if "tools" in kwargs:
            kwargs["tools"] = tools
        elif len(args) > 3:
            args[3] = tools

        async def request():
            result = await super(GatewayResponsesModel, self).get_response(
                *args, **kwargs
            )
            normalize_tool_names(
                result.output,
                {tool.name for tool in tools if getattr(tool, "name", None)},
            )
            return result

        return await run_with_investigation_budget(tools, request)
