"""Normalize gateway aliases only to tools advertised in this model request."""

import logging
import json
import re

from agents.models.openai_responses import OpenAIResponsesModel

from src.integrations.read_only_mcp_client import _canonical_remote_name
from src.llm.investigation_budget import reserve_model_input, release_model_input
from src.llm.run_context import current_request_context

logger = logging.getLogger(__name__)
_PROVIDERS = ("harness", "github", "sourcebot", "coralogix", "rovo", "eks", "slack")


def normalize_tool_names(output: list, advertised_names: set[str]) -> None:
    for item in output:
        if getattr(item, "type", None) != "function_call" or item.name in advertised_names:
            continue
        original = item.name
        normalized = re.sub(r"[^a-zA-Z0-9]+", "_", original).strip("_").lower()
        matches = set()
        for name in advertised_names:
            if normalized == name.lower():
                matches.add(name)
            for provider in _PROVIDERS:
                if name.startswith(provider + "_") and normalized.startswith(provider + "_"):
                    if _canonical_remote_name(provider, original) == _canonical_remote_name(provider, name):
                        matches.add(name)
        if len(matches) == 1:
            item.name = matches.pop()
            logger.info("Normalized gateway tool alias %s -> %s", original, item.name)


class GatewayResponsesModel(OpenAIResponsesModel):
    """The application uses non-streaming Runner.run; SSE carries progress only."""

    async def get_response(self, *args, **kwargs):
        tools = kwargs.get("tools", args[3] if len(args) > 3 else [])
        reservation = reserve_model_input(
            tools, kwargs.get("input", args[1] if len(args) > 1 else ""),
            kwargs.get("system_instructions", args[0] if args else ""),
        )
        result = None
        try:
            result = await super().get_response(*args, **kwargs)
            names = {tool.name for tool in tools if getattr(tool, "name", None)}
            normalize_tool_names(result.output, names)
            repair_deferred_calls(result.output, names)
            return result
        finally:
            release_model_input(reservation, result)


def repair_deferred_calls(output: list, advertised_names: set[str]) -> None:
    """A call to an unbound tool becomes discovery, never an unvalidated remote call."""
    if "discover_tools" not in advertised_names:
        return
    run = current_request_context.get(None)
    known = set(run.request_state.get("_available_tool_names", [])) if run else set()
    for item in output:
        if getattr(item, "type", None) != "function_call" or item.name in advertised_names:
            continue
        original = item.name
        normalized = re.sub(r"[^a-zA-Z0-9]+", "_", original).strip("_").lower()
        matches = {name for name in known if name.lower() == normalized}
        for provider in _PROVIDERS:
            matches.update(name for name in known if name.startswith(provider + "_")
                           and normalized.startswith(provider + "_")
                           and _canonical_remote_name(provider, original) == _canonical_remote_name(provider, name))
        item.name = "discover_tools"
        item.arguments = json.dumps({"search": next(iter(matches)) if len(matches) == 1 else normalized,
                                     "offset": 0, "activate": sorted(matches) if len(matches) == 1 else []})
        if run:
            run.request_state.setdefault("trace", []).append({
                "event": "deferred_tool_discovered", "requested_tool": original[:160],
                "detail": "Tool was not bound; discover its schema before retrying with validated arguments.",
            })
