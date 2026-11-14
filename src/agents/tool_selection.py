"""Small initial schema surface; other tools are explicitly discoverable on demand."""

_MCP_PREFIXES = (
    "query_coralogix_", "repository_", "github_", "sourcebot_",
    "harness_", "eks_", "coralogix_", "rovo_", "slack_",
)


def is_discovered_mcp_tool(name: str) -> bool:
    return name.startswith(_MCP_PREFIXES)


def mcp_provider_for_tool(name: str) -> str:
    if name.startswith("query_coralogix_"):
        return "coralogix"
    return next((prefix.rstrip("_") for prefix in _MCP_PREFIXES if name.startswith(prefix)), "")


def select_mcp_tool_names(query: str, names: list[str]) -> set[str]:
    """Keep navigation tools ready and preselect Slack file reads for linked evidence."""
    selected = {name for name in names if name.startswith("repository_") or name == "slack_read_link"}
    normalized_query = query.casefold()
    has_slack_permalink = "slack.com/archives/" in normalized_query
    asks_for_attachment = any(
        term in normalized_query
        for term in ("image", "screenshot", "attachment", "attached file", "photo", "picture")
    )
    if has_slack_permalink or asks_for_attachment:
        selected.update(name for name in names if name == "slack_read_file")
    return selected
