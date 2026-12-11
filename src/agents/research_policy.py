"""Allow focused documentation research unless the user explicitly excludes it."""

import re


def allows_external_documentation(query: str) -> bool:
    # Keep explicit source restrictions from the supplied thread as well as the
    # current question; agent-generated task wording cannot override this flag.
    return not bool(
        re.search(
            r"\b(don't|do not|without|avoid|skip)\b.{0,40}\b(confluence|jira|rovo|atlassian|documentation|runbook)\b",
            query,
            re.IGNORECASE,
        )
    )


def documentation_enabled(state: dict) -> bool:
    return bool(state.get("_external_documentation_allowed", True))


def is_external_documentation_tool(name: str) -> bool:
    return name.startswith("rovo_") or name in {
        "search_atlassian",
        "search_jira",
        "search_confluence",
    }


def knowledge_source_enabled(name: str, state: dict) -> bool:
    if name.startswith("slack_"):
        return not bool(
            re.search(
                r"\b(don't|do not|without|avoid|skip)\b.{0,40}\bslack\b",
                state.get("query", ""),
                re.IGNORECASE,
            )
        )
    return not is_external_documentation_tool(name) or documentation_enabled(state)


def is_planning_knowledge_tool(name: str) -> bool:
    return name in {
        "search_atlassian",
        "search_confluence",
        "search_jira",
        "slack_read_link",
        "slack_search_public",
        "slack_read_thread",
    } or (
        is_external_documentation_tool(name)
        and ("get_confluence_page" in name or "get_jira_issue" in name)
    )
