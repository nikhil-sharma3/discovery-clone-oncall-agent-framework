"""CRUD and semantic retrieval for agent learnings."""

import logging
import re
import threading
import time
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from typing import Any, cast

from sqlalchemy import delete, func, literal_column, or_, select

from src.agents.tools.learning_facts import (
    facts_content,
    framework_auto_approval_blocker,
    has_independent_source_evidence,
)
from src.db.models import AgentMemory
from src.services.memory.learning_limits import (
    ExistingLearning,
    fingerprint,
    prepare_learning,
)
from src.services.memory.postgres_memory_base import PostgresMemoryRepository
from src.settings import setting

logger = logging.getLogger(__name__)

KNOWLEDGE_DB_KEY = "agent"
_VALID_STATUSES = frozenset({"approved", "rejected"})
MAX_REFINEMENT_TURNS = 12


def _proposal_has_source_evidence(proposal: dict[str, Any]) -> bool:
    metadata = proposal.get("metadata")
    return bool(
        isinstance(metadata, dict)
        and metadata.get("evidence_checked") is True
        and has_independent_source_evidence(metadata.get("facts"))
    )


def _has_live_prefill_claim(metadata: dict[str, Any], stale_before: datetime) -> bool:
    if metadata.get("status") != "pending":
        return False
    prefill = metadata.get("historical_prefill") or {}
    if not isinstance(prefill, dict) or prefill.get("status") != "processing":
        return False
    try:
        updated_at = datetime.fromisoformat(prefill.get("updated_at", ""))
        if updated_at.tzinfo is None:
            updated_at = updated_at.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        updated_at = stale_before
    return updated_at >= stale_before


def _refinement_proposals(
    refinement: dict[str, Any],
) -> tuple[list[dict], str | None, dict | None]:
    proposals = [
        item
        for item in refinement.get("proposals", [])
        if isinstance(item, dict)
        and isinstance(item.get("id"), str)
        and isinstance(item.get("proposal"), dict)
        and _proposal_has_source_evidence(item["proposal"])
    ]
    if (
        not proposals
        and isinstance(refinement.get("draft"), dict)
        and _proposal_has_source_evidence(refinement["draft"])
    ):
        revision = int(
            refinement.get("draft_revision") or refinement.get("revision", 0)
        )
        proposals = [
            {
                "id": f"r{revision}",
                "revision": revision,
                "created_at": refinement.get("updated_at", ""),
                "proposal": refinement["draft"],
            }
        ]
    selected_id = refinement.get("selected_proposal_id")
    selected = next((item for item in proposals if item["id"] == selected_id), None)
    if selected is None and proposals:
        selected = proposals[-1]
        selected_id = selected["id"]
    return proposals, selected_id, selected


def _retain_source_backed_proposals(refinement: dict[str, Any]) -> list[dict]:
    proposals, _, _ = _refinement_proposals(refinement)
    proposals = proposals[-MAX_REFINEMENT_TURNS:]
    refinement["proposals"] = proposals
    if proposals:
        selected = proposals[-1]
        refinement.update(
            {
                "selected_proposal_id": selected["id"],
                "draft": selected["proposal"],
                "draft_revision": selected["revision"],
            }
        )
    else:
        for key in (
            "selected_proposal_id",
            "draft",
            "draft_revision",
            "applied_proposal_id",
        ):
            refinement.pop(key, None)
    return proposals


class LearningRevisionConflict(ValueError):
    """Another reviewer update changed this learning during refinement."""


