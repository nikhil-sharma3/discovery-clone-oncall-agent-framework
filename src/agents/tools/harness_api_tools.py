"""Expose read-only Harness REST execution history to every investigation agent."""

from __future__ import annotations

import json
import logging
from typing import Literal, get_args

from pydantic import BaseModel, Field, model_validator

from src.agents.agent_context import AgentRole
from src.agents.tools.tool_def import ToolDef
from src.integrations.harness_api_read_client import ReadOnlyHarnessApiClient

logger = logging.getLogger(__name__)


class HarnessScopeInput(BaseModel):
    org_id: str = Field(
        default="",
        max_length=128,
        description=(
            "Required exact case-sensitive Harness organization identifier "
            "(YAML `orgIdentifier`, not a Git directory name)."
        ),
    )
    project_id: str = Field(
        default="",
        max_length=128,
        description=(
            "Required exact case-sensitive Harness project identifier "
            "(YAML `projectIdentifier`, e.g. `bff`, not a Git folder name like `Projects/BFF`)."
        ),
    )
    account_id: str = Field(
        default="",
        max_length=128,
        description=(
            "Optional exact opaque Harness account ID override. Do not put the org name here. "
            "Leave blank to use HARNESS_ACCOUNT_ID or derive it from the PAT."
        ),
    )


class HarnessExecutionListInput(HarnessScopeInput):
    view: Literal["details", "rollouts"] = Field(
        default="details",
        description=(
            "Use rollouts for cross-execution timelines. Returns target stages grouped by exact service, "
            "environment and artifact, with timestamps. Use details for other metadata."
        ),
    )
    pipeline_identifier: str = Field(default="", max_length=128)
    pipeline_name: str = Field(
        default="", max_length=200, description="Optional partial pipeline-name filter."
    )
    search_term: str = Field(
        default="",
        max_length=200,
        description="Search pipeline name, identifier, or tags.",
    )
    start_time: int | None = Field(
        default=None,
        ge=0,
        description=(
            "Inclusive search start in epoch milliseconds. Provide together with end_time, "
            "or omit both for an unbounded time filter."
        ),
    )
    end_time: int | None = Field(
        default=None,
        ge=0,
        description="Search end in epoch milliseconds; must be later than start_time.",
    )
    statuses: list[str] = Field(
        default_factory=list,
        max_length=40,
        description="Optional Harness statuses. Leave empty to include every status.",
    )
    service_identifiers: list[str] = Field(
        default_factory=list,
        max_length=40,
        description="Optional CD service identifier filters.",
    )
    environment_identifiers: list[str] = Field(
        default_factory=list,
        max_length=40,
        description="Optional CD environment identifier filters.",
    )
    page: int = Field(
        default=0,
        ge=0,
        description="Zero-based starting page, used when a previous result reports nextPage.",
    )
    size: int = Field(
        default=5,
        ge=1,
        le=20,
        description="Page size; compact results are fetched in bounded pages, maximum 20.",
    )
    module: str = Field(
        default="",
        max_length=32,
        description="Optional Harness module filter, such as CD or CI.",
    )
    all_pages: bool = Field(
        default=True,
        description="Fetch consecutive pages automatically for a bounded query. Results report complete and nextPage.",
    )
    max_pages: int = Field(
        default=2,
        ge=1,
        le=5,
        description="Maximum pages to fetch in this call; continue from nextPage when needed.",
    )

    @model_validator(mode="after")
    def validate_time_range(self):
        if (self.start_time is None) != (self.end_time is None):
            raise ValueError(
                "Provide both start_time and end_time in epoch milliseconds, or omit both. "
                "If the request is bounded, derive the missing boundary from the requested time range before retrying."
            )
        if (
            self.start_time is not None
            and self.end_time is not None
            and self.end_time <= self.start_time
        ):
            raise ValueError("end_time must be after start_time.")
        return self


class HarnessExecutionDetailsInput(HarnessScopeInput):
    execution_id: str = Field(
        min_length=1, max_length=256, description="Harness planExecutionId."
    )


class HarnessExecutionDetailsBatchInput(HarnessScopeInput):
    execution_ids: list[str] = Field(
        min_length=1,
        max_length=10,
        description="1–10 exact Harness planExecutionIds. Returns compact stage outcomes for each.",
    )


