from __future__ import annotations

import json
import logging
import re
from typing import Any

from src.agents.tools.knowledge_prompts import AGENTIC_PICKER_PROMPT

logger = logging.getLogger(__name__)

_MAX_CANDIDATES = 100
_SUMMARY_CHARS = 650
_FULL_CONTENT_CHARS = 4_000


_SYNTHETIC_WRAPPER_RES = (
    re.compile(
        r"^\s*Write a clear Slack reply in plain, direct language\..*?Use Slack mrkdwn, not tables\.\s*",
        re.DOTALL,
    ),
    re.compile(
        r"^\s*Current time:\s*\S+\.\s*Use this as the reference for relative time calculations.*?current evidence\.\s*",
        re.DOTALL,
    ),
    re.compile(
        r"^\s*You are continuing a (?:thread|Playground) conversation\..*?"
        r"(?:Recheck source references for missing details\.|instruction for this turn\.)\s*",
        re.DOTALL,
    ),
)


def _compact_picker_queries(queries: list[str]) -> list[str]:
    """Strip internal serialized state JSON and prompt wrappers while keeping all human text."""
    cleaned: list[str] = []
    for query in queries:
        text = str(query or "")
        for pattern in _SYNTHETIC_WRAPPER_RES:
            text = pattern.sub("", text)
        before, marker, rest = text.partition("## Compacted prior context")
        if marker:
            rest, _, _ = rest.partition("Latest structured investigation note")
            rest, _, _ = rest.partition("[latest investigation findings")
            parts: list[str] = []
            if before.strip():
                parts.append(before.strip())
            orig_m = re.search(
                r"Original request:\s*(.+?)(?=\n(?:Most recent prior clarification:|Latest response:)|$)",
                rest,
                re.DOTALL,
            )
            if orig_m:
                parts.append(
                    "Original request: " + " ".join(orig_m.group(1).split())[:800]
                )
            clar_m = re.search(
                r"Most recent prior clarification:\s*(.+?)(?=\nLatest response:|$)",
                rest,
                re.DOTALL,
            )
            if clar_m:
                parts.append(
                    "Clarification: " + " ".join(clar_m.group(1).split())[:600]
                )
            resp_m = re.search(r"Latest response:\s*(.+)$", rest, re.DOTALL)
            if resp_m:
                plain_resp = resp_m.group(1).replace("|", " ")
                plain_resp = " ".join(plain_resp.split())[:1_000]
                if plain_resp:
                    parts.append("Prior answer summary: " + plain_resp)
            text = "\n".join(parts)
        text, _, _ = text.partition("[latest investigation findings")
        normalized = " ".join(text.split())[:4_000]
        if normalized and normalized not in cleaned:
            cleaned.append(normalized)
    return cleaned or [str(q)[:1_000] for q in queries if str(q).strip()][:3]


def _render_learning(
    learning: dict,
    body: str,
    *,
    similarity: float | None = None,
    hybrid_score: float | None = None,
) -> str:
    metadata = [f"learning_id: {learning.get('memory_id')}"]
    if learning.get("category"):
        metadata.append(f"category: {learning['category']}")
    if learning.get("when_to_use"):
        metadata.append(f"when_to_use: {learning['when_to_use']}")
    if hybrid_score is not None:
        metadata.append(f"hybrid_relevance: {hybrid_score:.4f}")
    if similarity is not None and similarity > 0:
        metadata.append(f"embedding_similarity: {similarity:.2f}")
    if learning.get("match_signals"):
        metadata.append("matched_by: " + ", ".join(learning["match_signals"]))
    if learning.get("graph_related"):
        shared = ", ".join(
            f"{item['name']} ({item['kind']})"
            for item in learning.get("graph_entities", [])
            if item.get("name") and item.get("kind")
        )
        metadata.append(f"graph-linked via: {shared or 'shared entity'}")
    return (
        f"## {learning.get('title') or '(untitled learning)'}\n"
        + "\n".join(metadata)
        + f"\n\n{body}"
    )


def format_approved_learning_context(
    request_state: dict[str, Any], agent_role: str | None = None
) -> str:
    """Render request-wide and agent-task knowledge as guidance, not live evidence."""
    context = request_state.get("_approved_learning_context")
    if not isinstance(context, str):
        context = ""
    task_context = ""
    if agent_role:
        by_agent = request_state.get("_agent_approved_learning_context") or {}
        task_context = by_agent.get(agent_role, "")
    sections = []
    if context.strip():
        sections.append(
            "Relevant approved domain/architecture knowledge retrieved at request start "
            "(use as leads; verify revision-sensitive code and live state):\n"
            + context.strip()
        )
    if isinstance(task_context, str) and task_context.strip():
        sections.append(
            "Additional approved reusable knowledge searched for this agent task "
            "(use as leads; verify revision-sensitive code and live state):\n"
            + task_context.strip()
        )
    if not sections:
        return ""
    return "\n\n".join(sections)


def _merge_candidate(matches: dict[str, dict], learning: dict) -> None:
    memory_id = learning["memory_id"]
    previous = matches.get(memory_id)
    if previous is None:
        matches[memory_id] = dict(learning)
        return
    previous["hybrid_score"] = previous.get(
        "hybrid_score", previous.get("similarity", 0.0)
    ) + learning.get("hybrid_score", learning.get("similarity", 0.0))
    previous["similarity"] = max(
        previous.get("similarity", 0.0), learning.get("similarity", 0.0)
    )
    previous["match_signals"] = sorted(
        set(previous.get("match_signals", [])) | set(learning.get("match_signals", []))
    )


