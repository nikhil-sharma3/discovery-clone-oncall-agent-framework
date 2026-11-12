"""Read selected, bundled Auth Services debugging references without MCP calls."""

from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

from src.agents.tools.tool_def import ToolDef

AuthTopic = Literal[
    "token_validation",
    "request_decisions",
    "token_refresh",
    "enrichment",
    "selective_enrichment",
    "tenants",
    "deployment",
    "enforcement",
]
_ROOT = Path(__file__).resolve().parent.parent / "context" / "auth"


class AuthContextArgs(BaseModel):
    topics: list[AuthTopic] = Field(
        min_length=1, max_length=3, description="Read only the debugging topics relevant to the unresolved question."
    )


def create_auth_context_tools() -> list[ToolDef]:
    def read_auth_context(topics: list[AuthTopic]) -> str:
        sections = [
            "Bundled debugging reference, reviewed 2026-11-09. Use source locators "
            "to verify revision-sensitive details; this is not current runtime evidence."
        ]
        for topic in dict.fromkeys(topics):
            sections.append(f"Topic: {topic}\n" + (_ROOT / f"{topic}.md").read_text(encoding="utf-8"))
        return "\n\n---\n\n".join(sections)

    return [
        ToolDef(
            name="read_auth_context",
            description=(
                "Read local Auth Services debugging references, without MCP/network calls: "
                "token_validation, request_decisions (block/allow/Passport), token_refresh, "
                "enrichment (cohort/segment/AB/location), selective_enrichment, tenants "
                "(Cricinfo/platform differences), deployment (inventory/cluster/service aliases), "
                "enforcement (Kafka/Redis/Cuckoo/S3). Load relevant topics before broad searches; "
                "verify live facts using code and operational tools."
            ),
            func=read_auth_context,
            args_schema=AuthContextArgs,
            agent_roles=[
                "pcomp",
                "gql_router",
                "layout_service",
                "auth_services",
                "deployment",
                "launchdarkly",
                "atlassian",
                "coralogix",
                "core",
            ],
        )
    ]
