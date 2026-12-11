"""Optional, visible per-investigation call limits shared across agents."""

from src.config import Config
from src.llm.tool_call_runtime import QuotaMap


def configured_quotas(config: Config, tool_names: list[str] | None = None) -> QuotaMap:
    quotas = {
        name: (maximum, key, label)
        for name, maximum, key, label in (
            ("run_native_sql", config.sql_max_calls, "db_calls", "DB"),
            ("fetch_urls", config.url_fetch_max_calls, "url_fetches", "URL fetches"),
        )
        if maximum > 0
    }
    if config.rovo_max_calls:
        quotas.update(
            {
                name: (config.rovo_max_calls, "rovo_mcp_calls", "Rovo MCP")
                for name in (tool_names or [])
                if name.startswith("rovo_")
                or name in {"search_atlassian", "search_jira", "search_confluence"}
            }
        )
    return quotas
