"""Shared request state for the service role and supporting agents."""

from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass, field
from threading import Lock
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from agents import FunctionTool

from src.llm.progress import ProgressCallback

AgentRole = Literal[
    "pcomp",
    "gql_router",
    "layout_service",
    "auth_services",
    "deployment",
    "launchdarkly",
    "atlassian",
    "coralogix",
    "core",
    "discovery_binders",
    "binder_runtime",
]


planned_task_id: ContextVar[str | None] = ContextVar("planned_task_id", default=None)


delegate_role: ContextVar[str | None] = ContextVar("delegate_role", default=None)


class InvestigationCallLog(list):
    """Preserve shared evidence while attributing concurrent writes to their task."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._append_lock = Lock()

    def append(self, entry):
        if task_id := planned_task_id.get():
            entry = {**entry, "task_id": task_id}
        if role := delegate_role.get():
            entry = {**entry, "delegate_role": role}
        with self._append_lock:
            super().append(entry)
            return len(self)


@dataclass
class AgentContext:
    """Shared mutable state for one ``process_query`` run."""

    query: str
    agent_role: AgentRole
    request_state: dict = field(default_factory=dict)
    tool_calls_log: list[dict] = field(default_factory=InvestigationCallLog)
    draft: str | None = None
    verifications: list[dict] = field(default_factory=list)
    progress_callback: ProgressCallback | None = None
    progress_review_tool: FunctionTool | None = None
    focused_task: str | None = None
    assignment: str | None = None
