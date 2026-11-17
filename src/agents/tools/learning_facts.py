"""Require cited observations or explicitly labeled inferences for learning proposals."""

import re
from datetime import datetime, timezone
from typing import Literal

from pydantic import BaseModel, Field

from src.agents.investigation import failed_call
from src.llm.run_context import current_request_context


class FactCitation(BaseModel):
    tool: str = Field(min_length=1, max_length=100)
    quote: str = Field(
        min_length=24,
        max_length=600,
        description="Short exact excerpt from the successful tool input or output.",
    )
    location: Literal["input", "output", "user_query"] = Field(
        default="output",
        description=(
            "Cite input for a successful query/selector, output for returned evidence, or user_query for an "
            "exact user-provided correction that must remain explicitly unverified pending human review."
        ),
    )


class LearningFact(BaseModel):
    kind: Literal["observation", "inference"] = Field(
        default="observation",
        description=(
            "Use observation for directly established evidence. Use inference for a plausible, "
            "evidence-backed lead that needs human review/verification."
        ),
    )
    statement: str = Field(
        min_length=15,
        max_length=500,
        description=(
            "One concise observation or explicitly framed inference supported by the citations. Include the "
            "relevant service, environment/cluster, revision or time scope and evidence limits "
            "when they affect interpretation."
        ),
    )
    evidence: list[FactCitation] = Field(min_length=1, max_length=2)


def grounded_facts(facts):  # noqa: C901
    if not 1 <= len(facts) <= 3:
        raise ValueError("Propose 1-3 concise source-backed facts, not an investigation transcript")
    context = current_request_context.get(None)
    if context is None:
        raise ValueError("No investigation evidence is available")
    calls = [*context.request_state.get("_learning_evidence", []), *context.tool_calls_log]

    def contains_input_quote(value, quote: str) -> bool:
        if isinstance(value, str):
            return quote in value
        if isinstance(value, dict):
            return any(contains_input_quote(item, quote) for item in value.values())
        if isinstance(value, (list, tuple)):
            return any(contains_input_quote(item, quote) for item in value)
        return False

    accepted = []
    for value in facts:
        fact = LearningFact.model_validate(value).model_dump()
        citations = []
        for citation in fact["evidence"]:
            location = citation.get("location", "output")
            if location == "user_query":
                user_query = str(context.request_state.get("_learning_user_query") or "")
                if citation["tool"] != "user_query" or citation["quote"] not in user_query:
                    raise ValueError("No exact user-query excerpt supports this correction")
                citations.append({
                    "tool": "user_query",
                    "quote": citation["quote"],
                    "location": "user_query",
                    "source": {"kind": "user_provided_claim", "status": "unverified_pending_review"},
                })
                continue
            match = next(
                (
                    call
                    for call in calls
                    if call.get("tool") == citation["tool"]
                    and not call.get("internal")
                    and not failed_call(call)
                    and (
                        citation["quote"] in str(call.get("output", ""))
                        if location == "output"
                        else contains_input_quote(call.get("input", {}), citation["quote"])
                    )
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
                    "from",
                    "to",
                    "time_range",
                    "start_time",
                    "end_time",
                    "start_epoch",
                    "end_epoch",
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
            citations.append({
                "tool": citation["tool"],
                "quote": citation["quote"],
                "location": location,
                "source": source,
            })
        if any(item["location"] == "user_query" for item in citations):
            if fact["kind"] != "inference":
                raise ValueError("User-provided corrections must remain labeled as unverified inferences")
            if not any(item["location"] != "user_query" for item in citations):
                raise ValueError("A user-provided correction also needs independent source evidence for the named entities")
        accepted.append({"kind": fact["kind"], "statement": fact["statement"], "evidence": citations})
    if not accepted:
        raise ValueError("At least one evidence-backed fact is required")
    return accepted


def facts_content(facts, *, include_quotes=True):
    lines = []
    for fact in facts:
        if fact.get("kind") == "inference":
            lines.append("Inference (unverified; human review required): " + fact["statement"])
        else:
            lines.append("Fact: " + fact["statement"])
        for citation in fact["evidence"]:
            if include_quotes:
                lines.append(
                    f"Evidence ({citation['tool']} {citation.get('location', 'output')}): "
                    f"{citation['quote']}"
                )
            else:
                lines.append(
                    f"Evidence tool: {citation['tool']} ({citation.get('location', 'output')})"
                )
            lines.append("Source: " + str(citation["source"]))
    return "\n".join(lines)


def fact_metadata(facts):
    if not facts or any(not fact.get("statement") or not fact.get("evidence") for fact in facts):
        raise ValueError("Free-form learnings are disabled; investigation-backed facts and provenance are required")
    return {"evidence_checked": True, "facts": facts, "observed_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
