"""Read-only GitHub Actions endpoints using the existing PAT."""

import json
import logging
from typing import Literal, get_args

import requests
from pydantic import BaseModel, Field

from src.agents.agent_context import AgentRole
from src.agents.tools.tool_def import ToolDef
from src.integrations.repository_diagnostics import repository_diagnostic

logger = logging.getLogger(__name__)


class GitHubActionsInput(BaseModel):
    repo: str
    operation: Literal["runs", "run", "jobs", "job", "logs"]
    run_id: int | None = Field(default=None, ge=1)
    job_id: int | None = Field(default=None, ge=1)
    page: int = Field(default=1, ge=1)
    branch: str = Field(default="", max_length=200)
    status: str = Field(default="", max_length=50)
    offset: int | None = Field(
        default=None,
        ge=0,
        description="Explicit line offset inside the captured byte window; omitted selects error excerpts or tail.",
    )
    limit: int = Field(default=120, ge=1, le=160)
    pattern: str = Field(default="", max_length=200)
    log_start_byte: int | None = Field(
        default=None,
        ge=0,
        description="Optional absolute byte offset; defaults to a bounded log tail.",
    )


def create_github_actions_tools(client):
    def read(**args):
        try:
            return json.dumps(client.read(**args))
        except Exception as error:
            logger.debug(
                "GitHub Actions reader failure: %s",
                repository_diagnostic(str(error), getattr(client, "_token", "")),
            )
            if isinstance(error, requests.exceptions.SSLError):
                return (
                    "Error: GitHub Actions/log download TLS verification failed. "
                    "Configure the trusted REQUESTS_CA_BUNDLE; do not disable verification."
                )
            # No exception text: signed log URLs or credentials may be embedded.
            if isinstance(error, ValueError):
                return "Error: " + str(error)
            return f"Error: GitHub Actions read failed ({type(error).__name__}); check service diagnostics/connectivity"

    return [
        ToolDef(
            name="github_actions_read",
            description=(
                "Read GitHub Actions via GET-only REST using GITHUB_PAT. Read a linked run/job and failed job logs, "
                "or list jobs/runs to compare failures. Use the run head_sha for workflow/source reads. "
                "Logs return bounded byte windows and selected lines; use pattern/offset/log_start_byte for other excerpts. "
                "No rerun, cancel, dispatch, workflow/status/webhook write is exposed; "
                "writes require explicit user confirmation."
            ),
            func=read,
            args_schema=GitHubActionsInput,
            agent_roles=list(get_args(AgentRole)),
        )
    ]
