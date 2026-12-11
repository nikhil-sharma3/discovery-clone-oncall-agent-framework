"""Require cited observations or explicitly labeled inferences for learning proposals."""

import re
import json
from datetime import datetime, timezone
from typing import Literal

from pydantic import BaseModel, Field

from src.agents.investigation import failed_call
from src.agents.tool_selection import mcp_provider_for_tool
from src.llm.run_context import current_request_context


class FactCitation(BaseModel):
    tool: str = Field(min_length=1, max_length=100)
    quote: str = Field(
        min_length=8,
        max_length=600,
        description="Short exact excerpt from a successful tool result, scoped tool error, or tool input.",
    )
    location: Literal[
        "input", "error_input", "output", "error_output", "schema", "user_query"
    ] = Field(
        default="output",
        description=(
            "Cite input for a successful selector, error_input for an attempted failed selector, "
            "output for successful returned evidence, error_output for "
            "an exact scoped tool error, schema for a runtime tool contract, or user_query "
            "for an exact user-provided statement."
        ),
    )


class GraphEntity(BaseModel):
    """A named concept used to connect compact, approved investigation facts."""

    name: str = Field(min_length=2, max_length=120)
    kind: Literal[
        "service",
        "repository",
        "package",
        "symbol",
        "endpoint",
        "config_flag",
        "query_pattern",
        "cluster",
        "resource",
        "concept",
        "document",
    ]


class GraphRelation(BaseModel):
    """A concise relationship whose endpoints must also be listed as entities."""

    subject: str = Field(min_length=2, max_length=120)
    predicate: Literal[
        "calls",
        "owns",
        "depends_on",
        "configured_by",
        "controls",
        "publishes",
        "queried_with",
        "deployed_to",
        "implements",
        "documents",
    ]
    object: str = Field(min_length=2, max_length=120)


