"""Keep external documentation research tied to the original user request."""

import re


def wants_external_documentation(query: str) -> bool:
    if re.search(
        r"\b(don't|do not|no|without|avoid|skip)\b.{0,40}\b(confluence|jira|rovo|atlassian|documentation|runbook)\b",
        query,
        re.IGNORECASE,
    ):
        return False
    if re.search(r"\b[A-Z][A-Z0-9]+-\d+\b", query, re.IGNORECASE):
        return True
    return bool(
        re.search(
            r"\b(confluence|jira|rovo|atlassian|runbook|handbook|ticket|documentation|"
            r"design decision|incident history|ownership history)\b",
            query,
            re.IGNORECASE,
        )
    )


def documentation_enabled(state: dict) -> bool:
    # Never infer permission from agent-generated wording or verifier feedback.
    return bool(state.get("_external_documentation_requested", False))


def is_external_documentation_tool(name: str) -> bool:
    return name.startswith("rovo_") or name in {"search_atlassian", "search_jira", "search_confluence"}
