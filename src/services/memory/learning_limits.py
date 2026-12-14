"""Bound durable facts and identify exact repeats without a model call."""

import hashlib
import json

from src.agents.tools.learning_facts import LearningFact, fact_metadata, facts_content

MAX_LEARNING_BYTES = 12 * 1024


class ExistingLearning(ValueError):
    def __init__(self, memory_id, status):
        self.memory_id, self.status = str(memory_id), status or "unknown"
        super().__init__(existing_learning_message(self.memory_id, self.status))


def existing_learning_message(memory_id, status):
    return (
        f"Learning already exists (id={memory_id}, status={status}); no new "
        "record saved and its review status is unchanged."
    )


def fingerprint(facts, db_key, category: str | None = "knowledge"):
    canonical = []
    for fact in facts:
        citations = [
            json.dumps(item, sort_keys=True, ensure_ascii=False)
            for item in fact["evidence"]
        ]
        canonical.append(
            json.dumps(
                {
                    "kind": fact.get("kind", "observation"),
                    "statement": fact["statement"],
                    "evidence": sorted(citations),
                },
                sort_keys=True,
            )
        )
    data = {"scope": db_key, "facts": sorted(canonical)}
    if category is not None:
        data["category"] = category
    payload = json.dumps(data, ensure_ascii=False)
    return hashlib.sha256(payload.encode()).hexdigest()


def prepare_learning(title, facts, when_to_use, db_key, category):
    if str(category).strip().casefold() == "tool_usage":
        raise ValueError("This learning category is no longer available.")
    if not isinstance(title, str) or not 1 <= len(title.strip()) <= 160:
        raise ValueError("Learning title must contain 1-160 characters")
    if not isinstance(when_to_use, str) or len(when_to_use) > 300:
        raise ValueError("Learning reuse hint must contain at most 300 characters")
    if not facts:
        raise ValueError(
            "Free-form learnings are disabled; investigation-backed facts and provenance are required"
        )
    if not 1 <= len(facts) <= 3:
        raise ValueError(
            "Store 1-3 concise facts per learning, not an investigation transcript"
        )
    for fact in facts:
        LearningFact.model_validate(fact)
    metadata = {"status": "pending", "when_to_use": when_to_use, **fact_metadata(facts)}
    metadata["fingerprint"] = fingerprint(facts, db_key, category)
    content = (
        "Observed at: "
        + metadata["observed_at"]
        + "\n"
        + facts_content(facts, include_quotes=False)
    )
    payload = {
        "title": title,
        "content": content,
        "metadata": metadata,
        "scope": db_key,
        "category": category,
    }
    if len(json.dumps(payload, ensure_ascii=False).encode()) > MAX_LEARNING_BYTES:
        raise ValueError(
            "Learning exceeds 12 KiB; use fewer facts and focused source excerpts/context. Evidence is not truncated."
        )
    return content, metadata
