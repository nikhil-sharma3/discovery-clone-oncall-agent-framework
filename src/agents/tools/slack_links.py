"""Read Slack message permalinks through MCP without search or HTTP scraping."""

import re
from urllib.parse import parse_qs, urlsplit

from pydantic import BaseModel, Field

from src.agents.tools.tool_def import ToolDef


class SlackLinkInput(BaseModel):
    url: str = Field(
        max_length=4000,
        description="Slack message permalink: https://workspace.slack.com/archives/C.../p...",
    )
    cursor: str | None = Field(
        default=None,
        description="Returned pagination cursor, when more of the thread is needed.",
    )
    limit: int = Field(default=100, ge=1, le=1000)


def parse_slack_permalink(url: str) -> dict[str, str]:
    parts = urlsplit(url.strip())
    if (
        parts.scheme != "https"
        or not (parts.hostname or "").endswith(".slack.com")
        or parts.username is not None
        or parts.password is not None
    ):
        raise ValueError("Expected an HTTPS Slack workspace message permalink")
    match = re.fullmatch(r"/archives/([CGD][A-Z0-9]+)/p(\d{16})/?", parts.path)
    if not match:
        raise ValueError(
            "Expected /archives/<channel>/p<message timestamp>; use the channel/file reader for other Slack links"
        )
    channel, digits = match.groups()
    message_ts = digits[:-6] + "." + digits[-6:]
    thread_values = parse_qs(parts.query, keep_blank_values=True).get(
        "thread_ts", [message_ts]
    )
    if len(thread_values) != 1 or not re.fullmatch(
        r"\d{10}\.\d{1,6}", thread_values[0]
    ):
        raise ValueError("Invalid or ambiguous thread_ts in Slack permalink")
    return {
        "channel_id": channel,
        "thread_ts": thread_values[0],
        "linked_message_ts": message_ts,
    }


def create_slack_link_tools(readers: list[ToolDef]) -> list[ToolDef]:
    reader = next((tool for tool in readers if tool.name == "slack_read_thread"), None)
    if reader is None:
        return []
    fields = reader.args_schema.model_fields
    if not {"channel_id", "message_ts"} <= set(fields):
        return []

    def read_link(url: str, cursor: str | None = None, limit: int = 100) -> str:
        try:
            target = parse_slack_permalink(url)
        except ValueError as error:
            return f"Error: {error}"
        args = {"channel_id": target["channel_id"], "message_ts": target["thread_ts"]}
        if "limit" in fields:
            args["limit"] = limit
        if cursor is not None:
            if "cursor" not in fields:
                return "Error: This Slack thread reader does not support pagination cursors"
            args["cursor"] = cursor
        result = reader.invoke(args)
        if (
            result.lstrip()
            .lower()
            .startswith(("error:", "mcp tool reported an error", "tool error"))
        ):
            return result
        return (
            f"Slack link: {url}\nLinked message: {target['linked_message_ts']}\n"
            f"Thread: {target['thread_ts']}\n{result}"
        )

    return [
        ToolDef(
            name="slack_read_link",
            args_schema=SlackLinkInput,
            func=read_link,
            agent_roles=list(reader.agent_roles),
            description=(
                "Read a supplied Slack message/thread permalink directly. Prefer this over workspace search or URL fetching. "
                "Extracts channel/timestamp and uses thread_ts for reply links; makes one read-only Slack MCP thread call. "
                "Uses full formatting and surrounding context to retain attachment metadata (file ID, MIME type, and size). "
                "When a file attached to the linked message/thread is relevant, discover and activate slack_read_file, "
                "then read it by file ID even if the user did not explicitly mention the attachment. "
                "Preserves the linked-message timestamp. A reply may require pagination: follow returned cursors until "
                "the relevant reply is read; do not treat the first page as the full discussion. "
                "Use focused Slack search separately for knowledge gaps or a precise link-resolution gap."
            ),
        )
    ]
