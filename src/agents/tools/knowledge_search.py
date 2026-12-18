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

_PICKER_JSON_INSTRUCTION = (
    'Reply only as JSON: {"retrieval_ranks": [<retrieval_rank int>, ...], '
    '"reason": "<short rationale>"}.'
)
_MEMORY_IDS_PROMPT_RE = re.compile(
    r'Reply only as JSON:\s*\{\{?\s*"memory_ids"\s*:.*?\}\}?\.',
    re.DOTALL,
)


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


_LEARNING_USAGE_NOTE = (
    "(use as leads; verify revision-sensitive code and live state; "
    "try read-only probes with a learning's exact identifiers or selectors before "
    "guessing alternatives, unless authoritative current evidence contradicts them; "
    "if live verification fails due to a tool error, report the mapping as a labeled, "
    "unverified last-known value rather than discarding it or stating it as current state):\n"
)


def format_approved_learning_context(
    request_state: dict[str, Any], agent_role: str | None = None
) -> str:
    """Render request-wide and agent-task knowledge as probeable guidance, not live evidence."""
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
            + _LEARNING_USAGE_NOTE
            + context.strip()
        )
    if isinstance(task_context, str) and task_context.strip():
        sections.append(
            "Additional approved reusable knowledge searched for this agent task "
            + _LEARNING_USAGE_NOTE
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


def _build_picker_system_prompt(limit: int) -> str:
    prompt = AGENTIC_PICKER_PROMPT.replace("{limit}", str(limit))
    updated, count = _MEMORY_IDS_PROMPT_RE.subn(
        lambda _: _PICKER_JSON_INSTRUCTION, prompt, count=1
    )
    if count:
        return updated
    if '"memory_ids"' in prompt:
        logger.warning(
            "[search_knowledge] AGENTIC_PICKER_PROMPT still references memory_ids "
            "in an unrecognized format; update knowledge_prompts.py to request retrieval_ranks"
        )
    return prompt


def _parse_rank(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        text = value.strip()
        if re.fullmatch(r"[0-9]+", text):
            return int(text)
    return None


def _select_picker_candidates(
    parsed: dict[str, Any], candidates: list[dict], limit: int
) -> tuple[list[dict] | None, str]:
    """Map picker output (dense 1-based retrieval_ranks) back to candidate dicts.

    Returns (None, reason) when the response schema itself is invalid,
    ([], reason) when empty or no valid candidate matched, or the deduplicated
    candidate list capped at ``limit``.
    """
    reason = str(parsed.get("reason") or "")
    by_rank = {rank: candidate for rank, candidate in enumerate(candidates, start=1)}

    if "retrieval_ranks" in parsed:
        raw_picks = parsed.get("retrieval_ranks")
        if raw_picks is None:
            return [], reason
        if not isinstance(raw_picks, list):
            logger.warning("[search_knowledge] picker returned invalid retrieval_ranks")
            return None, reason
        selected: list[dict] = []
        seen_ranks: set[int] = set()
        invalid_picks: list[Any] = []
        for item in raw_picks:
            rank = _parse_rank(item)
            if rank is None or rank not in by_rank:
                invalid_picks.append(item)
                continue
            if rank in seen_ranks:
                continue
            seen_ranks.add(rank)
            selected.append(by_rank[rank])
            if len(selected) >= limit:
                break
        if invalid_picks:
            logger.warning(
                "[search_knowledge] picker returned invalid/out-of-range retrieval_ranks: %s "
                "(valid range: 1..%d)",
                invalid_picks,
                len(candidates),
            )
        return selected, reason

    if "memory_ids" in parsed:
        raw_ids = parsed.get("memory_ids")
        if raw_ids is None:
            return [], reason
        if not isinstance(raw_ids, list):
            logger.warning("[search_knowledge] picker returned invalid memory_ids")
            return None, reason
        logger.warning(
            "[search_knowledge] picker returned legacy memory_ids key; "
            "update AGENTIC_PICKER_PROMPT to return retrieval_ranks"
        )
        by_id = {candidate["memory_id"]: candidate for candidate in candidates}
        selected = []
        seen_ids: set[str] = set()
        invalid_picks = []
        for item in raw_ids:
            candidate = None
            if isinstance(item, str) and item in by_id:
                candidate = by_id[item]
            else:
                rank = _parse_rank(item)
                if rank is not None and rank in by_rank:
                    candidate = by_rank[rank]
            if candidate is None:
                invalid_picks.append(item)
                continue
            memory_id = candidate["memory_id"]
            if memory_id in seen_ids:
                continue
            seen_ids.add(memory_id)
            selected.append(candidate)
            if len(selected) >= limit:
                break
        if invalid_picks:
            logger.warning(
                "[search_knowledge] picker returned unmatched memory_ids: %s",
                invalid_picks,
            )
        return selected, reason

    logger.warning("[search_knowledge] picker returned invalid retrieval_ranks")
    return None, reason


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

    # Strip memory_id UUIDs from the LLM-facing payload so the picker only selects
    # dense 1-based retrieval_rank integers; Python maps them back to real UUIDs.
    picker_candidates = [
        {
            "retrieval_rank": summary["retrieval_rank"],
            "title": summary["title"],
            "when_to_use": summary["when_to_use"],
            "summary": summary["summary"],
            "match_signals": summary["match_signals"],
        }
        for summary in summaries
    ]

    try:
        parsed = llm.json_response(
            system_prompt=_build_picker_system_prompt(limit),
            user_prompt=json.dumps({"query": queries, "candidates": picker_candidates}),
            model=picker_model_id,
            service="knowledge_picker",
            max_output_tokens=512,
        )
    except Exception as exc:
        logger.warning("[search_knowledge] agentic picker failed: %s", exc)
        return _render_fallback(summaries, limit)
    if not isinstance(parsed, dict) or not parsed:
        logger.warning("[search_knowledge] picker returned invalid JSON")
        return _render_fallback(summaries, limit)

    selected, reason = _select_picker_candidates(parsed, candidates, limit)
    if selected is None:
        return _render_fallback(summaries, limit)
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
