"""Selected Discovery Binder references from the active team profile."""

from typing import get_args

from src.agents.agent_context import AgentRole
from src.agents.tools.profile_context_tool import create_profile_context_tool


def create_discovery_binder_context_tools():
    return create_profile_context_tool(
        area="discovery_binders",
        tool_name="read_discovery_binder_context",
        agent_roles=list(get_args(AgentRole)),
    )
