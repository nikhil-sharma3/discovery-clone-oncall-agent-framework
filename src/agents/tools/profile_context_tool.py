"""Build a selected-reference tool from the active team's context profile."""

import re
from pathlib import Path
from typing import Literal

from pydantic import Field, create_model

from src.agents.team_context import (
    optional_profile_json,
    validate_context_reference,
)
from src.agents.tools.tool_def import ToolDef


def create_profile_context_tool(
    *, area: str, tool_name: str, agent_roles: list[str]
) -> list[ToolDef]:
    reference = optional_profile_json(f"{area}/reference.json")
    if reference is None:
        return []

    topic_files = validate_context_reference(area, reference)
    topics = tuple(topic_files)
    topic_type = Literal.__getitem__(topics)
    args_schema = create_model(
        f"{re.sub(r'[^A-Za-z0-9_]', '_', tool_name)}Args",
        topics=(
            list[topic_type],
            Field(
                min_length=1,
                max_length=reference.get("max_topics", min(3, len(topics))),
                description=(
                    "Select only relevant topics from this team's context profile: "
                    + ", ".join(topics)
                    + "."
                ),
            ),
        ),
    )

    def read_context(topics):
        sections = [reference["intro"]]
        for topic in dict.fromkeys(getattr(item, "value", item) for item in topics):
            content = Path(topic_files[topic]).read_text(encoding="utf-8")
            sections.append(f"Topic: {topic}\n{content}")
        return "\n\n---\n\n".join(sections)

    return [
        ToolDef(
            name=tool_name,
            description=reference["description"],
            func=read_context,
            args_schema=args_schema,
            agent_roles=agent_roles,
        )
    ]
