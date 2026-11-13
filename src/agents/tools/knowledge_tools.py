from __future__ import annotations

import logging
from typing import Any

from pydantic import BaseModel, Field

from src.agents.tools.knowledge_search import search_agentic, search_vector
from src.agents.tools.learning_facts import LearningFact, facts_content, grounded_facts
from src.agents.tools.learning_quality import evaluate_learning_quality
from src.agents.tools.tool_def import ToolDef
from src.services.memory.agent_memory_postgres import KNOWLEDGE_DB_KEY

logger = logging.getLogger(__name__)
_SERVICE_AGENT_ROLES = [
    "pcomp",
    "gql_router",
    "layout_service",
    "auth_services",
    "deployment",
    "launchdarkly",
    "atlassian",
    "coralogix",
    "core",
]


class SearchKnowledgeInput(BaseModel):
    queries: list[str] = Field(
        description="List of 2-4 varied search queries based on the service, symptom, and diagnostic question."
    )
    limit: int = Field(default=5, description="Maximum number of results to return")
    db_key: str = Field(default="", description="Optional database-key filter. Empty = no filter.")


class SaveLearningInput(BaseModel):
    title: str = Field(description="Short, descriptive title for this learning (e.g. 'How to debug overdelivery')")
    when_to_use: str = Field(
        default="",
        description=(
            "Short description of when to apply this reusable service or platform finding. This is used for search matching."
        ),
    )
    facts: list[LearningFact] = Field(
        min_length=1,
        max_length=6,
        description=(
            "Only directly observed facts, each with exact investigation-source excerpts. "
            "No assumptions, hypotheses or unsupported causes."
        ),
    )


def create_knowledge_tools(  # noqa: C901
    memory_db: Any,
    llm: Any = None,
    mode: str = "vector",
    *,
    picker_model_id: str,
) -> list[ToolDef]:
    if memory_db is None:
        return []

    def search_knowledge(
        queries: list[str],
        limit: int = 5,
        db_key: str = "",
    ) -> str:
        if not memory_db:
            return "Error: memory DB not available"
        resolved_db_key = (db_key or "").strip() or None
        if mode == "agentic":
            try:
                return search_agentic(
                    memory_db,
                    llm,
                    queries,
                    limit,
                    resolved_db_key,
                    picker_model_id=picker_model_id,
                )
            except Exception as exc:
                logger.warning("[search_knowledge] agentic mode failed: %s", exc)
                return f"Error searching knowledge (agentic): {exc}"
        try:
            return search_vector(memory_db, queries, limit, resolved_db_key)
        except Exception as exc:
            return f"Error searching knowledge: {exc}"

    def save_learning(title: str, facts: list[dict], when_to_use: str = "") -> str:
        if not memory_db:
            return "Error: memory DB not available"
        try:
            verified_facts = grounded_facts(facts)
        except ValueError as error:
            return f"Learning rejected: {error}"
        content = facts_content(verified_facts)
        approved, reason = evaluate_learning_quality(
            llm,
            title,
            content,
            when_to_use,
            model_id=picker_model_id,
        )
        if not approved:
            logger.info(
                "[save_learning] rejected: title=%r reason=%s",
                (title or "")[:80],
                reason,
            )
            return (
                f"Learning rejected by quality judge: {reason}. "
                "Only save learnings that capture a reusable platform "
                "finding (generic behaviour, diagnostic pattern, or "
                "resolution that generalises). Do not save blocked-"
                "investigation summaries, tool-failure notes, one-off "
                "incident transcripts, or hedge-only conclusions."
            )
        try:
            memory_id = memory_db.save_learning(
                title=title,
                content=content,
                category="debugging",
                db_key=KNOWLEDGE_DB_KEY,
                when_to_use=when_to_use,
                facts=verified_facts,
            )
        except Exception as exc:
            return f"Error saving learning: {exc}"
        return (
            f"Learning saved as PENDING (id={memory_id}). "
            f"A user must approve it via PATCH /learnings/{memory_id} "
            f"before it appears in knowledge search results."
        )

    return [
        ToolDef(
            name="search_knowledge",
            description=(
                "Search the internal knowledge base for APPROVED debugging runbooks. "
                "Returns only status='approved' AND category='debugging' entries. "
                "The mode (vector vs agentic) is set by KNOWLEDGE_SEARCH_MODE. Use "
                "this BEFORE search_atlassian — it's faster and contains curated, verified "
                "information."
            ),
            func=search_knowledge,
            args_schema=SearchKnowledgeInput,
            agent_roles=_SERVICE_AGENT_ROLES,
        ),
        ToolDef(
            name="save_learning",
            description=(
                "Propose up to six reusable hard facts as pending knowledge. Each statement needs "
                "exact quotes from successful investigation tool results. No assumptions, hypotheses, "
                "unverified root causes, inferred causality or timeless claims about runtime snapshots. "
                "The factual-support check must pass; approval is still required through PATCH /learnings/<id>."
            ),
            func=save_learning,
            args_schema=SaveLearningInput,
            agent_roles=_SERVICE_AGENT_ROLES,
        ),
    ]
