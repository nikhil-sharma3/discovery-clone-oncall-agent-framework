"""Selected Layout/portal/cache references without a Retool session or network call."""

from pathlib import Path
from typing import Literal, get_args

from pydantic import BaseModel, Field

from src.agents.agent_context import AgentRole
from src.agents.tools.tool_def import ToolDef

LayoutTopic = Literal[
    "serving_resolution",
    "entities_ingestion",
    "portals",
    "nginx_cache",
    "client_cache",
    "datastores_revamp",
    "lifecycle_revamp",
    "targeting_revamp",
    "permissions_audit",
    "troubleshooting_deployment",
]
_ROOT = Path(__file__).resolve().parent.parent / "context" / "layout"


class LayoutContextArgs(BaseModel):
    topics: list[LayoutTopic] = Field(
        min_length=1,
        max_length=3,
        description="Select only relevant Layout/portal/cache references, not all topics.",
    )


def create_layout_context_tools() -> list[ToolDef]:
    def read_layout_context(topics: list[LayoutTopic]) -> str:
        sections = [
            "Bundled Layout reference, reviewed 2026-11-10. This is not current runtime "
            "evidence or a live Retool/DB session. Recheck deployed code/configuration and "
            "API/datastore generation during LS revamp; source exports can drift from live apps."
        ]
        for topic in dict.fromkeys(topics):
            sections.append(f"Topic: {topic}\n" + (_ROOT / f"{topic}.md").read_text(encoding="utf-8"))
        return "\n\n---\n\n".join(sections)

    return [
        ToolDef(
            name="read_layout_context",
            description=(
                "Read selected local Layout Service references without network calls: "
                "serving_resolution, entities_ingestion, portals (active HoPP/older portal versus "
                "HoPP 2.0 export), nginx_cache, client_cache (PComp/commons), datastores_revamp "
                "(MySQL/Postgres coexistence), lifecycle_revamp, targeting_revamp, permissions_audit, "
                "troubleshooting_deployment. Use for orientation; known exact source can be read directly."
            ),
            func=read_layout_context,
            args_schema=LayoutContextArgs,
            agent_roles=list(get_args(AgentRole)),
        )
    ]
