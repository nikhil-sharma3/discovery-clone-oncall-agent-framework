from __future__ import annotations

import logging
from typing import Any

from pydantic import BaseModel, Field

from src.agents.tools.knowledge_search import search_agentic, search_vector
from src.agents.tools.learning_facts import (
    LearningFact,
    facts_content,
    framework_auto_approval_blocker,
    grounded_facts,
    has_independent_source_evidence,
)
from src.agents.tools.learning_quality import evaluate_learning_assessment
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
    "discovery_binders",
    "binder_runtime",
]


class SearchKnowledgeInput(BaseModel):
    queries: list[str] = Field(
        description="List of 2-4 varied search queries based on the service, symptom, and diagnostic question."
    )
    limit: int = Field(
        default=10, description="Maximum number of relevant results to return"
    )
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


class RefineLearningInput(BaseModel):
    memory_id: str = Field(
        min_length=1,
        max_length=64,
        description="ID of the related approved learning returned by search_knowledge",
    )
    title: str = Field(min_length=1, max_length=160)
    when_to_use: str = Field(default="", max_length=300)
    facts: list[LearningFact] = Field(min_length=1, max_length=3)


def _save_pending_correction(
    memory_db: Any,
    memory_id: str,
    title: str,
    category: str,
    when_to_use: str,
    facts: list[dict],
    reason: str,
) -> str:
    try:
        duplicate = memory_db.find_learning_duplicate(facts, KNOWLEDGE_DB_KEY, category)
        if duplicate:
            return existing_learning_message(
                duplicate["memory_id"], duplicate["status"]
            )
        pending_id = memory_db.save_learning(
            title=title,
            content=facts_content(facts),
            category=category,
            db_key=KNOWLEDGE_DB_KEY,
            when_to_use=when_to_use,
            facts=facts,
            correction_of=memory_id,
        )
        return (
            f"Learning saved as pending correction candidate (id={pending_id}) for "
            f"approved learning {memory_id}; {reason}. The approved learning remains unchanged."
        )
    except ExistingLearning as existing:
        return existing_learning_message(existing.memory_id, existing.status)
    except Exception as exc:
        return f"Correction candidate was not saved: {repository_diagnostic(str(exc), max_chars=500)}"


