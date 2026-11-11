"""Configure the Agents SDK and construct agents with application defaults."""

from __future__ import annotations

import logging
from typing import Any, cast

from agents import (
    Agent,
    ModelSettings,
    set_default_openai_api,
    set_default_openai_client,
    set_tracing_disabled,
)
from agents.model_settings import Reasoning
from agents.models._openai_shared import get_default_openai_client
from src.llm.gateway_responses_model import GatewayResponsesModel

from src.config import Config
from src.llm.openai_client import OpenAIClients, create_openai_clients

logger = logging.getLogger(__name__)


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
    return Agent(
        name=name,
        instructions=instructions,
        model=GatewayResponsesModel(model=model, openai_client=openai_client),
        tools=tools or [],
        output_type=output_type,
        model_settings=ModelSettings(**settings),
    )


def create_agents_provider(config: Config) -> OpenAIClients:
    clients = create_openai_clients(config)
    install_agents_provider(clients)
    return clients
