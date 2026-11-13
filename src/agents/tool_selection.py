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
    """Query wording never controls access. Other schemas can be activated via discover_tools."""
    return {name for name in names if name.startswith("repository_") or name == "slack_read_link"}
