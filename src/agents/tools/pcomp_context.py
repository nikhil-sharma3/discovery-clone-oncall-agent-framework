"""Selected, bundled PComp references; no source checkout or MCP call required."""

from pathlib import Path
from typing import Literal, get_args

from pydantic import BaseModel, Field

from src.agents.agent_context import AgentRole
from src.agents.tools.tool_def import ToolDef

PcompTopic = Literal[
    "request_context",
    "page_flow",
    "space_flow",
    "widget_flow",
    "lazy_spaces",
    "dynamic_layout",
    "start_and_actions",
    "binders_queries",
    "caching",
    "resilience",
    "fleets_deployment",
]
_ROOT = Path(__file__).resolve().parent.parent / "context" / "pcomp"


class PcompContextArgs(BaseModel):
    topics: list[PcompTopic] = Field(
        min_length=1,
        max_length=3,
        description="Select only relevant flow/debugging references, not the entire index.",
    )


def create_pcomp_context_tools() -> list[ToolDef]:
    def read_pcomp_context(topics: list[PcompTopic]) -> str:
        sections = [
            "Bundled PComp reference, reviewed 2026-11-10 against PComp, binders and "
            "commons source. This is not current runtime evidence. Verify revision-sensitive "
            "facts with the consumer's deployed source/dependency version and operational tools."
        ]
        for topic in dict.fromkeys(topics):
            sections.append(f"Topic: {topic}\n" + (_ROOT / f"{topic}.md").read_text(encoding="utf-8"))
        return "\n\n---\n\n".join(sections)

    return [
        ToolDef(
            name="read_pcomp_context",
            description=(
                "Read selected bundled PComp flow references without network calls: request_context, "
                "page_flow, space_flow, widget_flow, lazy_spaces, dynamic_layout (commons placeholder "
                "providers), start_and_actions (state machines/sub-controllers), binders_queries "
                "(plugins/mappers/UDFs), caching, resilience, fleets_deployment. Useful to CORE and "
                "other agents at PComp boundaries. Use for orientation; read exact known source directly."
            ),
            func=read_pcomp_context,
            args_schema=PcompContextArgs,
            agent_roles=list(get_args(AgentRole)),
        )
    ]
