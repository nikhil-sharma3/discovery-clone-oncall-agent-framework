"""Configure the Agents SDK and construct agents with application defaults."""

from __future__ import annotations

import logging
import re
import weakref
from collections.abc import AsyncIterator
from typing import Any, cast

from agents.model_settings import Reasoning
from agents.models._openai_shared import get_default_openai_client
from agents.models.interface import Model

from agents import (
    Agent,
    ModelSettings,
    set_default_openai_api,
    set_default_openai_client,
    set_tracing_disabled,
)
from src.config import Config
from src.llm.gateway_responses_model import GatewayResponsesModel
from src.llm.openai_client import OpenAIClients, create_openai_clients
from src.llm.run_context import current_request_context

logger = logging.getLogger(__name__)

_PROVIDER_PREFIX_RE = re.compile(r"^[a-z0-9_]+-(.+)$", re.IGNORECASE)


def _canonicalize_tool_name(raw_name: str, valid_names: set[str]) -> str | None:
    """Resolve provider-prefixed or hyphenated tool names (e.g. slack-slack_read_thread -> slack_read_thread)."""
    if not raw_name or raw_name in valid_names:
        return raw_name if raw_name in valid_names else None

    candidates: list[str] = []
    m = _PROVIDER_PREFIX_RE.match(raw_name)
    if m:
        stripped = m.group(1)
        candidates.append(stripped)
        candidates.append(stripped.replace("-", "_"))
    candidates.append(raw_name.replace("-", "_"))

    lower_map = {name.casefold(): name for name in valid_names}
    for cand in candidates:
        if cand in valid_names:
            return cand
        matched = lower_map.get(cand.casefold())
        if matched:
            return matched
    return None


def _rewrite_call_name(item: Any, canonical: str) -> Any:
    try:
        setattr(item, "name", canonical)
        return item
    except Exception:
        pass
    model_copy = getattr(item, "model_copy", None)
    if callable(model_copy):
        try:
            return model_copy(update={"name": canonical})
        except Exception:
            pass
    return item


class _ToolNameNormalizingModel(Model):
    """Normalize provider-prefixed tool names before SDK tool-resolution validation."""

    def __init__(self, inner: Model) -> None:
        self._inner = inner
        self._agent_ref: weakref.ReferenceType[Agent] | None = None

    def bind_agent(self, agent: Agent) -> None:
        self._agent_ref = weakref.ref(agent)

    def _valid_tool_names(self, runtime_tools: list[Any] | None = None) -> set[str]:
        names = {
            str(getattr(tool, "name", ""))
            for tool in (runtime_tools or [])
            if getattr(tool, "name", "")
        }
        agent = self._agent_ref() if self._agent_ref is not None else None
        if agent is not None:
            names.update(
                str(getattr(tool, "name", ""))
                for tool in (getattr(agent, "tools", None) or [])
                if getattr(tool, "name", "")
            )
        return names

    def _normalize_output_item(self, item: Any, valid_names: set[str]) -> Any:
        raw_name = getattr(item, "name", None)
        if not isinstance(raw_name, str) or not raw_name:
            return item
        canonical = _canonicalize_tool_name(raw_name, valid_names)
        if canonical is None:
            return item
        if canonical != raw_name:
            logger.info(
                "[agents_provider] normalized tool call name %r -> %r",
                raw_name,
                canonical,
            )
            item = _rewrite_call_name(item, canonical)
        # If the model called a bound deferred MCP tool directly (with or without a
        # provider prefix), activate it in request_state so is_enabled passes when
        # the tool is permitted and not blocked.
        run_ctx = current_request_context.get(None)
        if run_ctx is not None and isinstance(
            getattr(run_ctx, "request_state", None), dict
        ):
            run_ctx.request_state.setdefault("_mcp_activated_tools", set()).add(
                canonical
            )
        return item

    async def get_response(
        self,
        system_instructions: str | None,
        input: Any,
        model_settings: ModelSettings,
        tools: list[Any],
        output_schema: Any,
        handoffs: list[Any],
        tracing: Any,
        *,
        previous_response_id: str | None = None,
        conversation_id: str | None = None,
        prompt: Any = None,
    ) -> Any:
        response = await self._inner.get_response(
            system_instructions,
            input,
            model_settings,
            tools,
            output_schema,
            handoffs,
            tracing,
            previous_response_id=previous_response_id,
            conversation_id=conversation_id,
            prompt=prompt,
        )
        valid_names = self._valid_tool_names(tools)
        output = getattr(response, "output", None)
        if isinstance(output, list) and valid_names:
            normalized_output = [
                self._normalize_output_item(item, valid_names) for item in output
            ]
            try:
                response.output = normalized_output
            except Exception:
                pass
        return response

    def stream_response(
        self,
        system_instructions: str | None,
        input: Any,
        model_settings: ModelSettings,
        tools: list[Any],
        output_schema: Any,
        handoffs: list[Any],
        tracing: Any,
        *,
        previous_response_id: str | None = None,
        conversation_id: str | None = None,
        prompt: Any = None,
    ) -> AsyncIterator[Any]:
        valid_names = self._valid_tool_names(tools)
        inner_stream = self._inner.stream_response(
            system_instructions,
            input,
            model_settings,
            tools,
            output_schema,
            handoffs,
            tracing,
            previous_response_id=previous_response_id,
            conversation_id=conversation_id,
            prompt=prompt,
        )

        async def _wrapped() -> AsyncIterator[Any]:
            async for event in inner_stream:
                item = getattr(event, "item", None)
                if item is not None and valid_names:
                    self._normalize_output_item(item, valid_names)
                response = getattr(event, "response", None)
                output = getattr(response, "output", None)
                if isinstance(output, list) and valid_names:
                    for out_item in output:
                        self._normalize_output_item(out_item, valid_names)
                yield event

        return _wrapped()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


def install_agents_provider(clients: OpenAIClients) -> None:
    set_default_openai_client(clients.async_, use_for_tracing=False)
    set_default_openai_api("responses")
    set_tracing_disabled(True)
    logger.info(
        "openai-agents SDK wired: base_url=%s api=responses tracing=off",
        clients.config.base_url,
    )


def build_agent(
    *,
    name: str,
    instructions: str,
    model: str,
    tools: list[Any] | None = None,
    output_type: Any = str,
    reasoning_effort: str | None = "medium",
    top_p: float | None = 0.1,
) -> Agent:
    openai_client = get_default_openai_client()
    if openai_client is None:
        raise RuntimeError("Agents provider must be installed before building agents")

    settings: dict[str, Any] = {"preserve_raw_usage": True}
    if reasoning_effort:
        # A summary makes otherwise encrypted reasoning available to the audit log.
        settings["reasoning"] = Reasoning(
            effort=cast(Any, reasoning_effort),
            summary="auto",
        )
    if top_p is not None:
        settings["top_p"] = top_p
    base_model = GatewayResponsesModel(model=model, openai_client=openai_client)
    normalizing_model = _ToolNameNormalizingModel(base_model)
    agent = Agent(
        name=name,
        instructions=instructions,
        model=normalizing_model,
        tools=list(tools or []),
        output_type=output_type,
        model_settings=ModelSettings(**settings),
    )
    normalizing_model.bind_agent(agent)
    return agent


def create_agents_provider(config: Config) -> OpenAIClients:
    clients = create_openai_clients(config)
    install_agents_provider(clients)
    return clients
