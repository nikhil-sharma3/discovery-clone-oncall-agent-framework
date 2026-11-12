"""Shared request state for the service role and supporting agents."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

from src.llm.progress import ProgressCallback

AgentRole = Literal[
    "pcomp", "gql_router", "layout_service", "auth_services", "deployment", "launchdarkly", "atlassian", "coralogix", "core"
]


@dataclass
class AgentContext:
    """Shared mutable state for one ``process_query`` run."""

    query: str
    agent_role: AgentRole
    request_state: dict = field(default_factory=dict)
    tool_calls_log: list[dict] = field(default_factory=list)
    draft: str | None = None
    verifications: list[dict] = field(default_factory=list)
    progress_callback: ProgressCallback | None = None
