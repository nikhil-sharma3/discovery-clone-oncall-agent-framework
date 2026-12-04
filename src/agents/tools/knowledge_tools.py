from __future__ import annotations

import logging
from typing import Any

from pydantic import BaseModel, Field

from src.agents.tools.knowledge_search import search_agentic, search_vector
from src.agents.tools.learning_facts import LearningFact, facts_content, grounded_facts
from src.agents.tools.learning_quality import evaluate_learning_quality
from src.agents.tools.tool_def import ToolDef
from src.integrations.repository_diagnostics import repository_diagnostic
from src.llm.run_context import current_request_context
from src.services.memory.agent_memory_postgres import KNOWLEDGE_DB_KEY
from src.services.memory.learning_limits import (
    ExistingLearning,
    existing_learning_message,
    prepare_learning,
)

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
    db_key: str = Field(
        default="", description="Optional database-key filter. Empty = no filter."
    )


class SaveLearningInput(BaseModel):
    title: str = Field(
        min_length=1,
        max_length=160,
        description="Short descriptive title for the observed finding",
    )
    when_to_use: str = Field(
        default="",
        max_length=300,
        description=(
            "Short description of when to apply this reusable service or platform finding. This is used for search matching."
        ),
    )
    facts: list[LearningFact] = Field(
        min_length=1,
        max_length=3,
        description=(
            "Cited source observations or user-reported/evidence-backed inferences. Mark unapproved statements "
            "as kind='inference' "
            "and state why they seem plausible, their exact scope, what remains unchecked, and what would verify them. "
            "Do not present an inference as an established fact."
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
        context = current_request_context.get(None)
        if context and context.request_state.get("_refining_learning"):
            return "Learning refinement is read-only. Return evidence for the reviewer."
        if not memory_db:
            return "Error: memory DB not available"
        try:
            verified_facts = grounded_facts(facts)
            prepare_learning(
                title, verified_facts, when_to_use, KNOWLEDGE_DB_KEY, "knowledge"
            )
        except ValueError as error:
            return f"Learning rejected: {error}"
        try:
            existing = memory_db.find_learning_duplicate(
                verified_facts, KNOWLEDGE_DB_KEY
            )
        except Exception as error:
            logger.warning(
                "[save_learning] duplicate check failed: %s",
                repository_diagnostic(str(error), max_chars=1000),
            )
            return "Learning not saved: duplicate check unavailable; retry when database storage is healthy."
        if existing:
            return existing_learning_message(existing["memory_id"], existing["status"])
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
                "Save durable investigation clues established by successful source "
                "evidence, such as service and pipeline names, working query patterns, "
                "code architecture facts, or important document references. Do not "
                "save transient runtime outcomes, unresolved conclusions, tool failures, "
                "transcripts, assumptions, or hedge-only claims."
            )
        try:
            memory_id = memory_db.save_learning(
                title=title,
                content=content,
                category="knowledge",
                db_key=KNOWLEDGE_DB_KEY,
                when_to_use=when_to_use,
                facts=verified_facts,
            )
        except ExistingLearning as existing:
            return existing_learning_message(existing.memory_id, existing.status)
        except Exception as exc:
            return f"Error saving learning: {repository_diagnostic(str(exc), max_chars=1000)}"
        return (
            f"Learning saved as PENDING (id={memory_id}). "
            f"A user must approve it via PATCH /learnings/{memory_id} "
            f"before it appears in knowledge search results."
        )

    return [
        ToolDef(
            name="search_knowledge",
            description=(
                "Search the internal knowledge base for approved reusable facts. "
                "Returns approved entries across all categories. "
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
                "Propose up to three concise investigation facts per pending entry from any query type, "
                "never a transcript. Prefer service/deployment/pipeline names, successful Coralogix/EKS query patterns, "
                "resource/ownership clues, configuration flags and what they control, code architecture facts and "
                "useful document references. Do not save transient deployment status, metric values, "
                "flag variations or one-time outcomes as unqualified facts. Evidence-backed leads may be proposed "
                "as kind='inference' with exact quotes, scope, explicit uncertainty and missing verification. "
                "A useful method observed in one successful run may be proposed as a pending, scope-limited "
                "candidate; repeated runs are not required. When the investigation materially used successful "
                "tool evidence, prefer a reviewable candidate over omitting the learning. "
                "Add only a few specific graph entities (service, repository, symbol, flag, resource, query pattern) "
                "and cited relationships when they are directly supported by the same fact; they connect related "
                "approved facts for one-hop retrieval and are not separate evidence. Leave them empty when unsure. "
                "Each statement needs exact quotes from successful investigation tool results or an exact "
                "user-authored prompt/follow-up. User-authored claims must be labeled as user-reported inferences "
                "until human approval. No unsupported speculation or inferred root causes. "
                "The factual-support check must pass; approval is still required through PATCH /learnings/<id>."
            ),
            func=save_learning,
            args_schema=SaveLearningInput,
            agent_roles=_SERVICE_AGENT_ROLES,
        ),
    ]
