"""Selected source-backed telemetry references, shared across the team."""

from pathlib import Path
from typing import Literal, get_args

from pydantic import BaseModel, Field

from src.agents.agent_context import AgentRole
from src.agents.tools.tool_def import ToolDef

_ROOT = Path(__file__).resolve().parent.parent / "context"
CoralogixTopic = Literal["dashboards", "labels", "queries", "topology"]


class CoralogixContextInput(BaseModel):
    topics: list[CoralogixTopic] = Field(min_length=1, max_length=2, description="Read only the references needed next.")


def create_coralogix_context_tools() -> list[ToolDef]:
    def read(topics):
        sections = ["Bundled telemetry reference, not live evidence. Verify changing labels and queries with current sources."]
        for topic in dict.fromkeys(topics):
            if topic == "topology":
                content = (_ROOT / "deployment.md").read_text(encoding="utf-8")
                content = content[content.index("Cluster routing map") :]
            else:
                content = (_ROOT / "coralogix" / f"{topic}.md").read_text(encoding="utf-8")
            sections.append(f"Topic: {topic}\n{content}")
        return "\n\n---\n\n".join(sections)

    return [
        ToolDef(
            name="read_coralogix_context",
            description=(
                "Read selected telemetry references: dashboards (PComp/overflow, GQL sidecar/standalone, config store, auth), "
                "labels (datacenter/cluster, service/fleet/pod/container, logs), queries (PromQL examples), "
                "topology (shared deployment cluster and fleet map). No network calls; not live evidence."
            ),
            func=read,
            args_schema=CoralogixContextInput,
            agent_roles=list(get_args(AgentRole)),
        )
    ]
