"""Shared agent tool for executing small Python analyses in the sandbox worker."""

from __future__ import annotations

import base64
import json
import os
import re
from typing import Any

import requests
from pydantic import BaseModel, Field

from src.agents.tools.tool_def import ToolDef
from src.llm.run_context import current_request_context

_MAX_FILE_BYTES = 500 * 1024 * 1024
_MAX_TOTAL_FILE_BYTES = 500 * 1024 * 1024
_FILE_REF = re.compile(r"\[mcp-content-for-model:([a-f0-9]{24})\]")
_SAFE_NAME = re.compile(r"[^A-Za-z0-9._-]+")


class RunPythonInput(BaseModel):
    code: str = Field(description="Python 3 code to run in the isolated worker.")
    files: list[str] = Field(
        default_factory=list,
        description=(
            "Optional filenames from the current request's attachments. "
            "Selected files are written "
            "to the worker's temporary directory using their original basenames."
        ),
    )


def _current_files(state: dict[str, Any]) -> dict[str, dict[str, Any]]:
    store = state.get("_mcp_content_outputs", {})
    files: dict[str, dict[str, Any]] = {}
    for attachment in state.get("_playground_attachments", []):
        match = _FILE_REF.search(str(attachment.get("reference", "")))
        if match and match.group(1) in store:
            content = store[match.group(1)]
            name = str(
                attachment.get("filename", content.get("filename", "attachment.bin"))
            )
            files[name] = content
    for content in store.values():
        name = str(content.get("filename", ""))
        if name:
            files.setdefault(name, content)
    return files


def _encode_selected_files(
    state: dict[str, Any], selected: list[str]
) -> tuple[dict[str, str] | None, str | None]:
    available = _current_files(state)
    inputs: dict[str, str] = {}
    total_bytes = 0
    for requested_name in selected:
        content = available.get(requested_name)
        if content is None:
            choices = ", ".join(sorted(available)) or "none"
            return None, (
                f"Error: Attachment {requested_name!r} is not available in this request. "
                f"Available: {choices}."
            )
        try:
            raw = base64.b64decode(content["data"], validate=True)
        except (KeyError, ValueError, TypeError):
            return None, (
                f"Error: Attachment {requested_name!r} is not available as raw bytes."
            )
        if len(raw) > _MAX_FILE_BYTES:
            return None, (
                f"Error: Attachment {requested_name!r} exceeds the 500 MiB per-file limit."
            )
        total_bytes += len(raw)
        if total_bytes > _MAX_TOTAL_FILE_BYTES:
            return None, "Error: Selected attachments exceed the 500 MiB total limit."
        safe_name = _SAFE_NAME.sub("_", os.path.basename(requested_name))
        safe_name = safe_name.strip("._")[:120] or "attachment.bin"
        inputs[safe_name] = base64.b64encode(raw).decode("ascii")
    return inputs, None


def _invoke_worker(endpoint: str, code: str, inputs: dict[str, str]) -> str:
    try:
        response = requests.post(
            endpoint,
            json={"code": code, "files": inputs},
            timeout=(10, 180),
        )
        response.raise_for_status()
        payload = response.json()
    except requests.RequestException as exc:
        return (
            f"Error: Isolated Python worker is unavailable: {exc.__class__.__name__}."
        )
    except ValueError:
        return "Error: Isolated Python worker returned an unreadable response."
    return json.dumps(payload, ensure_ascii=False)


def create_python_execution_tools() -> list[ToolDef]:
    endpoint = os.getenv("PYTHON_WORKER_URL", "").strip().rstrip("/")
    if not endpoint:
        return []

    def run_python(code: str, files: list[str] | None = None) -> str:
        if not code.strip():
            return "Error: Python code cannot be empty."
        if len(code.encode("utf-8")) > 64 * 1024:
            return "Error: Python code exceeds the 64 KiB limit."
        inputs, error = _encode_selected_files(
            current_request_context.get().request_state, files or []
        )
        if error:
            return error
        return _invoke_worker(endpoint, code, inputs or {})

    return [
        ToolDef(
            name="run_python",
            description=(
                "Run bounded Python 3 analysis in the isolated Python worker. Use it for "
                "calculations, structured data parsing, and examining request attachments "
                "such as HAR, CHLS exports, XML, JSON, CSV, or images' metadata. The worker "
                "has no access to agent credentials or external network. For an attachment, "
                "pass its exact filename in files; it will be available in the temporary "
                "working directory. Python's standard library is available."
            ),
            func=run_python,
            args_schema=RunPythonInput,
            agent_roles=[
                "core",
                "pcomp",
                "gql_router",
                "layout_service",
                "auth_services",
                "deployment",
                "launchdarkly",
                "atlassian",
                "coralogix",
            ],
        )
    ]
