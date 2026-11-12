"""Selected GQL Router references, without a source checkout or network call."""

from pathlib import Path
from typing import Literal, get_args

from pydantic import BaseModel, Field

from src.agents.agent_context import AgentRole
from src.agents.tools.tool_def import ToolDef

GqlTopic = Literal[
    "query_flow",
    "hive_schema",
    "configuration",
    "custom_plugins",
    "resilience_metrics",
    "deployment",
    "debugging",
]
_ROOT = Path(__file__).resolve().parent.parent / "context" / "gql"


class GqlContextArgs(BaseModel):
    topics: list[GqlTopic] = Field(min_length=1, max_length=3)


def create_gql_context_tools() -> list[ToolDef]:
    def read_gql_context(topics: list[GqlTopic]) -> str:
        sections = [
            "Bundled GQL reference reviewed 2026-11-10. Source/customizations and EKS "
            "snapshots are version-sensitive; this is not current loaded-schema or runtime proof."
        ]
        for topic in dict.fromkeys(topics):
            sections.append(f"Topic: {topic}\n" + (_ROOT / f"{topic}.md").read_text(encoding="utf-8"))
        return "\n\n---\n\n".join(sections)

    return [
        ToolDef(
            name="read_gql_context",
            description=(
                "Read selected GQL architecture references: "
                "query_flow, hive_schema, configuration, "
                "custom_plugins, resilience_metrics, "
                "deployment, debugging. Covers PComp/binder "
                "boundaries, Hive, file config, custom "
                "CB/cache and sidecar/standalone modes "
                "without an upstream Rust code tour."
            ),
            args_schema=GqlContextArgs,
            func=read_gql_context,
            agent_roles=list(get_args(AgentRole)),
        )
    ]
