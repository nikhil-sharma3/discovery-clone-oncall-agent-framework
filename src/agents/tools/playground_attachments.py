"""Expose files attached to one Playground query as model file inputs."""

from __future__ import annotations

from pydantic import BaseModel

from src.agents.tools.tool_def import ToolDef
from src.llm.run_context import current_request_context


class ReadPlaygroundAttachmentsInput(BaseModel):
    """No arguments are needed; attachments belong to the current request."""


def create_playground_attachment_tools() -> list[ToolDef]:
    def read_attachments() -> str:
        state = current_request_context.get().request_state
        attachments = state.get("_playground_attachments", [])
        if not attachments:
            return "No files were attached to this Playground request."
        lines = ["Files attached by the user to this request:"]
        lines.extend(
            f"{item['filename']} ({item['mime_type']})\n{item['reference']}"
            for item in attachments
        )
        return "\n\n".join(lines)

    return [
        ToolDef(
            name="read_playground_attachments",
            description=(
                "Read the files attached to the current Playground request. "
                "When files are attached, inspect them for evidence relevant to the investigation, "
                "even if the question does not explicitly mention a file. "
                "The files are passed whole as model attachments; inspect their content directly."
            ),
            func=read_attachments,
            args_schema=ReadPlaygroundAttachmentsInput,
            strict_json_schema=False,
            agent_roles=[
                "core",
                "pcomp",
                "gql_router",
                "layout_service",
                "auth_services",
                "deployment",
                "launchdarkly",
                "atlassian",
                "coralogix",
            ],
        )
    ]