def search_vector(
    memory_db: Any,
    queries: list[str],
    limit: int,
    db_key: str | None,
) -> str:
    queries = _compact_picker_queries(queries)
    candidate_limit = min(_MAX_CANDIDATES, max(50, limit * 10))
    matches: dict[str, dict] = {}
    for query in queries:
        for learning in memory_db.search_knowledge(
            query,
            db_key=db_key,
            limit=candidate_limit,
        ):
            _merge_candidate(matches, learning)

    if not matches:
        return decisive_empty_message()
    ranked = sorted(
        matches.values(),
        key=lambda item: item.get("hybrid_score", item["similarity"]),
        reverse=True,
    )
    graph_search = getattr(type(memory_db), "search_related_knowledge", None)
    if graph_search and ranked and limit > 1:
        related = graph_search(
            memory_db,
            [item["memory_id"] for item in ranked[: min(3, len(ranked))]],
            db_key=db_key,
            limit=min(3, max(1, limit // 3)),
        )
        related_ids = {item["memory_id"] for item in related}
        ranked = [item for item in ranked if item["memory_id"] not in related_ids]
        ranked = ranked[: max(1, limit - len(related))] + related
    ranked = ranked[:limit]
    return "\n\n---\n\n".join(
        _render_learning(
            learning,
            learning["content"],
            similarity=learning["similarity"],
            hybrid_score=learning.get("hybrid_score"),
        )
        for learning in ranked
    )


def search_agentic(  # noqa: C901 - coordinates broad retrieval, reranking, and fallback
    memory_db: Any,
    llm: Any,
    queries: list[str],
    limit: int,
    db_key: str | None,
    *,
    picker_model_id: str,
) -> str:
    queries = _compact_picker_queries(queries)
    candidate_limit = min(_MAX_CANDIDATES, max(50, limit * 10))
    by_id: dict[str, dict] = {}
    for query in queries:
        for learning in memory_db.search_knowledge(
            query,
            db_key=db_key,
            limit=candidate_limit,
        ):
            _merge_candidate(by_id, learning)
    learnings = sorted(
        by_id.values(),
        key=lambda item: item.get("hybrid_score", item["similarity"]),
        reverse=True,
    )[:_MAX_CANDIDATES]
    candidates = [
        {
            "memory_id": learning.get("memory_id"),
            "title": learning.get("title"),
            "when_to_use": learning.get("when_to_use") or "",
            "content": learning.get("content") or "",
            "match_signals": learning.get("match_signals") or [],
        }
        for learning in learnings
    ]
    if not candidates:
        return decisive_empty_message()

    summaries = [
        {
            "retrieval_rank": rank,
            "memory_id": candidate["memory_id"],
            "title": candidate["title"],
            "when_to_use": candidate["when_to_use"],
            "summary": candidate["content"][:_SUMMARY_CHARS],
            "match_signals": candidate["match_signals"],
        }
        for rank, candidate in enumerate(candidates, start=1)
    ]
    if llm is None:
        return _render_fallback(summaries, limit)

    try:
        parsed = llm.json_response(
            system_prompt=AGENTIC_PICKER_PROMPT.replace("{limit}", str(limit)),
            user_prompt=json.dumps({"query": queries, "candidates": summaries}),
            model=picker_model_id,
            service="knowledge_picker",
            max_output_tokens=512,
        )
    except Exception as exc:
        logger.warning("[search_knowledge] agentic picker failed: %s", exc)
        return _render_fallback(summaries, limit)
    if not parsed:
        logger.warning("[search_knowledge] picker returned invalid JSON")
        return _render_fallback(summaries, limit)

    picked_ids = parsed.get("memory_ids") or []
    reason = str(parsed.get("reason") or "")
    if not isinstance(picked_ids, list):
        logger.warning("[search_knowledge] picker returned invalid memory_ids")
        return _render_fallback(summaries, limit)
    if not picked_ids:
        return _render_fallback(summaries, limit, reason=reason)

    by_id = {candidate["memory_id"]: candidate for candidate in candidates}
    selected = [
        by_id[memory_id] for memory_id in picked_ids[:limit] if memory_id in by_id
    ]
    if not selected:
        return _render_fallback(summaries, limit, reason=reason)
    return "\n\n---\n\n".join(
        _render_learning(learning, learning["content"][:_FULL_CONTENT_CHARS])
        for learning in selected
    )


def _render_fallback(summaries: list[dict], limit: int, *, reason: str = "") -> str:
    intro = (
        "These are the closest broad embedding/keyword candidates; treat them "
        "as leads and judge relevance to the current scope before use."
    )
    if reason:
        intro += f" Ranker note: {reason}"
    entries = "\n\n---\n\n".join(
        _render_learning(summary, summary["summary"]) for summary in summaries[:limit]
    )
    return intro + ("\n\n" + entries if entries else "")


def decisive_empty_message() -> str:
    return (
        "No approved domain knowledge entries match this query. "
        "Continue with the evidence source appropriate to the original question. "
        "An empty memory search is not a reason to search Atlassian. "
        "Do NOT call search_knowledge again with the same or similar "
        "queries in this request — the answer will not change."
    )
