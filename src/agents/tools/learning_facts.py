"""Require source-backed atomic facts before proposing durable knowledge."""

import re
from datetime import datetime, timezone

from pydantic import BaseModel, Field

from src.agents.investigation import failed_call
from src.llm.run_context import current_request_context


class FactCitation(BaseModel):
    tool: str = Field(min_length=1, max_length=100)
    quote: str = Field(
        min_length=24, max_length=600, description="Short exact excerpt from this tool's successful result."
    )


class LearningFact(BaseModel):
    statement: str = Field(
        min_length=15,
        max_length=500,
        description="One factual statement directly supported by the citations, with its actual scope.",
    )
    evidence: list[FactCitation] = Field(min_length=1, max_length=2)


def grounded_facts(facts):
    if not 1 <= len(facts) <= 3:
        raise ValueError("Propose 1-3 concise source-backed facts, not an investigation transcript")
    context = current_request_context.get(None)
    if context is None:
        raise ValueError("No investigation evidence is available")
    calls = [*context.request_state.get("_learning_evidence", []), *context.tool_calls_log]
    accepted = []
    for value in facts:
        fact = LearningFact.model_validate(value).model_dump()
        citations = []
        for citation in fact["evidence"]:
            match = next(
                (
                    call
                    for call in calls
                    if call.get("tool") == citation["tool"]
                    and not call.get("internal")
                    and not failed_call(call)
                    and citation["quote"] in str(call.get("output", ""))
                ),
                None,
            )
            if match is None:
                raise ValueError(f"No successful investigation result supports the exact excerpt from {citation['tool']}")
            if (
                citation["tool"]
                in {
                    "search_knowledge",
                    "save_learning",
                    "update_investigation",
                    "read_investigation_evidence",
                }
                or citation["tool"].startswith("delegate_to_")
                or "ask_codebase" in citation["tool"]
                or (citation["tool"].startswith("read_") and citation["tool"].endswith("_context"))
            ):
                raise ValueError("Prior learning, agent conclusions and checklists are not independent source evidence")
            args = match.get("input") or {}
            source = {
                key: args[key]
                for key in (
                    "owner",
                    "repo",
                    "path",
                    "ref",
                    "sha",
                    "project",
                    "environment",
                    "cluster_name",
                    "namespace",
                    "start",
                    "end",
                    "start_time",
                    "end_time",
                    "time",
                    "run_id",
                    "job_id",
                    "workflow_id",
                    "head_sha",
                    "pageId",
                    "page_id",
                    "issueIdOrKey",
                    "issueKey",
                    "issue_id",
                    "id",
                    "url",
                    "key",
                    "service",
                    "datacenter",
                    "source_cluster",
                    "pod",
                    "name",
                    "kind",
                )
                if key in args
            }
            if isinstance(args.get("files"), list):
                source["files"] = [
                    {key: item[key] for key in ("repo", "path", "ref") if key in item}
                    for item in args["files"]
                    if isinstance(item, dict)
                ]
            commits = re.findall(r"(?:resolved commit:|Commit:)\s*([0-9a-f]{40})", str(match.get("output", "")), re.I)
            if commits:
                source["resolved_commits"] = sorted(set(commits))
            citations.append({"tool": citation["tool"], "quote": citation["quote"], "source": source})
        accepted.append({"statement": fact["statement"], "evidence": citations})
    if not accepted:
        raise ValueError("At least one evidence-backed fact is required")
    return accepted


def facts_content(facts, *, include_quotes=True):
    lines = []
    for fact in facts:
        lines.append("Fact: " + fact["statement"])
        for citation in fact["evidence"]:
            if include_quotes:
                lines.append(f"Evidence ({citation['tool']}): {citation['quote']}")
            else:
                lines.append("Evidence tool: " + citation["tool"])
            lines.append("Source: " + str(citation["source"]))
    return "\n".join(lines)


def fact_metadata(facts):
    if not facts or any(not fact.get("statement") or not fact.get("evidence") for fact in facts):
        raise ValueError("Free-form learnings are disabled; investigation-backed facts and provenance are required")
    return {"evidence_checked": True, "facts": facts, "observed_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
