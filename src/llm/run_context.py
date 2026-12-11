import contextvars
from dataclasses import dataclass, field
from typing import Any

from src.llm.progress import ProgressCallback


@dataclass
class AgentRunContext:
    request_state: dict = field(default_factory=dict)
    tool_calls_log: list[dict] = field(default_factory=list)
    dedup_cache: dict[str, str] = field(default_factory=dict)
    audit_current_request: dict[str, Any] | None = None
    audit_prev_request: dict[str, Any] | None = None
    audit_tool_log_offset: int = 0
    audit_started: float | None = None
    audit_input_offset: int = 0
    progress_callback: ProgressCallback | None = None
    active_agents: tuple[str, ...] = ()
    collaboration_task: str = ""


current_request_context: contextvars.ContextVar[AgentRunContext] = (
    contextvars.ContextVar("current_request_context")
)
