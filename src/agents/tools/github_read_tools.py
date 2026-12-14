"""PAT-first read resources, with explicit MCP fallback and cached full evidence."""

import hashlib
import json
from dataclasses import replace
from typing import Literal, get_args

from pydantic import BaseModel, Field

from src.agents.agent_context import AgentRole
from src.agents.tools.tool_def import ToolDef
from src.agents.tools.repository_tools import cached_github_file, remember_github_file
from src.integrations.repository_diagnostics import repository_diagnostic
from src.integrations.github_read_client import pat_repo_denied
from src.llm.evidence_compaction import store_evidence
from src.llm.run_context import current_request_context


class GitHubResourceInput(BaseModel):
    repo: str
    resource: Literal[
        "repository",
        "commit",
        "commit_status",
        "hooks",
        "workflows",
        "branches",
        "releases",
        "tags",
        "pull_requests",
        "pull_request",
        "pr_files",
        "pr_comments",
        "pr_review_comments",
        "pr_reviews",
        "pr_diff",
    ]
    number: int | None = Field(default=None, ge=1)
    ref: str = Field(default="HEAD", max_length=200)
    page: int = Field(default=1, ge=1)
    per_page: int = Field(default=20, ge=1, le=50)


def _fallback_response(reason, result):
    failed = (
        result.lstrip()
        .lower()
        .startswith(
            (
                "error",
                "tool error",
                "mcp tool reported an error",
                "authentication required",
            )
        )
    )
    prefix = "Error: " if failed else ""
    return prefix + f"PAT read failed: {reason}\nGitHub MCP fallback:\n" + result


def create_github_read_tools(client, mcp_tools):
    remote = {tool.name: tool for tool in mcp_tools}

    def read(**args):
        try:
            raw, more = client.read_resource(**args)
            # Hook config can contain sensitive settings; never expose it to agents.
            if args["resource"] == "hooks":
                raw = json.dumps(
                    {
                        "config_redacted": True,
                        "hooks": [
                            {
                                key: item[key]
                                for key in (
                                    "id",
                                    "name",
                                    "active",
                                    "events",
                                    "created_at",
                                    "updated_at",
                                )
                                if key in item
                            }
                            for item in json.loads(raw)
                        ],
                    }
                )
            context = current_request_context.get(None)
            key = "github-rest-" + hashlib.sha256(raw.encode()).hexdigest()[:24]
            if context is not None:
                store_evidence(
                    context.request_state,
                    key,
                    raw,
                    source_tool="github_read",
                    summary=f"{args.get('repo', '')} {args.get('resource', '')} ref={args.get('ref', 'HEAD')}",
                    content_type="json"
                    if raw.lstrip().startswith(("{", "["))
                    else "text",
                )
            return json.dumps(
                {
                    "provider": "github_pat",
                    "page": args["page"],
                    "has_next_page": more,
                    "characters": len(raw),
                    "evidence_id": key if context else None,
                    "excerpt": raw[:12000],
                    "excerpt_shortened": len(raw) > 12000,
                    "read_more": (
                        "Use read_investigation_evidence with evidence_id and offset/pattern; "
                        "full response retained for this investigation."
                    ),
                }
            )
        except Exception as error:
            resource = args["resource"]
            fallback = (
                remote.get("github_get_commit")
                if resource == "commit"
                else remote.get("github_pull_request_read")
                if resource
                in {
                    "pull_request",
                    "pr_files",
                    "pr_comments",
                    "pr_review_comments",
                    "pr_reviews",
                    "pr_diff",
                }
                else None
            )
            reason = repository_diagnostic(str(error), client._token)
            if fallback is None:
                return (
                    f"Error: GitHub PAT read failed ({type(error).__name__}): {reason}. "
                    "No equivalent MCP fallback is configured."
                )
            fallback_args = {"owner": "hotstar", "repo": args["repo"]}
            if resource == "commit":
                fallback_args["sha"] = args["ref"]
            else:
                fallback_args.update(
                    {
                        "pullNumber": args["number"],
                        "method": {
                            "pull_request": "get",
                            "pr_files": "get_files",
                            "pr_comments": "get_comments",
                            "pr_review_comments": "get_review_comments",
                            "pr_reviews": "get_reviews",
                            "pr_diff": "get_diff",
                        }[resource],
                    }
                )
            return _fallback_response(reason, fallback.invoke(fallback_args))

    return [
        ToolDef(
            name="github_read",
            description=(
                "PAT-first GET-only GitHub reads: repository/commit metadata, commit statuses, hooks metadata, workflows, "
                "branches/releases/tags and PR details/files/review comments/diffs. Complete responses are kept as "
                "request-local evidence; read further excerpts using read_investigation_evidence. Follow has_next_page. "
                "GitHub MCP is only a fallback after a failed PAT read; missing PAT uses the available MCP equivalent. "
                "No write operation is exposed."
            ),
            func=read,
            args_schema=GitHubResourceInput,
            agent_roles=list(get_args(AgentRole)),
        )
    ]


_PAT_NAMES = {
    "github_get_file_contents",
    "github_search_code",
    "github_get_commit",
    "github_pull_request_read",
    "github_list_branches",
    "github_list_commits",
    "github_list_tags",
    "github_list_releases",
    "github_list_pull_requests",
}


def _file_or_metadata_evidence(raw, provider):
    run = current_request_context.get(None)
    evidence_id = "github-rest-" + hashlib.sha256(raw.encode()).hexdigest()[:24]
    if run is not None:
        store_evidence(
            run.request_state,
            evidence_id,
            raw,
            source_tool="github_pat",
            summary=f"GitHub {provider} response",
            content_type="json" if raw.lstrip().startswith(("{", "[")) else "text",
        )
    if len(raw) <= 12000:
        return raw
    return json.dumps(
        {
            "provider": provider,
            "excerpt": raw[:12000],
            "characters": len(raw),
            "excerpt_shortened": True,
            "evidence_id": evidence_id if run else None,
            "read_more": "Use read_investigation_evidence; complete response is retained for this investigation.",
        }
    )


def pat_first_github_tools(tools, client):
    result = []
    for tool in tools:
        if tool.name not in _PAT_NAMES:
            result.append(tool)
            continue

        def invoke(_tool=tool, **args):
            try:
                raw = (
                    cached_github_file(args)
                    if _tool.name == "github_get_file_contents"
                    else None
                )
                if raw is not None:
                    return _file_or_metadata_evidence(raw, "investigation_cache")
                if pat_repo_denied(args.get("owner", "hotstar"), args.get("repo", "")):
                    return _tool.invoke(args)
                raw = client.named(_tool.name, args)
                if _tool.name == "github_get_file_contents":
                    remember_github_file(args, raw)
                return _file_or_metadata_evidence(raw, "github_pat")
            except Exception as error:
                reason = repository_diagnostic(str(error), client._token)
                return _fallback_response(reason, _tool.invoke(args))

        result.append(
            replace(
                tool,
                func=invoke,
                description="PAT-first GET reader; GitHub MCP only on PAT failure. "
                + tool.description,
            )
        )
    return result