def create_knowledge_tools(  # noqa: C901
    memory_db: Any,
    llm: Any = None,
    mode: str = "hybrid",
    *,
    picker_model_id: str,
) -> list[ToolDef]:
    if memory_db is None:
        return []

    def search_knowledge(
        queries: list[str],
        limit: int = 10,
        db_key: str = "",
    ) -> str:
        if not memory_db:
            return "Error: memory DB not available"
        resolved_db_key = (db_key or "").strip() or None
        if mode in {"agentic", "hybrid"}:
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

    def save_learning(
        title: str,
        facts: list[dict],
        when_to_use: str = "",
    ) -> str:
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
                verified_facts, KNOWLEDGE_DB_KEY, "knowledge"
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
        assessment, reason = evaluate_learning_assessment(
            llm,
            title,
            content,
            when_to_use,
            model_id=picker_model_id,
            category="knowledge",
        )
        if assessment == "reject":
            logger.info(
                "[save_learning] rejected: title=%r reason=%s",
                (title or "")[:80],
                reason,
            )
            return (
                f"Learning rejected by quality judge: {reason}. "
                "Save durable investigation clues established by source evidence, such as service and pipeline "
                "names, working query patterns, code architecture facts, or important document references. "
                "Do not save transient runtime outcomes, unresolved conclusions, transcripts, assumptions, or "
                "hedge-only claims."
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
        blocker = framework_auto_approval_blocker(verified_facts)
        if assessment != "verified":
            blocker = f"evidence review is inconclusive: {reason}"
        if blocker is None:
            try:
                auto_approved = memory_db.update_learning_status(
                    memory_id, "approved", approval_source="framework"
                )
                if auto_approved:
                    return (
                        f"Learning saved and approved by framework evidence review (id={memory_id}). "
                        "It is now available to approved knowledge search."
                    )
                blocker = "framework could not mark the learning approved"
            except Exception as exc:
                logger.warning(
                    "[save_learning] evidence-backed auto-approval failed for %s: %s",
                    memory_id,
                    repository_diagnostic(str(exc), max_chars=500),
                )
                blocker = "framework approval could not be persisted"
        return (
            f"Learning saved as PENDING (id={memory_id}); {blocker}. "
            f"It needs review via PATCH /learnings/{memory_id} before appearing in knowledge search results."
        )

    def refine_learning(
        memory_id: str,
        title: str,
        facts: list[dict],
        when_to_use: str = "",
    ) -> str:
        context = current_request_context.get(None)
        if not context or not context.request_state.get("_learning_review"):
            return "Approved learnings can only be refined by the investigation learning review."
        try:
            existing = memory_db.get_learning_for_refinement(memory_id)
            if not existing or existing.get("status") != "approved":
                return "The referenced approved learning was not found; save this as a new learning instead."
            verified_facts = grounded_facts(facts)
            if not has_independent_source_evidence(verified_facts):
                return "Existing learning unchanged: no source-backed correction to propose."
            blocker = framework_auto_approval_blocker(verified_facts)
            if blocker:
                return _save_pending_correction(
                    memory_db,
                    memory_id,
                    title,
                    existing.get("category", "knowledge"),
                    when_to_use,
                    verified_facts,
                    blocker,
                )
            assessment, reason = evaluate_learning_assessment(
                llm,
                title,
                facts_content(verified_facts),
                when_to_use,
                model_id=picker_model_id,
                category=existing.get("category", "knowledge"),
                comparison_learning={
                    "title": existing.get("title", ""),
                    "when_to_use": existing.get("when_to_use", ""),
                    "content": existing.get("content", ""),
                },
            )
            if assessment == "pending":
                return _save_pending_correction(
                    memory_db,
                    memory_id,
                    title,
                    existing.get("category", "knowledge"),
                    when_to_use,
                    verified_facts,
                    reason,
                )
            if assessment == "reject":
                return (
                    "Existing learning unchanged: the proposed correction was rejected "
                    f"({reason})."
                )
            refined = memory_db.replace_approved_learning(
                memory_id=memory_id,
                title=title,
                category=existing.get("category", "knowledge"),
                when_to_use=when_to_use,
                facts=verified_facts,
                reason=reason,
            )
            if not refined:
                return "Existing learning changed or is no longer approved; save a pending candidate instead."
            return f"Verified learning refined in place (id={memory_id}); no prior version was retained."
        except (ExistingLearning, ValueError) as error:
            return f"Learning refinement left unchanged: {error}"
        except Exception as exc:
            logger.warning(
                "[refine_learning] update failed for %s: %s",
                memory_id,
                repository_diagnostic(str(exc), max_chars=500),
            )
            return "Learning refinement could not be saved; the approved learning remains unchanged."

    return [
        ToolDef(
            name="search_knowledge",
            description=(
                "Search approved domain, architecture, configuration, and operational facts. "
                "Retrieval broadly blends embedding similarity and exact keyword matches, then uses "
                "an LLM to rank semantic relevance. Use "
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
                "Propose up to three concise domain, architecture, configuration, or deployment facts per pending entry. "
                "never a transcript. Prefer service/deployment/pipeline names, successful Coralogix/EKS query patterns, "
                "resource/ownership clues, configuration flags and what they control, code architecture facts and "
                "useful document references. Do not save transient deployment status, metric values, "
                "flag variations or one-time outcomes as unqualified facts. Evidence-backed leads may be proposed "
                "as kind='inference' with exact quotes, scope, explicit uncertainty and missing verification. "
                "Add only a few specific graph entities (service, repository, symbol, flag, resource, query pattern) "
                "and cited relationships when they are directly supported by the same fact; they connect related "
                "approved facts for one-hop retrieval and are not separate evidence. Leave them empty when unsure. "
                "Each statement needs exact quotes from successful investigation source results or an exact "
                "user-authored prompt/follow-up. User-authored "
                "claims must be labeled as user-reported inferences "
                "until independent source evidence corroborates them. User statements alone never count as verification. "
                "No unsupported speculation or inferred root causes. Source-backed claims are assessed for "
                "evidence strength: independently verified hypotheses may be auto-approved, while uncertain or "
                "untestable claims remain pending for human review."
            ),
            func=save_learning,
            args_schema=SaveLearningInput,
            agent_roles=_SERVICE_AGENT_ROLES,
        ),
        ToolDef(
            name="refine_learning",
            description=(
                "Correct an existing approved learning in place when current investigation source evidence "
                "establishes that it is wrong, incomplete, or outdated. Search for its memory_id first. "
                "The framework checks the cited evidence; uncertain corrections leave the existing learning unchanged. "
                "Available only during background investigation learning review."
            ),
            func=refine_learning,
            args_schema=RefineLearningInput,
            agent_roles=_SERVICE_AGENT_ROLES,
        ),
    ]
