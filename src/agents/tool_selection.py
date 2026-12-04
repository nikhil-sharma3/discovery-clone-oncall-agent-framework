"""Small initial schema surface; other tools are explicitly discoverable on demand."""

_MCP_PREFIXES = (
    "query_coralogix_",
    "repository_",
    "github_",
    "sourcebot_",
    "local_harness_",
    "harness_",
    "eks_",
    "coralogix_",
    "rovo_",
    "slack_",
)


def is_discovered_mcp_tool(name: str) -> bool:
    return name.startswith(_MCP_PREFIXES)


def mcp_provider_for_tool(name: str) -> str:
    if name.startswith("query_coralogix_"):
        return "coralogix"
    if name.startswith("local_harness_"):
        return "harness"
    if name.startswith(("ld_", "launchdarkly_", "harness_launchdarkly_")):
        # The MCP gateway can expose LaunchDarkly tools under its Harness
        # namespace. They are not Harness pipeline/history readers and must
        # not consume the small Harness schema preload budget.
        return "launchdarkly"
    return next(
        (prefix.rstrip("_") for prefix in _MCP_PREFIXES if name.startswith(prefix)), ""
    )


def select_mcp_tool_names(query: str, names: list[str]) -> set[str]:
    """Keep navigation ready; preselect relevant local providers and linked Slack evidence."""
    selected = {
        name
        for name in names
        if name.startswith("repository_") or name == "slack_read_link"
    }
    normalized_query = query.casefold()
    harness_query = any(
        term in normalized_query
        for term in ("harness", "pipeline", "execution", "deploy", "deployment")
    )
    if harness_query:
        selected.update(name for name in names if name.startswith("local_harness_"))
    has_slack_permalink = "slack.com/archives/" in normalized_query
    asks_for_attachment = any(
        term in normalized_query
        for term in (
            "image",
            "screenshot",
            "attachment",
            "attached file",
            "photo",
            "picture",
        )
    )
    if has_slack_permalink or asks_for_attachment:
        selected.update(name for name in names if name == "slack_read_file")
    return selected