class LearningFact(BaseModel):
    kind: Literal["observation", "inference"] = Field(
        default="observation",
        description=(
            "Use observation only for a claim established by non-user source evidence. A user claim that "
            "lacks independent corroboration is an inference; independent evidence and a verified judge decision "
            "can promote a testable claim, while unresolved claims remain pending."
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
    entities: list[GraphEntity] = Field(
        default_factory=list,
        max_length=8,
        description="Up to 8 named, evidence-grounded entities that make this fact discoverable by related investigations.",
    )
    relations: list[GraphRelation] = Field(
        default_factory=list,
        max_length=8,
        description="Up to 8 evidence-grounded relationships among the listed entities.",
    )


def grounded_facts(facts):  # noqa: C901
    if not 1 <= len(facts) <= 3:
        raise ValueError(
            "Propose 1-3 concise reusable learnings with exact provenance, not an investigation transcript"
        )
    context = current_request_context.get(None)
    if context is None:
        raise ValueError("No investigation evidence is available")
    calls = [
        *context.request_state.get("_learning_evidence", []),
        *context.request_state.get("_learning_source_calls", []),
        *context.tool_calls_log,
    ]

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
            source_tool = citation["tool"]
            if location == "user_query":
                user_statements = (
                    context.request_state.get("_learning_user_statements") or []
                )
                matched_statement = next(
                    (
                        statement
                        for statement in user_statements
                        if citation["quote"] in statement
                    ),
                    None,
                )
                if citation["tool"] != "user_query" or matched_statement is None:
                    raise ValueError(
                        "No exact user-query excerpt supports this correction"
                    )
                citations.append(
                    {
                        "tool": "user_query",
                        "quote": citation["quote"],
                        "location": "user_query",
                        "source": {
                            "kind": "user_provided_claim",
                            "status": "unverified_pending_review",
                            "message_index": user_statements.index(matched_statement),
                        },
                    }
                )
                continue
            if location == "schema":
                schema = (
                    context.request_state.get("_learning_tool_schemas") or {}
                ).get(citation["tool"])
                if not schema or citation["quote"] not in json.dumps(
                    schema, ensure_ascii=False
                ):
                    raise ValueError(
                        f"No runtime schema excerpt supports the contract claim for {citation['tool']}"
                    )
                citations.append(
                    {
                        "tool": citation["tool"],
                        "quote": citation["quote"],
                        "location": "schema",
                        "source": {
                            "kind": "runtime_tool_schema",
                            "provider": schema.get("provider", "local"),
                            "tool_call_status": "schema",
                        },
                    }
                )
                continue
            match = None
            if (
                source_tool
                in {
                    "read_investigation_evidence",
                    "process_investigation_evidence",
                }
                and location == "output"
            ):
                derived_call = next(
                    (
                        call
                        for call in calls
                        if call.get("tool") == source_tool
                        and not call.get("internal")
                        and not failed_call(call)
                        and citation["quote"] in str(call.get("output", ""))
                    ),
                    None,
                )
                evidence_id = (derived_call or {}).get("input", {}).get("evidence_id")
                if not evidence_id and derived_call is not None:
                    try:
                        evidence_id = json.loads(derived_call.get("output", "{}"))[
                            "evidence_id"
                        ]
                    except (KeyError, TypeError, ValueError):
                        evidence_id = None
                state = context.request_state
                origin = (state.get("_evidence_source_records") or {}).get(evidence_id)
                full_output = (state.get("_evidence_outputs") or {}).get(evidence_id)
                if (
                    origin
                    and full_output is not None
                    and citation["quote"] in str(full_output)
                    and origin.get("status") != "failed"
                ):
                    source_tool = origin["tool"]
                    match = {
                        "tool": source_tool,
                        "input": origin.get("input") or {},
                        "output": str(full_output),
                        "status": origin.get("status", "succeeded"),
                        "provider": origin.get("provider"),
                        "call_index": origin.get("call_index"),
                    }
                else:
                    raise ValueError(
                        "Cached evidence must be traceable to its original successful source tool"
                    )
            if match is None:
                match = next(
                    (
                        call
                        for call in calls
                        if call.get("tool") == source_tool
                        and not call.get("internal")
                        and (
                            (
                                location == "error_output"
                                and (
                                    call.get("status") == "failed" or failed_call(call)
                                )
                            )
                            or (
                                location == "output"
                                and call.get("status") != "failed"
                                and not failed_call(call)
                            )
                            or (
                                location == "error_input"
                                and (
                                    call.get("status") == "failed" or failed_call(call)
                                )
                            )
                            or (
                                location == "input"
                                and call.get("status") != "failed"
                                and not failed_call(call)
                            )
                        )
                        and (
                            citation["quote"] in str(call.get("output", ""))
                            if location in {"output", "error_output"}
                            else contains_input_quote(
                                call.get("input", {}), citation["quote"]
                            )
                        )
                    ),
                    None,
                )
            if match is None and location in {"output", "error_output"}:
                # Large tool results are returned to the model as a short page,
                # while the request-local cache retains the complete response.
                # Resolve that page back to the originating call so a cited
                # excerpt can be grounded without copying the full payload into
                # the tool log or the model prompt.
                state = context.request_state
                evidence_outputs = state.get("_evidence_outputs") or {}
                evidence_sources = state.get("_evidence_source_records") or {}
                for evidence_id, full_output in evidence_outputs.items():
                    origin = evidence_sources.get(evidence_id) or {}
                    if (
                        origin.get("tool") == source_tool
                        and citation["quote"] in str(full_output)
                        and (
                            (location == "output" and origin.get("status") != "failed")
                            or (
                                location == "error_output"
                                and origin.get("status") == "failed"
                            )
                        )
                    ):
                        match = {
                            "tool": origin["tool"],
                            "input": origin.get("input") or {},
                            "output": str(full_output),
                            "status": origin.get("status", "succeeded"),
                            "provider": origin.get("provider"),
                            "call_index": origin.get("call_index"),
                        }
                        break
            if match is None:
                raise ValueError(
                    "No successful investigation result supports the exact excerpt from "
                    f"{source_tool}"
                )
            if (
                source_tool
                in {
                    "search_knowledge",
                    "save_learning",
                    "update_investigation",
                }
                or citation["tool"].startswith("delegate_to_")
                or "ask_codebase" in source_tool
                or (
                    source_tool.startswith("read_") and source_tool.endswith("_context")
                )
            ):
                raise ValueError(
                    "Prior learning, agent conclusions and checklists are not independent source evidence"
                )
            args = match.get("input") or {}
            source = {
                "tool_call_status": match.get(
                    "status", "failed" if failed_call(match) else "succeeded"
                ),
                "provider": match.get("provider")
                or mcp_provider_for_tool(source_tool)
                or "local",
                **{
                    key: match[key]
                    for key in ("call_index", "tool_call_number", "tool_call_count")
                    if key in match
                },
                **(
                    {"reported_provider": match["reported_provider"]}
                    if match.get("reported_provider")
                    else {}
                ),
                **{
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
                },
            }
            if source_tool in {"repository_read_files", "repository_search"}:
                source.setdefault("ref", args.get("ref", "HEAD"))
            if isinstance(args.get("files"), list):
                source["files"] = [
                    {
                        **{key: item[key] for key in ("repo", "path") if key in item},
                        "ref": item.get("ref", "HEAD"),
                    }
                    for item in args["files"]
                    if isinstance(item, dict)
                ]
            commits = re.findall(
                r"(?:resolved commit:|Commit:)\s*([0-9a-f]{40})",
                str(match.get("output", "")),
                re.I,
            )
            if commits:
                source["resolved_commits"] = sorted(set(commits))
            citations.append(
                {
                    "tool": source_tool,
                    "quote": citation["quote"],
                    "location": location,
                    "source": source,
                }
            )
        if any(item["location"] == "user_query" for item in citations):
            independently_sourced = any(
                item["location"] != "user_query" for item in citations
            )
            if fact["kind"] == "observation" and not independently_sourced:
                raise ValueError(
                    "A user-provided claim needs independent source evidence before it can be an observation"
                )
            if fact["kind"] == "inference" and not re.search(
                (
                    r"\b(user[- ]reported|user reports?|user(?:'s)? statement|"
                    r"according to the user|user says|user stated|user clarified)\b"
                ),
                fact["statement"],
                re.IGNORECASE,
            ):
                raise ValueError(
                    "Unverified user-provided statements must be explicitly attributed in the learning text"
                )
        entities = fact.get("entities", [])
        entity_names = {item["name"].strip().casefold() for item in entities}
        relations = fact.get("relations", [])
        for relation in relations:
            subject = relation["subject"].strip().casefold()
            object_ = relation["object"].strip().casefold()
            if subject not in entity_names or object_ not in entity_names:
                raise ValueError(
                    "Graph relationship endpoints must be included in the fact's cited entities"
                )
        accepted.append(
            {
                "kind": fact["kind"],
                "statement": fact["statement"],
                "evidence": citations,
                "entities": entities,
                "relations": relations,
            }
        )
    if not accepted:
        raise ValueError("At least one evidence-backed fact is required")
    return accepted


def facts_content(facts, *, include_quotes=True):
    lines = []
    for fact in facts:
        if fact.get("kind") == "inference":
            lines.append(
                "Inference (unverified; human review required): " + fact["statement"]
            )
        else:
            lines.append("Fact: " + fact["statement"])
        entities = fact.get("entities", [])
        relations = fact.get("relations", [])
        if entities:
            lines.append(
                "Knowledge graph entities: "
                + ", ".join(
                    f"{entity['name']} ({entity['kind']})" for entity in entities
                )
            )
        if relations:
            lines.append(
                "Knowledge graph relations: "
                + "; ".join(
                    f"{relation['subject']} {relation['predicate']} {relation['object']}"
                    for relation in relations
                )
            )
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


def has_independent_source_evidence(facts) -> bool:
    """Whether every proposed fact cites at least one non-user source."""
    if not isinstance(facts, list) or not facts:
        return False
    return all(
        isinstance(fact, dict)
        and any(
            isinstance(citation, dict)
            and citation.get("location") != "user_query"
            and citation.get("tool") != "user_query"
            for citation in (
                fact.get("evidence") if isinstance(fact.get("evidence"), list) else []
            )
        )
        for fact in facts
    )


def _is_user_query_citation(citation) -> bool:
    return (
        citation.get("location") == "user_query" or citation.get("tool") == "user_query"
    )


def _repository_evidence_ref_classification(source) -> tuple[bool, bool]:
    requested_ref = source.get("ref")
    resolved_commits = {
        str(commit).strip().casefold()
        for commit in source.get("resolved_commits", [])
        if commit
    }
    refs = [requested_ref]
    for item in source.get("files", []):
        if not isinstance(item, dict):
            continue
        file_ref = item.get("ref")
        # Older learning records put the resolved commit in each file's ref field.
        # When the request was HEAD, that SHA is resolution metadata, not a custom ref.
        if (
            requested_ref
            and str(requested_ref).strip().casefold()
            in {"head", "default", "default-branch"}
            and str(file_ref or "").strip().casefold() in resolved_commits
        ):
            continue
        refs.append(file_ref)
    explicit_refs = [str(ref).strip() for ref in refs if ref]
    is_default_branch = bool(explicit_refs) and all(
        ref.casefold() in {"head", "default", "default-branch"} for ref in explicit_refs
    )
    return not is_default_branch, is_default_branch


def _citation_has_runtime_scope(source) -> bool:
    provider = str(source.get("provider") or "").casefold()
    return provider in {
        "coralogix",
        "eks",
        "harness",
        "launchdarkly",
        "statsig",
    } and any(
        source.get(key)
        for key in (
            "environment",
            "cluster_name",
            "namespace",
            "service",
            "project",
            "time_range",
            "start_time",
            "start_epoch",
        )
    )


def framework_auto_approval_blocker(facts) -> str | None:
    """Require independent source evidence before the judge may auto-approve claims."""
    for fact in facts or []:
        citations = fact.get("evidence", [])
        source_citations = [
            citation for citation in citations if not _is_user_query_citation(citation)
        ]
        has_user_claim = any(
            _is_user_query_citation(citation) for citation in citations
        )
        if fact.get("kind", "observation") == "inference" and not source_citations:
            return "the hypothesis has no independent source evidence"
        if has_user_claim and not source_citations:
            return "a user-provided claim has no independent source evidence"
        custom_ref_code = False
        default_branch_code = False
        has_live_scope = False
        for citation in source_citations:
            source = citation.get("source") or {}
            tool = citation.get("tool", "")
            if tool in {"repository_read_files", "repository_search"}:
                has_custom_ref, is_default_branch = (
                    _repository_evidence_ref_classification(source)
                )
                custom_ref_code = custom_ref_code or has_custom_ref
                default_branch_code = default_branch_code or is_default_branch
            if _citation_has_runtime_scope(source):
                has_live_scope = True
        if custom_ref_code and not (default_branch_code or has_live_scope):
            return (
                "code evidence is pinned to a custom ref; verify it on the default branch "
                "or corroborate it with live/deployed evidence before auto-approval"
            )
    return None


def fact_metadata(facts):
    if not facts or any(
        not fact.get("statement") or not fact.get("evidence") for fact in facts
    ):
        raise ValueError(
            "Free-form learnings are disabled; investigation-backed facts and provenance are required"
        )
    entities = {}
    relations = {}
    for fact in facts:
        for entity in fact.get("entities", []):
            name = " ".join(entity["name"].split())
            key = (entity["kind"], name.casefold())
            entities[key] = {
                "kind": entity["kind"],
                "name": name,
                "key": f"{key[0]}:{key[1]}",
            }
        for relation in fact.get("relations", []):
            key = (
                relation["subject"].strip().casefold(),
                relation["predicate"],
                relation["object"].strip().casefold(),
            )
            relations[key] = {
                "subject": relation["subject"].strip(),
                "predicate": relation["predicate"],
                "object": relation["object"].strip(),
            }
    return {
        "evidence_checked": True,
        "facts": facts,
        "graph_entities": sorted(
            entities.values(), key=lambda item: (item["kind"], item["name"].casefold())
        ),
        "graph_relations": sorted(
            relations.values(),
            key=lambda item: (
                item["subject"].casefold(),
                item["predicate"],
                item["object"].casefold(),
            ),
        ),
        "observed_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
