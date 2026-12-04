"""Selected Auth references from the active team's context profile."""

from typing import get_args

from src.agents.agent_context import AgentRole
from src.agents.tools.profile_context_tool import create_profile_context_tool


def create_auth_context_tools():
    return create_profile_context_tool(
        area="auth",
        tool_name="read_auth_context",
        agent_roles=list(get_args(AgentRole)),
    )
