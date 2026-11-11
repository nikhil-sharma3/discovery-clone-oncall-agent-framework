"""Sync and async OpenAI clients configured for the Bifrost proxy."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from typing import Any

import openai

from src.config import Config, LLMConfig
from src.services.llm.token_tracker import get_token_tracker

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class OpenAIClients:
    sync: openai.OpenAI
    async_: openai.AsyncOpenAI
    config: LLMConfig

    def create_response(self, *, model: str, service: str, **request: Any) -> Any:
        try:
            response = self.sync.responses.create(model=model, **request)
        except Exception as error:
            _record_failed_request(
                model=model, service=service, request=request, error=error
            )
            raise
        _record_response_usage(
            response, model=model, service=service, request=request
        )
        return response

    def json_response(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        service: str,
        model: str | None = None,
        max_output_tokens: int = 1024,
        raise_errors: bool = False,
    ) -> dict:
        resolved_model = model or self.config.model_id
        try:
            response = self.create_response(
                model=resolved_model,
                service=service,
                instructions=system_prompt,
                input=user_prompt,
                max_output_tokens=max_output_tokens,
                top_p=0.1,
                reasoning={"effort": "none"},
            )
        except Exception as exc:
            if raise_errors:
                raise
            logger.warning("[openai_client.json_response] call failed: %s", exc)
            return {}
        return _parse_json_reply(extract_response_text(response))


def _parse_json_reply(text: str) -> dict:
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end <= start:
        return {}
    try:
        parsed = json.loads(text[start : end + 1])
    except json.JSONDecodeError as exc:
        logger.debug(
            "[openai_client.json_response] parse failed: %s text=%r",
            exc,
            text[:200],
        )
        return {}
    return parsed if isinstance(parsed, dict) else {}


def extract_response_text(response: object) -> str:
    output_text = getattr(response, "output_text", None)
    if isinstance(output_text, str):
        return output_text

    parts: list[str] = []
    for item in getattr(response, "output", []) or []:
        for content in getattr(item, "content", []) or []:
            if getattr(content, "type", None) == "output_text":
                text = getattr(content, "text", None)
                if isinstance(text, str):
                    parts.append(text)
    return "".join(parts)


def _record_response_usage(
    response: object, *, model: str, service: str, request: dict[str, Any]
) -> None:
    tracker = get_token_tracker()
    if tracker is None:
        return

    usage = getattr(response, "usage", None)
    raw_usage = usage.model_dump() if hasattr(usage, "model_dump") else None
    response_text = extract_response_text(response)
    tracker.track_request(
        model=model,
        service=service,
        response_id=getattr(response, "id", None),
        raw_usage=raw_usage,
        tools_called=[],
        response_text=response_text,
        system_prompt=request.get("instructions"),
        input_items=request.get("input"),
        tools_available=request.get("tools", []),
        status=str(getattr(response, "status", "completed")),
        error=str(getattr(response, "incomplete_details", "") or "") or None,
    )


def _record_failed_request(
    *, model: str, service: str, request: dict[str, Any], error: Exception
) -> None:
    tracker = get_token_tracker()
    if tracker is None:
        return
    tracker.track_request(
        model=model,
        service=service,
        raw_usage=None,
        system_prompt=request.get("instructions"),
        input_items=request.get("input"),
        tools_available=request.get("tools", []),
        status="error",
        error=str(error),
    )


def create_openai_clients(config: Config) -> OpenAIClients:
    llm = config.llm
    if not llm.api_key:
        raise ValueError("BIFROST_LLM_API_KEY is required for the Bifrost LLM proxy")

    client_options = {
        "base_url": llm.base_url.rstrip("/"),
        "api_key": llm.api_key,
        "timeout": llm.timeout_seconds,
        "default_headers": {llm.api_key_header: llm.api_key},
        "max_retries": 0,
    }
    logger.info("Initializing OpenAI client: base_url=%s", client_options["base_url"])
    return OpenAIClients(
        sync=openai.OpenAI(**client_options),
        async_=openai.AsyncOpenAI(**client_options),
        config=llm,
    )
