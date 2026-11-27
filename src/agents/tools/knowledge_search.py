from __future__ import annotations

import json
import logging
from typing import Any

from src.agents.tools.knowledge_prompts import AGENTIC_PICKER_PROMPT

logger = logging.getLogger(__name__)

_MAX_CANDIDATES = 50
_SUMMARY_CHARS = 400
_FULL_CONTENT_CHARS = 4_000


def _render_learning(
    learning: dict,
    body: str,
    *,
    similarity: float | None = None,
) -> str:
    metadata = [f"learning_id: {learning.get('memory_id')}"]
    if learning.get("category"):
        metadata.append(f"category: {learning['category']}")
    if learning.get("when_to_use"):
        metadata.append(f"when_to_use: {learning['when_to_use']}")
    if similarity is not None:
        metadata.append(f"similarity: {similarity:.2f}")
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
            "Relevant approved reusable knowledge retrieved at request start "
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


def search_vector(
    memory_db: Any,
    queries: list[str],
    limit: int,
    db_key: str | None,
) -> str:
    matches: dict[str, dict] = {}
    for query in queries:
        for learning in memory_db.search_knowledge(
            query,
            db_key=db_key,
            limit=limit,
        ):
            memory_id = learning["memory_id"]
            previous = matches.get(memory_id)
            if previous is None or learning["similarity"] > previous["similarity"]:
                matches[memory_id] = learning

    if not matches:
        return decisive_empty_message()
    ranked = sorted(
        matches.values(),
        key=lambda item: item["similarity"],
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
        )
        for learning in ranked
    )


def search_agentic(
    memory_db: Any,
    llm: Any,
    queries: list[str],
    limit: int,
    db_key: str | None,
    *,
    picker_model_id: str,
) -> str:
    learnings, _total = memory_db.list_learnings(
        status="approved",
        db_key=db_key,
        limit=_MAX_CANDIDATES,
    )
    candidates = [
        {
            "memory_id": learning.get("memory_id"),
            "title": learning.get("title"),
            "when_to_use": learning.get("when_to_use") or "",
            "category": learning.get("category"),
            "content": learning.get("content") or "",
        }
        for learning in learnings
    ]
    if not candidates:
        return decisive_empty_message()

    summaries = [
        {
            "memory_id": candidate["memory_id"],
            "title": candidate["title"],
            "when_to_use": candidate["when_to_use"],
            "category": candidate["category"],
            "summary": candidate["content"][:_SUMMARY_CHARS],
        }
        for candidate in candidates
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
        return f"No relevant learnings selected. {reason}"

    by_id = {candidate["memory_id"]: candidate for candidate in candidates}
    selected = [
        by_id[memory_id] for memory_id in picked_ids[:limit] if memory_id in by_id
    ]
    if not selected:
        return f"No relevant learnings selected. {reason}"
    return "\n\n---\n\n".join(
        _render_learning(learning, learning["content"][:_FULL_CONTENT_CHARS])
        for learning in selected
    )


def _render_fallback(summaries: list[dict], limit: int) -> str:
    return "\n\n---\n\n".join(
        _render_learning(summary, summary["summary"]) for summary in summaries[:limit]
    )


def decisive_empty_message() -> str:
    return (
        "No approved knowledge entries match this query. "
        "Continue with the evidence source appropriate to the original question. "
        "An empty memory search is not a reason to search Atlassian. "
        "Do NOT call search_knowledge again with the same or similar "
        "queries in this request — the answer will not change."
    )