def create_harness_api_tools(  # noqa: C901
    client: ReadOnlyHarnessApiClient | None,
) -> list[ToolDef]:  # noqa: C901
    if client is None:
        return []

    def read_executions(**arguments) -> str:
        try:
            return json.dumps(
                client.read(operation="executions", **arguments), ensure_ascii=False
            )
        except ValueError as error:
            return f"Error: {error}"
        except (KeyError, TypeError) as error:
            logger.warning("Harness API read failed (%s)", type(error).__name__)
            return (
                f"Error: Harness API read failed ({type(error).__name__}); "
                "check connectivity and scoped read permissions."
            )

    def read_execution_details(**arguments) -> str:
        try:
            return json.dumps(
                client.read(operation="execution_details", **arguments),
                ensure_ascii=False,
            )
        except ValueError as error:
            return f"Error: {error}"
        except (KeyError, TypeError) as error:
            logger.warning(
                "Harness API execution read failed (%s)", type(error).__name__
            )
            return (
                f"Error: Harness API execution read failed ({type(error).__name__}); "
                "check connectivity and scoped read permissions."
            )

    def read_execution_details_batch(**arguments) -> str:
        try:
            return json.dumps(
                client.read(operation="execution_details_batch", **arguments),
                ensure_ascii=False,
            )
        except ValueError as error:
            return f"Error: {error}"
        except (KeyError, TypeError) as error:
            logger.warning(
                "Harness API batch execution read failed (%s)", type(error).__name__
            )
            return (
                f"Error: Harness API batch execution read failed ({type(error).__name__}); "
                "check connectivity and scoped read permissions."
            )

    return [
        ToolDef(
            name="local_harness_list_executions",
            description=(
                "Read Harness pipeline execution history directly with HARNESS_API_KEY, independent of Harness MCP. "
                "Uses Harness's paginated execution-summary API with start_time/end_time epoch-ms filters, "
                "pipeline identifier/name, status, module, page, and size. Output is projected to compact "
                "execution fields and CD service/environment identifiers; sensitive inputs, YAML, and logs are omitted. "
                "Deployment summaries include the stages actually executed, with target environment, infrastructure, "
                "status, timestamps, service, and primary artifact; these are distinct from pipeline target options. "
                "For CD deployment history, leave module unset: module=CD returned zero despite matching runs. "
                "Exact service/environment filters can narrow results; if they return zero, retry without those "
                "filters while keeping the project and time window. Preserve an explicitly requested pipeline. "
                "After an inferred pipeline yields zero, discover candidates with a bounded project/time query. "
                "Verify service, environment and outcomes from deploymentStages, including failed runs. "
                "all_pages defaults to true and fetches consecutive bounded pages; "
                "pagination reports the fetched page range, returnedCount, and "
                "nextPage; check pagination.complete and "
                "continue with the returned nextPage and pageSize when false. Leave statuses empty for deployment history "
                "so failed, expired, "
                "and rolled-back executions remain included. Provide exact case-sensitive org_id and project_id "
                "from Harness YAML (`orgIdentifier`/`projectIdentifier`, e.g. `bff`, "
                "not Git folder names like `Projects/BFF`); "
                "account_id is normally derived from the PAT. "
                "This is a read-only query; it cannot execute, rerun, retry, approve, abort, or modify pipelines."
            ),
            func=read_executions,
            args_schema=HarnessExecutionListInput,
            agent_roles=list(get_args(AgentRole)),
        ),
        ToolDef(
            name="local_harness_get_execution_details",
            description=(
                "Read one Harness planExecutionId directly with HARNESS_API_KEY, independent of Harness MCP. "
                "Returns compact execution metadata and stage outcomes from the execution graph. Provide exact "
                "case-sensitive org_id, project_id (from YAML `orgIdentifier`/`projectIdentifier`), and execution_id; "
                "account_id is normally derived from the PAT. Sensitive fields, "
                "inputs, scripts, YAML, and logs are omitted. This is read-only and cannot mutate pipeline state."
            ),
            func=read_execution_details,
            args_schema=HarnessExecutionDetailsInput,
            agent_roles=list(get_args(AgentRole)),
        ),
        ToolDef(
            name="local_harness_get_execution_details_batch",
            description=(
                "Read compact stage outcomes for 1–10 exact Harness planExecutionIds in parallel. "
                "Use this after filtering compact execution summaries to the requested time, service, and environment; "
                "the summaries already contain run metadata, so this reads only stage graphs "
                "and avoids large input/log bodies. "
                "Each execution is reported separately, including per-execution read errors. If complete is false, "
                "resume with the original ID list starting at nextExecutionIndex. Use the single-execution tool "
                "when investigating one run. "
                "This is read-only and cannot mutate pipeline state."
            ),
            func=read_execution_details_batch,
            args_schema=HarnessExecutionDetailsBatchInput,
            agent_roles=list(get_args(AgentRole)),
        ),
    ]
