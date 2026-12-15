"""Small, line-numbered views of Hive SDL instead of entire schemas in prompts."""

from __future__ import annotations

from typing import Literal, get_args

from pydantic import BaseModel, Field

from src.agents.agent_context import AgentRole
from src.agents.tools.tool_def import ToolDef
from src.integrations.hive_schema_client import HiveSchemaClient


class HiveSchemaArgs(BaseModel):
    environment: Literal["prod-sgp", "prod-mena", "dev", "qa", "pp", "load"]
    query: str = Field(
        default="",
        max_length=200,
        description="Literal type/field/subgraph text to find. Empty returns a subgraph overview.",
    )
    start_line: int = Field(
        default=0,
        ge=0,
        description="Read an exact line range instead of searching; 0 selects overview/search.",
    )
    max_lines: int = Field(default=120, ge=1, le=500)


def create_hive_schema_tools(client: HiveSchemaClient) -> list[ToolDef]:
    def read_hive_schema(
        environment: str, query: str = "", start_line: int = 0, max_lines: int = 120
    ) -> str:
        try:
            schema = client.get(environment)
        except ValueError as error:
            return f"Error: {error}"
        lines = schema.text.splitlines()
        header = (
            f"Hive CDN supergraph: {environment}\nURL: {schema.url}\n"
            f"Fetched at: {schema.fetched_at}; SHA256: {schema.sha256}; lines: {len(lines)}\n"
            "CDN artifact only; this does not prove a running router loaded this version. "
            "Process cache TTL: 300 seconds. No GraphQL operation was executed.\n"
        )
        if start_line:
            selected = list(
                range(start_line - 1, min(len(lines), start_line - 1 + max_lines))
            )
        elif query:
            matches = [
                i for i, line in enumerate(lines) if query.casefold() in line.casefold()
            ]
            selected = sorted(
                {
                    j
                    for i in matches[:20]
                    for j in range(max(0, i - 2), min(len(lines), i + 5))
                }
            )[:max_lines]
            header += f"Literal matches: {len(matches)}; showing bounded excerpts around up to 20 matches.\n"
        else:
            matches = [i for i, line in enumerate(lines) if "@join__graph(" in line]
            # Include multiline join__graph arguments as well as single-line enums.
            selected = sorted(
                {j for i in matches for j in range(i, min(len(lines), i + 4))}
            )[:max_lines]
            header += "Subgraph definitions (join__Graph); use a literal query or start_line for targeted reads.\n"
        if not selected:
            return header + (
                "No matching lines in this artifact/range; "
                "this does not establish absence in other "
                "environments or repositories."
            )
        excerpts = []
        previous = -2
        for i in selected:
            if i != previous + 1:
                excerpts.append("…")
            excerpts.append(f"{i + 1}: {lines[i]}")
            previous = i
        result = header + "\n".join(excerpts)
        return (
            result
            if len(result) <= 24_000
            else result[:23_800]
            + "\n[Excerpt truncated; narrow the search or request a smaller line range.]"
        )

    return [
        ToolDef(
            name="read_hive_schema",
            description=(
                "Read current Hive CDN supergraph metadata "
                "and bounded SDL excerpts for an environment. "
                "Find DDS subgraph names/URLs or type/field "
                "mappings; does not execute queries or "
                "inspect the schema actually loaded in a pod. "
                "Tokens stay server-side."
            ),
            args_schema=HiveSchemaArgs,
            func=read_hive_schema,
            agent_roles=list(get_args(AgentRole)),
        )
    ]