def _approved_title(title: str) -> str:
    cleaned = re.sub(
        r"\b(?:possible|potential|unverified|inference)\b",
        "",
        title,
        flags=re.IGNORECASE,
    )
    cleaned = re.sub(r"\s*[([{]\s*[)\]}]", " ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" \t\r\n-–—:;,.()[]{}")
    return cleaned or title


def _learning_embedding_text(title: str, when_to_use: str, facts: list[dict]) -> str:
    return "\n".join(
        text
        for text in [
            title,
            when_to_use,
            *(str(fact.get("statement") or "") for fact in facts),
        ]
        if text
    )


_MAX_EMBED_FACETS = 6
_MAX_LEXICAL_TERMS = 512
_MAX_ENTITY_PROBES = 24
_SEARCH_CACHE_TTL_SECONDS = 15.0
_SEARCH_CACHE_MAX_ENTRIES = 128

_SEARCH_STOP_WORDS = frozenset(
    {
        "a",
        "about",
        "above",
        "after",
        "again",
        "all",
        "also",
        "am",
        "an",
        "and",
        "any",
        "are",
        "as",
        "at",
        "be",
        "because",
        "been",
        "before",
        "being",
        "below",
        "between",
        "both",
        "but",
        "by",
        "can",
        "could",
        "did",
        "do",
        "does",
        "doing",
        "down",
        "during",
        "each",
        "few",
        "for",
        "from",
        "further",
        "had",
        "has",
        "have",
        "having",
        "he",
        "her",
        "here",
        "hers",
        "herself",
        "him",
        "himself",
        "his",
        "how",
        "i",
        "if",
        "in",
        "into",
        "is",
        "it",
        "its",
        "itself",
        "me",
        "more",
        "most",
        "my",
        "myself",
        "no",
        "nor",
        "not",
        "of",
        "off",
        "on",
        "once",
        "only",
        "or",
        "other",
        "our",
        "ours",
        "ourselves",
        "out",
        "over",
        "own",
        "please",
        "same",
        "she",
        "should",
        "so",
        "some",
        "such",
        "than",
        "that",
        "the",
        "their",
        "theirs",
        "them",
        "themselves",
        "then",
        "there",
        "these",
        "they",
        "this",
        "those",
        "through",
        "to",
        "too",
        "under",
        "until",
        "up",
        "user",
        "assistant",
        "very",
        "was",
        "we",
        "were",
        "what",
        "when",
        "where",
        "which",
        "while",
        "who",
        "whom",
        "why",
        "will",
        "with",
        "would",
        "you",
        "your",
        "yours",
        "yourself",
    }
)

_SLACK_STYLE_PREFIX_RE = re.compile(
    r"^\s*Write a clear Slack reply in plain, direct language\..*?Use Slack mrkdwn, not tables\.\s*",
    re.DOTALL,
)
_TIME_PREFIX_RE = re.compile(
    r"^\s*Current time:\s*\S+\.\s*Use this as the reference for relative time calculations.*?current evidence\.\s*",
    re.DOTALL,
)
_THREAD_INTRO_RE = re.compile(
    r"^\s*You are continuing a thread conversation\..*?Recheck source references for missing details\.\s*",
    re.DOTALL,
)
_SYNTHESIS_PREFIX_RE = re.compile(
    r"^\s*core:\s*Synthesize the evidence and resolve material gaps for:\s*",
    re.IGNORECASE,
)
_TURN_SPLIT_RE = re.compile(r"\n?(?=\[(?:user|assistant)(?::[^\]]+)?\]:)")
_SPEAKER_TAG_RE = re.compile(r"\[(?:user|assistant)(?::([^\]]+))?\]:")
_MENTION_OR_URL_RE = re.compile(
    r"<@[A-Z0-9]+>|<https?://([^|>]+)(?:\|([^>]+))?>|https?://\S+"
)
_JIRA_KEY_RE = re.compile(r"\b[A-Z]{2,10}-\d+\b")


def _clean_urls_and_mentions(text: str) -> str:
    def _repl(match: re.Match[str]) -> str:
        raw_url, label = match.group(1), match.group(2)
        keys = _JIRA_KEY_RE.findall(raw_url or "")
        parts = [*keys, label or ""]
        joined = " ".join(part.strip() for part in parts if part and part.strip())
        return f" {joined} " if joined else " "

    cleaned = _MENTION_OR_URL_RE.sub(_repl, text)
    return _SPEAKER_TAG_RE.sub(
        lambda m: f" {m.group(1)}: " if m.group(1) else " ", cleaned
    )


def _extract_search_facets(query: str) -> tuple[str, list[str]]:
    """Strip synthetic boilerplate and return (full_clean_text, undiluted_embedding_facets).

    Keeping each thread turn as its own embedding facet prevents multi-topic threads
    (e.g. layout-service + rule-generator + auth-gateway) from averaging out specific
    service signals, while preserving every single message and remark.
    """
    text = str(query or "").strip()
    if not text:
        return "", []
    role_prefix = ""
    role_match = re.match(r"^([a-z][a-z0-9 _-]{1,30}):\s+", text)
    if role_match and role_match.group(1).lower() != "current time":
        role_prefix = role_match.group(1).strip()
        text = text[role_match.end() :]

    text = _SYNTHESIS_PREFIX_RE.sub("", text)
    text = _SLACK_STYLE_PREFIX_RE.sub("", text)
    text = _TIME_PREFIX_RE.sub("", text)
    text = _THREAD_INTRO_RE.sub("", text)

    facets: list[str] = []
    seen_facets: set[str] = set()

    def add_facet(raw_piece: str) -> None:
        cleaned = re.sub(r"\s+", " ", _clean_urls_and_mentions(raw_piece)).strip()
        if not cleaned:
            return
        if (
            role_prefix
            and role_prefix.lower() != "core"
            and not cleaned.lower().startswith(f"{role_prefix.lower()}:")
        ):
            facet_text = f"{role_prefix}: {cleaned}"
        else:
            facet_text = cleaned
        key = facet_text.casefold()
        if key not in seen_facets:
            seen_facets.add(key)
            facets.append(facet_text[:2000])

    prior, marker, current = text.rpartition("## Current question")
    if marker and current.strip():
        add_facet(current)
        prior_parts = re.split(
            r"## Prior thread \(reference only\)\s*", prior, maxsplit=1
        )
        prior_section = prior_parts[1] if len(prior_parts) == 2 else prior
        prior_section, _, _ = prior_section.partition("[latest investigation findings")
        turns = [
            turn.strip() for turn in _TURN_SPLIT_RE.split(prior_section) if turn.strip()
        ]
        # Newest turns get dedicated facets first; any older overflow turns are merged
        # into the final facet so zero messages are ever lost.
        recent_turns = list(reversed(turns))
        dedicated_limit = max(1, _MAX_EMBED_FACETS - 2)
        for turn in recent_turns[:dedicated_limit]:
            add_facet(turn)
        overflow = recent_turns[dedicated_limit:]
        if overflow:
            add_facet(" | ".join(reversed(overflow)))
        full_clean = re.sub(
            r"\s+",
            " ",
            f"{_clean_urls_and_mentions(current)} | {_clean_urls_and_mentions(prior_section)}",
        ).strip()
    else:
        body, _, _ = text.partition("[latest investigation findings")
        add_facet(body)
        full_clean = re.sub(r"\s+", " ", _clean_urls_and_mentions(body)).strip()

    if role_prefix and role_prefix.lower() != "core":
        full_clean = f"{role_prefix}: {full_clean}"
    return full_clean, facets[:_MAX_EMBED_FACETS]


def _extract_lexical_and_entity_terms(
    full_text: str, max_terms: int = _MAX_LEXICAL_TERMS
) -> tuple[list[str], list[str]]:
    """Extract all unique non-stopword tokens (plus compound parts) and high-signal identifiers."""
    raw_tokens = re.findall(r"[\w.-]+", full_text, flags=re.UNICODE)
    identifiers: list[str] = []
    words: list[str] = []
    seen: set[str] = set()

    def add_token(tok: str, is_ident: bool) -> None:
        cleaned = tok.strip("._-")
        lowered = cleaned.casefold()
        if len(cleaned) < 2 or lowered in _SEARCH_STOP_WORDS or lowered in seen:
            return
        seen.add(lowered)
        if is_ident:
            identifiers.append(cleaned)
        else:
            words.append(cleaned)

    for token in raw_tokens:
        cleaned = token.strip("._-")
        if len(cleaned) < 2:
            continue
        has_sep = any(sep in cleaned for sep in ("-", "_", "."))
        has_digit = any(ch.isdigit() for ch in cleaned)
        is_acronym = cleaned.isalpha() and cleaned.isupper()
        add_token(cleaned, is_ident=(has_sep or has_digit or is_acronym))
        if has_sep:
            for part in re.split(r"[-_./]+", cleaned):
                if len(part) >= 3:
                    add_token(part, is_ident=any(ch.isdigit() for ch in part))

    all_terms = (identifiers + words)[:max_terms]
    return all_terms, identifiers[:_MAX_ENTITY_PROBES]


def _build_balanced_tsquery(text_config: Any, terms: list[str]) -> Any:
    """Combine ``plainto_tsquery`` clauses in a balanced binary tree (O(log N) AST depth)."""
    nodes = [func.plainto_tsquery(text_config, term) for term in terms]
    if not nodes:
        return func.plainto_tsquery(text_config, "")
    while len(nodes) > 1:
        next_level = []
        for idx in range(0, len(nodes), 2):
            if idx + 1 < len(nodes):
                next_level.append(nodes[idx].op("||")(nodes[idx + 1]))
            else:
                next_level.append(nodes[idx])
        nodes = next_level
    return nodes[0]


class LearningRepository(PostgresMemoryRepository):
    """Manage pending, approved, and rejected agent learnings."""

    def _search_cache_state(
        self,
    ) -> tuple[OrderedDict[tuple, tuple[float, list[dict[str, Any]]]], threading.Lock]:
        cache = getattr(self, "_knowledge_search_cache", None)
        lock = getattr(self, "_knowledge_search_cache_lock", None)
        if cache is None or lock is None:
            cache = OrderedDict()
            lock = threading.Lock()
            self._knowledge_search_cache = cache
            self._knowledge_search_cache_lock = lock
        return cache, lock

    def _invalidate_search_cache(self) -> None:
        cache, lock = self._search_cache_state()
        with lock:
            cache.clear()

    @staticmethod
    def _existing(session, facts, db_key, category="knowledge", exclude_memory_id=None):
        fingerprints = [fingerprint(facts, db_key, category)]
        if category != "tool_usage":
            fingerprints.append(fingerprint(facts, db_key, None))
        filters = [
            AgentMemory.memory_type == "knowledge",
            AgentMemory.database_key == db_key,
            AgentMemory.metadata_json["fingerprint"].astext.in_(fingerprints),
        ]
        if exclude_memory_id is not None:
            filters.append(AgentMemory.memory_id != exclude_memory_id)
        row = session.execute(
            select(
                AgentMemory.memory_id,
                AgentMemory.metadata_json["status"].astext.label("status"),
            )
            .where(*filters)
            .limit(1)
        ).first()
        return {"memory_id": str(row.memory_id), "status": row.status} if row else None

    def find_learning_duplicate(self, facts, db_key, category="knowledge"):
        with self._session() as session:
            return self._existing(session, facts, db_key, category)

    def replace_approved_learning(
        self,
        *,
        memory_id: str,
        title: str,
        category: str,
        when_to_use: str,
        facts: list[dict],
        reason: str,
    ) -> bool:
        """Replace an approved learning in place after source-backed verification."""
        with self._transaction() as session:
            record = session.execute(
                select(AgentMemory)
                .where(
                    AgentMemory.memory_id == memory_id,
                    AgentMemory.memory_type == "knowledge",
                )
                .with_for_update()
            ).scalar_one_or_none()
            if record is None:
                return False
            current_metadata = dict(
                cast(dict[str, Any] | None, record.metadata_json) or {}
            )
            if current_metadata.get("status") != "approved":
                return False
            lock_key = int.from_bytes(
                bytes.fromhex(fingerprint([], record.database_key))[:8], signed=True
            )
            session.execute(select(func.pg_advisory_xact_lock(lock_key)))
            _content, metadata = prepare_learning(
                title, facts, when_to_use, record.database_key, category
            )
            duplicate = self._existing(
                session,
                facts,
                record.database_key,
                category,
                exclude_memory_id=record.memory_id,
            )
            if duplicate:
                raise ExistingLearning(duplicate["memory_id"], duplicate["status"])
            for fact in metadata["facts"]:
                if fact.get("kind") == "inference":
                    fact["proposed_kind"] = "inference"
                    fact["kind"] = "observation"
                for citation in fact.get("evidence", []):
                    if citation.get("location") == "user_query":
                        source = dict(citation.get("source") or {})
                        source["status"] = "corroborated_by_framework_evidence"
                        citation["source"] = source
            metadata.update(
                {
                    "status": "approved",
                    "approval_source": "framework_refinement",
                    "approved_at": current_metadata.get("approved_at")
                    or datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    "framework_refined_at": datetime.now(timezone.utc).isoformat(
                        timespec="seconds"
                    ),
                    "framework_refinement_count": int(
                        current_metadata.get("framework_refinement_count", 0)
                    )
                    + 1,
                    "framework_refinement_reason": str(reason)[:500],
                }
            )
            resolved_title = _approved_title(title)
            record.question = resolved_title
            record.content = (
                f"Observed at: {metadata.get('observed_at', 'unknown')}\n"
                + facts_content(metadata["facts"], include_quotes=False)
            )
            record.context_type = category
            embed_text = _learning_embedding_text(
                resolved_title, when_to_use, metadata["facts"]
            )
            record.embedding_query = self._embed_one(embed_text)
            record.metadata_json = cast(Any, metadata)
        self._invalidate_search_cache()
        logger.info(
            "[agent_memory_pg] approved learning refined in place: id=%s",
            memory_id,
        )
        return True

    def save_learning(
        self,
        title: str,
        content: str,
        category: str,
        db_key: str,
        when_to_use: str = "",
        facts: list[dict] | None = None,
        correction_of: str | None = None,
    ) -> str:
        if category.strip().casefold() == "tool_usage":
            raise ValueError("This learning category is no longer available.")
        content, metadata = prepare_learning(
            title, facts, when_to_use, db_key, category
        )
        if correction_of:
            metadata["correction_of"] = str(correction_of)
        embed_text = _learning_embedding_text(title, when_to_use, facts or [])
        with self._transaction() as session:
            # Serialize proposals within a scope across pods, before embeddings or writes.
            lock_key = int.from_bytes(
                bytes.fromhex(fingerprint([], db_key))[:8], signed=True
            )
            session.execute(select(func.pg_advisory_xact_lock(lock_key)))
            existing = self._existing(session, facts, db_key, category)
            if existing:
                raise ExistingLearning(existing["memory_id"], existing["status"])
            pending = (
                session.scalar(
                    select(func.count())
                    .select_from(AgentMemory)
                    .where(
                        AgentMemory.memory_type == "knowledge",
                        AgentMemory.database_key == db_key,
                        AgentMemory.metadata_json["status"].astext == "pending",
                    )
                )
                or 0
            )
            cap = max(1, min(int(setting("LEARNING_MAX_PENDING", "500")), 5000))
            if pending >= cap:
                raise ValueError(
                    "Pending learning queue is full; review existing proposals before saving more"
                )
            record = AgentMemory(
                database_key=db_key,
                memory_type="knowledge",
                context_type=category,
                embedding_query=self._embed_one(embed_text),
                question=title,
                content=content,
                metadata_json=metadata,
            )
            session.add(record)
            session.flush()
            memory_id = str(record.memory_id)

        self._invalidate_search_cache()
        logger.info(
            "[agent_memory_pg] saved learning (pending): db=%s, title=%s, id=%s",
            db_key,
            title[:60],
            memory_id,
        )
        return memory_id

    def search_knowledge(  # noqa: C901
        self,
        query: str,
        db_key: str | None,
        limit: int = 5,
        category: str | None = "knowledge",
    ) -> list[dict[str, Any]]:
        limit = self._bounded_limit(limit, maximum=100)
        full_clean, facets = _extract_search_facets(query)
        if not full_clean or not facets:
            return []

        cache, lock = self._search_cache_state()
        cache_key = (" ".join(full_clean.split()), db_key, limit, category)
        now = time.monotonic()
        with lock:
            cached = cache.get(cache_key)
            if cached is not None:
                expires_at, cached_results = cached
                if expires_at > now:
                    cache.move_to_end(cache_key)
                    return [dict(item) for item in cached_results]
                cache.pop(cache_key, None)

        terms, entity_probes = _extract_lexical_and_entity_terms(full_clean)
        candidate_limit = max(limit, 35)
        embeddings = self._embed_many(facets)
        distances = [
            AgentMemory.embedding_query.cosine_distance(emb) for emb in embeddings
        ]
        best_distance = func.least(*distances) if len(distances) > 1 else distances[0]
        similarity = (1 - best_distance).label("similarity")

        # Match schema.sql's expression index exactly; these are fixed SQL literals.
        text_config = literal_column("'simple'")
        searchable_text = func.to_tsvector(
            text_config,
            func.coalesce(AgentMemory.question, literal_column("''"))
            .op("||")(literal_column("' '"))
            .op("||")(func.coalesce(AgentMemory.content, literal_column("''")))
            .op("||")(literal_column("' '"))
            .op("||")(
                func.coalesce(
                    AgentMemory.metadata_json.op("->>")(
                        literal_column("'when_to_use'")
                    ),
                    literal_column("''"),
                )
            ),
        )
        text_query = (
            _build_balanced_tsquery(text_config, terms)
            if terms
            else func.plainto_tsquery(text_config, full_clean[:512])
        )
        text_rank = func.ts_rank_cd(searchable_text, text_query).label("text_rank")

        logger.debug(
            "[hybrid_query] knowledge search: db=%s, facets=%d, terms=%d, limit=%s",
            db_key,
            len(facets),
            len(terms),
            limit,
        )
        common_filters = [
            AgentMemory.memory_type == "knowledge",
            AgentMemory.metadata_json["status"].astext == "approved",
            AgentMemory.metadata_json["evidence_checked"].astext == "true",
        ]
        if category == "knowledge":
            common_filters.append(AgentMemory.context_type != "tool_usage")
        elif category:
            common_filters.append(AgentMemory.context_type == category)
        if db_key:
            common_filters.append(AgentMemory.database_key == db_key)

        base_columns = (
            AgentMemory.memory_id,
            AgentMemory.question,
            AgentMemory.content,
            AgentMemory.context_type,
            AgentMemory.metadata_json["when_to_use"].astext.label("when_to_use"),
            AgentMemory.metadata_json["graph_entities"].label("graph_entities"),
        )

        with self._session() as session:
            semantic_rows = session.execute(
                select(*base_columns, similarity)
                .where(*common_filters)
                .order_by(best_distance)
                .limit(candidate_limit)
            ).all()

            lexical_rows = (
                session.execute(
                    select(*base_columns, text_rank)
                    .where(*common_filters, searchable_text.op("@@")(text_query))
                    .order_by(text_rank.desc())
                    .limit(candidate_limit)
                ).all()
                if terms
                else []
            )

            entity_rows = []
            if entity_probes:
                entity_clauses = []
                for probe in entity_probes:
                    escaped = (
                        probe.replace("\\", "\\\\")
                        .replace("%", "\\%")
                        .replace("_", "\\_")
                    )
                    pattern = f"%{escaped}%"
                    entity_clauses.append(
                        AgentMemory.question.ilike(pattern, escape="\\")
                    )
                    entity_clauses.append(
                        AgentMemory.metadata_json["graph_entities"].astext.ilike(
                            pattern, escape="\\"
                        )
                    )
                entity_rows = session.execute(
                    select(*base_columns, similarity)
                    .where(*common_filters, or_(*entity_clauses))
                    .order_by(best_distance)
                    .limit(candidate_limit)
                ).all()

        ranked: dict[str, dict[str, Any]] = {}
        query_terms_folded = {term.casefold() for term in terms}
        identifier_terms_folded = {term.casefold() for term in entity_probes}

        def add_ranked(rows, rank_key: str) -> None:
            for position, row in enumerate(rows, start=1):
                memory_id = str(row.memory_id)
                entry = ranked.setdefault(
                    memory_id,
                    {
                        "memory_id": memory_id,
                        "title": row.question,
                        "content": row.content,
                        "category": row.context_type,
                        "when_to_use": row.when_to_use or "",
                        "similarity": 0.0,
                        "hybrid_score": 0.0,
                        "match_signals": [],
                        "_graph_entities": row.graph_entities or [],
                    },
                )
                weight = (
                    1.35
                    if rank_key == "similarity"
                    else (1.25 if rank_key == "entity_probe" else 1.0)
                )
                entry["hybrid_score"] += weight / (60 + position)
                if rank_key in {"similarity", "entity_probe"}:
                    entry["similarity"] = max(
                        entry["similarity"], float(row.similarity)
                    )
                    if "embedding" not in entry["match_signals"]:
                        entry["match_signals"].append("embedding")
                if rank_key == "text_rank" and "keyword" not in entry["match_signals"]:
                    entry["match_signals"].append("keyword")
                if (
                    rank_key == "entity_probe"
                    and "entity" not in entry["match_signals"]
                ):
                    entry["match_signals"].append("entity")

        add_ranked(semantic_rows, "similarity")
        add_ranked(lexical_rows, "text_rank")
        add_ranked(entity_rows, "entity_probe")

        for entry in ranked.values():
            entities = entry.pop("_graph_entities", None) or []
            title_and_hint = (
                f"{entry['title'] or ''} {entry['when_to_use'] or ''}".casefold()
            )
            title_hits = sum(1 for term in query_terms_folded if term in title_and_hint)
            title_id_hits = sum(
                1 for ident in identifier_terms_folded if ident in title_and_hint
            )
            if title_hits:
                entry["hybrid_score"] += min(title_hits, 6) * 0.012
            if title_id_hits:
                entry["hybrid_score"] += min(title_id_hits, 4) * 0.03

            entity_hits = 0
            for entity in entities:
                if not isinstance(entity, dict):
                    continue
                name = " ".join(str(entity.get("name") or "").split()).casefold()
                if name and (
                    name in query_terms_folded
                    or any(
                        ident in name
                        for ident in identifier_terms_folded
                        if len(ident) >= 3
                    )
                ):
                    entity_hits += 1
            if entity_hits:
                entry["hybrid_score"] += min(entity_hits, 4) * 0.03
                if "entity" not in entry["match_signals"]:
                    entry["match_signals"].append("entity")

        results = sorted(
            ranked.values(),
            key=lambda item: (item["hybrid_score"], item["similarity"]),
            reverse=True,
        )[:limit]

        with lock:
            cache[cache_key] = (
                time.monotonic() + _SEARCH_CACHE_TTL_SECONDS,
                [dict(item) for item in results],
            )
            cache.move_to_end(cache_key)
            while len(cache) > _SEARCH_CACHE_MAX_ENTRIES:
                cache.popitem(last=False)

        logger.debug(
            "[agent_memory_pg] search_knowledge: found %d approved articles",
            len(results),
        )
        return results

    def search_related_knowledge(
        self,
        memory_ids: list[str],
        db_key: str | None,
        limit: int = 3,
        category: str | None = "knowledge",
    ) -> list[dict[str, Any]]:
        """Expand approved semantic hits by one bounded hop through shared graph entities."""
        limit = self._bounded_limit(limit, maximum=10)
        seed_ids = [str(value) for value in memory_ids[:5]]
        if not seed_ids or limit < 1:
            return []
        filters = [
            AgentMemory.memory_type == "knowledge",
            AgentMemory.metadata_json["status"].astext == "approved",
            AgentMemory.metadata_json["evidence_checked"].astext == "true",
            AgentMemory.memory_id.notin_(seed_ids),
        ]
        if category == "knowledge":
            filters.append(AgentMemory.context_type != "tool_usage")
        elif category:
            filters.append(AgentMemory.context_type == category)
        if db_key:
            filters.append(AgentMemory.database_key == db_key)

        with self._session() as session:
            seeds = (
                session.execute(
                    select(AgentMemory.metadata_json).where(
                        AgentMemory.memory_id.in_(seed_ids),
                        AgentMemory.memory_type == "knowledge",
                        AgentMemory.metadata_json["status"].astext == "approved",
                        AgentMemory.metadata_json["evidence_checked"].astext == "true",
                    )
                )
                .scalars()
                .all()
            )
            entities = {}
            for metadata in seeds:
                for entity in (metadata or {}).get("graph_entities", []):
                    if (
                        isinstance(entity, dict)
                        and entity.get("name")
                        and entity.get("kind")
                    ):
                        key = (
                            str(entity["kind"]),
                            " ".join(str(entity["name"]).split()).casefold(),
                        )
                        entities[key] = {
                            "kind": key[0],
                            "name": str(entity["name"]).strip(),
                            "key": f"{key[0]}:{key[1]}",
                        }
            if not entities:
                return []

            entity_filters = [
                AgentMemory.metadata_json.contains(
                    {"graph_entities": [{"key": entity["key"]}]}
                )
                for entity in list(entities.values())[:24]
            ]
            rows = session.execute(
                select(
                    AgentMemory.memory_id,
                    AgentMemory.question,
                    AgentMemory.content,
                    AgentMemory.context_type,
                    AgentMemory.metadata_json,
                )
                .where(*filters, or_(*entity_filters))
                .order_by(AgentMemory.created_at.desc())
                .limit(min(limit * 3, 30))
            ).all()

        seed_keys = set(entities)
        results = []
        for row in rows:
            matched = [
                entity
                for entity in (row.metadata_json or {}).get("graph_entities", [])
                if isinstance(entity, dict)
                and (
                    str(entity.get("kind", "")),
                    " ".join(str(entity.get("name", "")).split()).casefold(),
                )
                in seed_keys
            ]
            results.append(
                {
                    "memory_id": str(row.memory_id),
                    "title": row.question,
                    "content": row.content,
                    "category": row.context_type,
                    "when_to_use": (row.metadata_json or {}).get("when_to_use", ""),
                    "similarity": 0.0,
                    "graph_entities": matched,
                    "graph_related": True,
                    "graph_match_count": len(matched),
                }
            )
        return sorted(
            results,
            key=lambda item: item["graph_match_count"],
            reverse=True,
        )[:limit]

    def update_learning_status(  # noqa: C901 - validates status and evidence provenance
        self, memory_id: str, status: str, *, approval_source: str = "human"
    ) -> bool:
        if status not in _VALID_STATUSES:
            raise ValueError(
                f"Invalid status: {status}. Must be 'approved' or 'rejected'."
            )

        with self._transaction() as session:
            record = session.execute(
                select(AgentMemory)
                .where(
                    AgentMemory.memory_id == memory_id,
                    AgentMemory.memory_type == "knowledge",
                )
                .with_for_update()
            ).scalar_one_or_none()
            if record is None:
                logger.warning(
                    "[agent_memory_pg] learning not found for status update: id=%s",
                    memory_id,
                )
                return False

            if status == "rejected":
                session.delete(record)
                logger.info(
                    "[agent_memory_pg] rejected learning deleted: id=%s", memory_id
                )
                return True

            metadata = dict(cast(dict[str, Any] | None, record.metadata_json) or {})
            if status == "approved" and not metadata.get("evidence_checked"):
                raise ValueError(
                    "Legacy learning has no checked investigation evidence; repropose it from source facts"
                )
            if status == "approved":
                if approval_source not in {"human", "framework"}:
                    raise ValueError("approval_source must be 'human' or 'framework'")
                facts = [
                    dict(fact)
                    for fact in metadata.get("facts", [])
                    if isinstance(fact, dict)
                ]
                if approval_source == "framework":
                    blocker = framework_auto_approval_blocker(facts)
                    if blocker:
                        raise ValueError(
                            f"Framework cannot auto-approve this learning: {blocker}"
                        )
                for fact in facts:
                    if fact.get("kind") == "inference":
                        fact["proposed_kind"] = "inference"
                        fact["kind"] = "observation"
                    for citation in fact.get("evidence", []):
                        if citation.get("location") == "user_query":
                            source = dict(citation.get("source") or {})
                            source["status"] = (
                                "corroborated_by_framework_evidence"
                                if approval_source == "framework"
                                else "accepted_by_human_review"
                            )
                            citation["source"] = source
                metadata["facts"] = facts
                metadata["approval_source"] = approval_source
                metadata["approved_at"] = datetime.now(timezone.utc).isoformat(
                    timespec="seconds"
                )
                resolved_title = _approved_title(record.question or "")
                record.question = resolved_title
                record.content = (
                    f"Observed at: {metadata.get('observed_at', 'unknown')}\n"
                    + facts_content(facts, include_quotes=False)
                )
                when_to_use = str(metadata.get("when_to_use") or "")
                embed_text = _learning_embedding_text(
                    resolved_title, when_to_use, facts
                )
                record.embedding_query = self._embed_one(embed_text)
            metadata["status"] = status
            record.metadata_json = cast(Any, metadata)

        self._invalidate_search_cache()
        logger.info(
            "[agent_memory_pg] learning status updated: id=%s, status=%s",
            memory_id,
            status,
        )
        return True

    def get_learning_for_refinement(self, memory_id: str) -> dict[str, Any] | None:
        with self._session() as session:
            record = session.execute(
                select(AgentMemory).where(
                    AgentMemory.memory_id == memory_id,
                    AgentMemory.memory_type == "knowledge",
                )
            ).scalar_one_or_none()
            if record is None:
                return None
            metadata = cast(dict[str, Any] | None, record.metadata_json) or {}
            refinement = metadata.get("refinement") or {}
            proposals, selected_id, selected = _refinement_proposals(refinement)
            return {
                "memory_id": str(record.memory_id),
                "title": record.question or "",
                "content": record.content or "",
                "category": record.context_type or "general",
                "db_key": record.database_key,
                "status": metadata.get("status", "unknown"),
                "when_to_use": metadata.get("when_to_use", ""),
                "provenance": metadata,
                "refinement": {
                    "revision": int(refinement.get("revision", 0)),
                    "messages": refinement.get("messages", []),
                    "draft": selected.get("proposal") if selected else None,
                    "draft_revision": selected.get("revision") if selected else None,
                    "proposals": proposals,
                    "selected_proposal_id": selected_id,
                    "applied_proposal_id": refinement.get("applied_proposal_id"),
                },
            }

    def claim_historical_learning_prefill(
        self, memory_id: str, *, revision: int, job_id: str
    ) -> bool:
        """Claim one pending learning for a historical verification job."""
        with self._transaction() as session:
            record = session.execute(
                select(AgentMemory)
                .where(
                    AgentMemory.memory_id == memory_id,
                    AgentMemory.memory_type == "knowledge",
                )
                .with_for_update()
            ).scalar_one_or_none()
            if record is None:
                return False
            metadata = dict(cast(dict[str, Any] | None, record.metadata_json) or {})
            state = dict(metadata.get("historical_prefill") or {})
            status = state.get("status")
            updated_at = state.get("updated_at")
            stale_before = datetime.now(timezone.utc) - timedelta(minutes=30)
            try:
                stale = (
                    not updated_at or datetime.fromisoformat(updated_at) < stale_before
                )
            except (TypeError, ValueError):
                stale = True
            if status == "complete":
                return False
            attempts = int(state.get("attempts", 0))
            if status == "processing" and state.get("job_id") != job_id:
                if not stale or attempts >= 3:
                    return False
            if status == "failed" and attempts >= 3:
                return False
            state.update(
                {
                    "status": "processing",
                    "revision": int(revision),
                    "job_id": job_id,
                    "attempts": attempts + 1,
                    "updated_at": datetime.now(timezone.utc).isoformat(
                        timespec="seconds"
                    ),
                }
            )
            metadata["historical_prefill"] = state
            record.metadata_json = cast(Any, metadata)
        return True

    def finish_historical_learning_prefill(
        self,
        memory_id: str,
        *,
        revision: int,
        approved: bool,
        error: str | None = None,
    ) -> bool:
        """Record the historical verification outcome without storing chat content."""
        with self._transaction() as session:
            record = session.execute(
                select(AgentMemory)
                .where(
                    AgentMemory.memory_id == memory_id,
                    AgentMemory.memory_type == "knowledge",
                )
                .with_for_update()
            ).scalar_one_or_none()
            if record is None:
                return False
            metadata = dict(cast(dict[str, Any] | None, record.metadata_json) or {})
            state = dict(metadata.get("historical_prefill") or {})
            state.update(
                status="failed" if error else "complete",
                revision=int(revision),
                approved=bool(approved),
                updated_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
            )
            state.pop("job_id", None)
            if error:
                state["error"] = str(error)[:120]
            else:
                state.pop("error", None)
            metadata["historical_prefill"] = state
            record.metadata_json = cast(Any, metadata)
        return True

    def release_historical_learning_prefill_claims(self, job_id: str) -> int:
        """Release pending-learning claims left by a job that paused or restarted."""
        released = 0
        with self._transaction() as session:
            records = (
                session.execute(
                    select(AgentMemory)
                    .where(
                        AgentMemory.memory_type == "knowledge",
                        AgentMemory.database_key == KNOWLEDGE_DB_KEY,
                        AgentMemory.context_type != "tool_usage",
                    )
                    .with_for_update()
                )
                .scalars()
                .all()
            )
            now = datetime.now(timezone.utc).isoformat(timespec="seconds")
            for record in records:
                metadata = dict(cast(dict[str, Any] | None, record.metadata_json) or {})
                state = dict(metadata.get("historical_prefill") or {})
                if state.get("status") != "processing" or state.get("job_id") != job_id:
                    continue
                state.update(status="deferred", updated_at=now)
                state.pop("job_id", None)
                metadata["historical_prefill"] = state
                record.metadata_json = cast(Any, metadata)
                released += 1
        return released

    def clear_learning_refinements_and_requeue_pending(self) -> dict[str, int]:
        """Clear review chats and make every pending domain learning eligible again."""
        now = datetime.now(timezone.utc)
        stale_before = now - timedelta(minutes=30)
        with self._transaction() as session:
            records = (
                session.execute(
                    select(AgentMemory)
                    .where(
                        AgentMemory.memory_type == "knowledge",
                        AgentMemory.database_key == KNOWLEDGE_DB_KEY,
                        AgentMemory.context_type != "tool_usage",
                    )
                    .with_for_update()
                )
                .scalars()
                .all()
            )

            for record in records:
                metadata = cast(dict[str, Any] | None, record.metadata_json) or {}
                if _has_live_prefill_claim(metadata, stale_before):
                    raise ValueError(
                        "Historical prefill is still processing a learning. Wait for it to finish, then retry."
                    )

            refinements_cleared = 0
            pending_requeued = 0
            for record in records:
                metadata = dict(cast(dict[str, Any] | None, record.metadata_json) or {})
                if metadata.pop("refinement", None) is not None:
                    refinements_cleared += 1
                if metadata.get("status") == "pending":
                    metadata.pop("historical_prefill", None)
                    pending_requeued += 1
                record.metadata_json = cast(Any, metadata)

        return {
            "refinements_cleared": refinements_cleared,
            "pending_requeued": pending_requeued,
        }

    def save_learning_refinement_turn(
        self,
        memory_id: str,
        *,
        expected_revision: int,
        user_message: str,
        assistant_message: str,
        proposal: dict[str, Any] | None,
    ) -> int:
        if len(user_message) > 2000 or len(assistant_message) > 4000:
            raise ValueError("Refinement messages exceed the allowed length")
        with self._transaction() as session:
            record = session.execute(
                select(AgentMemory)
                .where(
                    AgentMemory.memory_id == memory_id,
                    AgentMemory.memory_type == "knowledge",
                )
                .with_for_update()
            ).scalar_one_or_none()
            if record is None:
                raise LookupError(f"Learning not found: {memory_id}")
            metadata = dict(cast(dict[str, Any] | None, record.metadata_json) or {})
            if metadata.get("status") not in {"pending", "approved"}:
                raise ValueError("Only pending or approved learnings can be refined")
            refinement = dict(metadata.get("refinement") or {})
            revision = int(refinement.get("revision", 0))
            if revision != expected_revision:
                raise LearningRevisionConflict(
                    "This learning changed in another review. Refresh and try again."
                )
            turn_count = sum(
                1
                for item in refinement.get("messages", [])
                if item.get("role") == "user"
            )
            if turn_count >= MAX_REFINEMENT_TURNS:
                raise ValueError(
                    f"A refinement chat can contain at most {MAX_REFINEMENT_TURNS} turns"
                )
            timestamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
            if proposal is not None and not _proposal_has_source_evidence(proposal):
                proposal = None
            messages = list(refinement.get("messages") or [])
            proposals = _retain_source_backed_proposals(refinement)
            messages.extend(
                [
                    {"role": "user", "content": user_message, "created_at": timestamp},
                    {
                        "role": "assistant",
                        "content": assistant_message,
                        "created_at": timestamp,
                        "proposal_title": proposal.get("title") if proposal else None,
                        "proposal_id": None,
                    },
                ]
            )
            revision += 1
            followup_number = sum(1 for item in messages if item.get("role") == "user")
            proposal_id = f"r{revision}" if proposal is not None else None
            messages[-1]["proposal_id"] = proposal_id
            refinement.update({"revision": revision, "messages": messages})
            if proposal is not None:
                proposals.append(
                    {
                        "id": proposal_id,
                        "revision": revision,
                        "turn": followup_number,
                        "created_at": timestamp,
                        "proposal": proposal,
                    }
                )
                refinement["proposals"] = proposals[-MAX_REFINEMENT_TURNS:]
                refinement["selected_proposal_id"] = proposal_id
                refinement["draft"] = proposal
                refinement["draft_revision"] = revision
            refinement["updated_at"] = timestamp
            metadata["refinement"] = refinement
            prefill = metadata.get("historical_prefill")
            if isinstance(prefill, dict):
                prefill = dict(prefill)
                prefill["status"] = "stale"
                metadata["historical_prefill"] = prefill
            record.metadata_json = cast(Any, metadata)
        return revision

    def apply_learning_refinement(  # noqa: C901 - validates and applies atomic refinement revisions
        self,
        memory_id: str,
        *,
        expected_revision: int,
        proposal_id: str | None = None,
    ) -> dict[str, Any] | None:
        with self._transaction() as session:
            record = session.execute(
                select(AgentMemory)
                .where(
                    AgentMemory.memory_id == memory_id,
                    AgentMemory.memory_type == "knowledge",
                )
                .with_for_update()
            ).scalar_one_or_none()
            if record is None:
                return None
            metadata = dict(cast(dict[str, Any] | None, record.metadata_json) or {})
            original_status = metadata.get("status")
            if original_status not in {"pending", "approved"}:
                raise ValueError(
                    "Only pending or approved learnings can use a refinement"
                )
            refinement = dict(metadata.get("refinement") or {})
            if int(refinement.get("revision", 0)) != expected_revision:
                raise LearningRevisionConflict(
                    "This learning changed in another review. Refresh and try again."
                )
            proposals, selected_id, selected = _refinement_proposals(refinement)
            if proposal_id is not None:
                selected = next(
                    (item for item in proposals if item["id"] == proposal_id), None
                )
                selected_id = proposal_id if selected else None
                if selected is None:
                    raise ValueError("The selected suggested revision no longer exists")
            draft = selected.get("proposal") if selected else None
            if not isinstance(draft, dict):
                raise ValueError("There is no suggested revision to apply")
            draft_metadata = draft.get("metadata")
            if not isinstance(draft_metadata, dict) or not draft_metadata.get(
                "evidence_checked"
            ):
                raise ValueError(
                    "The suggested revision has no validated source evidence"
                )
            if str(draft.get("category") or "").strip().casefold() == "tool_usage":
                raise ValueError("This learning category is no longer available.")
            new_fingerprint = draft_metadata.get("fingerprint")
            if new_fingerprint and new_fingerprint != metadata.get("fingerprint"):
                duplicate = self._existing(
                    session, draft_metadata.get("facts", []), record.database_key
                )
                if duplicate and duplicate["memory_id"] != str(record.memory_id):
                    raise ExistingLearning(duplicate["memory_id"], duplicate["status"])

            timestamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
            refinement.pop("applied_revisions", None)
            refinement["draft"] = draft
            refinement["draft_revision"] = (
                selected.get("revision")
                if selected
                else refinement.get("draft_revision")
            )
            refinement["proposals"] = proposals
            refinement["selected_proposal_id"] = selected_id
            refinement["applied_proposal_id"] = selected_id
            refinement["revision"] = int(refinement.get("revision", 0)) + 1
            refinement["updated_at"] = timestamp
            approved_at = metadata.get("approved_at")
            metadata.update(draft_metadata)
            metadata["status"] = original_status
            if original_status == "approved":
                # The applied learning is the source of truth. Keep only the
                # concurrency counter and timestamp; do not retain old drafts
                # or chat turns as a growing revision history.
                metadata["refinement"] = {
                    "revision": refinement["revision"],
                    "updated_at": timestamp,
                }
            else:
                metadata["refinement"] = refinement
            resolved_title = str(draft["title"])
            record.question = resolved_title
            record.content = str(draft["content"])
            record.context_type = str(draft["category"])
            facts = [
                dict(fact)
                for fact in metadata.get("facts", [])
                if isinstance(fact, dict)
            ]
            if original_status == "approved":
                if not metadata.get("evidence_checked"):
                    raise ValueError(
                        "The suggested revision has no validated source evidence"
                    )
                for fact in facts:
                    if fact.get("kind") == "inference":
                        fact["proposed_kind"] = "inference"
                        fact["kind"] = "observation"
                    for citation in fact.get("evidence", []):
                        if citation.get("location") == "user_query":
                            source = dict(citation.get("source") or {})
                            if source.get("status") != "accepted_by_human_review":
                                raise ValueError(
                                    "The revision adds reviewer-reported information that needs human approval"
                                )
                metadata["facts"] = facts
                metadata["approved_at"] = approved_at
                resolved_title = _approved_title(resolved_title)
                record.question = resolved_title
                record.content = (
                    f"Observed at: {metadata.get('observed_at', 'unknown')}\n"
                    + facts_content(facts, include_quotes=False)
                )
            when_to_use = str(metadata.get("when_to_use") or "")
            record.embedding_query = self._embed_one(
                _learning_embedding_text(resolved_title, when_to_use, facts)
            )
            record.metadata_json = cast(Any, metadata)
            self._invalidate_search_cache()
            return {
                "memory_id": str(record.memory_id),
                "title": record.question,
                "content": record.content,
                "category": record.context_type,
                "when_to_use": when_to_use,
                "status": original_status,
                "provenance": metadata,
                "refinement": {
                    "revision": refinement["revision"],
                    "messages": refinement.get("messages", []),
                    "draft": draft,
                    "draft_revision": refinement["draft_revision"],
                    "proposals": proposals,
                    "selected_proposal_id": selected_id,
                    "applied_proposal_id": selected_id,
                },
            }

    def list_learnings(
        self,
        status: str | None = None,
        db_key: str | None = None,
        limit: int = 50,
        offset: int = 0,
        category: str | None = "knowledge",
    ) -> tuple[list[dict[str, Any]], int]:
        limit = self._bounded_limit(limit, maximum=200)
        offset = max(0, int(offset))
        filters = [AgentMemory.memory_type == "knowledge"]
        if category == "knowledge":
            filters.append(AgentMemory.context_type != "tool_usage")
        elif category:
            filters.append(AgentMemory.context_type == category)
        if status:
            filters.append(AgentMemory.metadata_json["status"].astext == status)
        if status == "approved":
            filters.append(
                AgentMemory.metadata_json["evidence_checked"].astext == "true"
            )
        if db_key:
            filters.append(AgentMemory.database_key == db_key)

        status_column = AgentMemory.metadata_json["status"].astext.label("status")
        when_column = AgentMemory.metadata_json["when_to_use"].astext.label(
            "when_to_use"
        )
        with self._session() as session:
            total = (
                session.scalar(
                    select(func.count()).select_from(AgentMemory).where(*filters)
                )
                or 0
            )
            rows = session.execute(
                select(
                    AgentMemory.memory_id,
                    AgentMemory.question,
                    AgentMemory.content,
                    AgentMemory.context_type,
                    AgentMemory.database_key,
                    status_column,
                    when_column,
                    AgentMemory.created_at,
                    AgentMemory.metadata_json,
                )
                .where(*filters)
                .order_by(AgentMemory.created_at.desc())
                .limit(limit)
                .offset(offset)
            ).all()

        learnings = [
            {
                "memory_id": str(row.memory_id),
                "title": row.question,
                "content": row.content,
                "category": row.context_type,
                "db_key": row.database_key,
                "status": row.status,
                "when_to_use": row.when_to_use or "",
                "created_at": (row.created_at.isoformat() if row.created_at else None),
                "provenance": {
                    key: value
                    for key, value in (row.metadata_json or {}).items()
                    if key not in {"refinement"}
                },
            }
            for row in rows
        ]
        return learnings, total

    def knowledge_graph_snapshot(  # noqa: C901
        self,
        db_key: str | None = None,
        limit: int = 2000,
        max_nodes: int = 250,
        max_edges: int = 500,
    ) -> dict[str, Any]:
        """Return a bounded graph assembled only from approved, evidence-checked learnings."""
        limit = self._bounded_limit(limit, maximum=5000)
        max_nodes = max(1, min(int(max_nodes), 500))
        max_edges = max(1, min(int(max_edges), 1000))
        filters = [
            AgentMemory.memory_type == "knowledge",
            AgentMemory.metadata_json["status"].astext == "approved",
            AgentMemory.metadata_json["evidence_checked"].astext == "true",
            AgentMemory.context_type != "tool_usage",
        ]
        if db_key:
            filters.append(AgentMemory.database_key == db_key)

        with self._session() as session:
            total = (
                session.scalar(
                    select(func.count()).select_from(AgentMemory).where(*filters)
                )
                or 0
            )
            rows = session.execute(
                select(
                    AgentMemory.memory_id,
                    AgentMemory.question,
                    AgentMemory.created_at,
                    AgentMemory.metadata_json,
                )
                .where(*filters)
                .order_by(AgentMemory.created_at.desc())
                .limit(limit)
            ).all()

        nodes: dict[str, dict[str, Any]] = {}
        edges: dict[tuple[str, str, str], dict[str, Any]] = {}

        def add_reference(target: dict[str, Any], reference: dict[str, Any]) -> None:
            current = target["facts"]
            if not any(
                item["memory_id"] == reference["memory_id"]
                and item["statement"] == reference["statement"]
                for item in current
            ):
                target["count"] += 1
                if len(current) < 5:
                    current.append(reference)

        for row in rows:
            metadata = row.metadata_json or {}
            raw_facts = metadata.get("facts", [])
            if not isinstance(raw_facts, list):
                continue
            title = row.question or "(untitled learning)"
            created_at = row.created_at.isoformat() if row.created_at else None
            memory_id = str(row.memory_id)
            learning_key = f"learning:{memory_id}"
            learning_node = nodes.setdefault(
                learning_key,
                {
                    "id": learning_key,
                    "name": title,
                    "kind": "learning",
                    "count": 0,
                    "created_at": created_at,
                    "facts": [],
                },
            )
            for fact in raw_facts:
                if not isinstance(fact, dict):
                    continue
                statement = str(fact.get("statement") or "").strip()
                if not statement:
                    continue
                sources = []
                for citation in fact.get("evidence", []):
                    if not isinstance(citation, dict):
                        continue
                    source = citation.get("source") or {}
                    if not isinstance(source, dict):
                        continue
                    source_ref = {
                        key: source[key]
                        for key in (
                            "owner",
                            "repo",
                            "path",
                            "ref",
                            "resolved_commits",
                            "url",
                            "project",
                            "service",
                            "environment",
                            "cluster_name",
                            "namespace",
                        )
                        if key in source
                    }
                    if source_ref and source_ref not in sources:
                        sources.append(source_ref)
                reference = {
                    "memory_id": memory_id,
                    "title": title,
                    "statement": statement,
                    "created_at": created_at,
                    "sources": sources[:3],
                }
                add_reference(learning_node, reference)
                fact_entities = fact.get("entities", [])
                if not isinstance(fact_entities, list):
                    fact_entities = []
                local_entities = {}
                for entity in fact_entities:
                    if (
                        not isinstance(entity, dict)
                        or not entity.get("name")
                        or not entity.get("kind")
                    ):
                        continue
                    kind = str(entity["kind"])
                    name = " ".join(str(entity["name"]).split())
                    entity_key = f"{kind}:{name.casefold()}"
                    local_name_key = name.casefold()
                    local_entities.setdefault(local_name_key, entity_key)
                    node = nodes.setdefault(
                        entity_key,
                        {
                            "id": entity_key,
                            "name": name,
                            "kind": kind,
                            "count": 0,
                            "facts": [],
                        },
                    )
                    add_reference(node, reference)
                    edge_key = (learning_key, "includes", entity_key)
                    edge = edges.setdefault(
                        edge_key,
                        {
                            "source": learning_key,
                            "target": entity_key,
                            "predicate": "includes",
                            "count": 0,
                            "facts": [],
                        },
                    )
                    add_reference(edge, reference)
                for relation in fact.get("relations", []):
                    if not isinstance(relation, dict):
                        continue
                    subject_name = str(relation.get("subject") or "").strip().casefold()
                    object_name = str(relation.get("object") or "").strip().casefold()
                    predicate = str(relation.get("predicate") or "").strip()
                    subject, object_ = (
                        local_entities.get(subject_name),
                        local_entities.get(object_name),
                    )
                    if not subject or not object_ or not predicate:
                        continue
                    edge_key = (subject, predicate, object_)
                    edge = edges.setdefault(
                        edge_key,
                        {
                            "source": subject,
                            "target": object_,
                            "predicate": predicate,
                            "count": 0,
                            "facts": [],
                        },
                    )
                    add_reference(edge, reference)

        learning_nodes = sorted(
            (item for item in nodes.values() if item["kind"] == "learning"),
            key=lambda item: item.get("created_at") or "",
            reverse=True,
        )
        other_nodes = sorted(
            (item for item in nodes.values() if item["kind"] != "learning"),
            key=lambda item: (-item["count"], item["name"].casefold()),
        )
        learning_quota = min(len(learning_nodes), max(1, max_nodes // 3))
        selected_nodes = learning_nodes[:learning_quota]
        selected_nodes.extend(other_nodes[: max_nodes - len(selected_nodes)])
        if len(selected_nodes) < max_nodes:
            selected_nodes.extend(
                learning_nodes[
                    learning_quota : learning_quota + max_nodes - len(selected_nodes)
                ]
            )
        selected_node_ids = {node["id"] for node in selected_nodes}
        ranked_edges = sorted(
            edges.values(), key=lambda item: (-item["count"], item["predicate"])
        )
        selected_edges = [
            edge
            for edge in ranked_edges
            if edge["source"] in selected_node_ids
            and edge["target"] in selected_node_ids
        ][:max_edges]
        return {
            "approved_learnings": int(total),
            "scanned_learnings": len(rows),
            "truncated": int(total) > len(rows)
            or len(nodes) > len(selected_nodes)
            or len(ranked_edges) > len(selected_edges),
            "nodes": selected_nodes,
            "edges": selected_edges,
        }

    def delete_learning(self, memory_id: str) -> bool:
        with self._transaction() as session:
            result = session.execute(
                delete(AgentMemory).where(
                    AgentMemory.memory_id == memory_id,
                    AgentMemory.memory_type == "knowledge",
                )
            )
            deleted = getattr(result, "rowcount", 0) > 0

        self._invalidate_search_cache()
        if deleted:
            logger.info("[agent_memory_pg] deleted learning: id=%s", memory_id)
        return deleted
