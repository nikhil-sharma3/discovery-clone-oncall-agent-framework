from src.agents.prompts import SHARED_VERIFICATION_RULES

VERIFICATION_INSTRUCTIONS = SHARED_VERIFICATION_RULES


def build_verification_message(
    *,
    query: str,
    agent_role: str,
    agents: tuple[str, ...],
    direct_tools: str,
    followups_remaining: int,
    maximum_followups: int,
    tool_context: str,
    draft: str,
) -> str:
    return (
        f"Original question:\n{query}\n\n"
        f"Service agent role: {agent_role}\n\n"
        "Agents available for collaboration:\n"
        f"{', '.join(agents) or 'None'}\n\n"
        "Shared tools available to verification (search discover_tools with focused "
        f"keywords when needed; results load automatically):\n{direct_tools}\n\n"
        f"Shared collaboration rounds remaining: {followups_remaining} of "
        f"{maximum_followups}\n\n"
        f"Tool results so far:\n{tool_context}\n\n"
        f"Draft answer:\n{draft}"
    )
