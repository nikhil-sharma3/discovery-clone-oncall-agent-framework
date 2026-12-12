"""Cheap online contextual model for advisory next-tool recommendations."""

from __future__ import annotations

import hashlib
import logging
import math
import queue
import re
import threading
import time
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from src.agents.research_policy import knowledge_source_enabled
from src.agents.tool_selection import mcp_provider_for_tool
from src.db.models import ToolRecommendationWeight

logger = logging.getLogger(__name__)

_WORD = re.compile(r"[a-z0-9_./-]+", re.IGNORECASE)
_STOP_WORDS = frozenset(
    {
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "by",
        "for",
        "from",
        "in",
        "is",
        "it",
        "of",
        "on",
        "or",
        "the",
        "to",
        "was",
        "what",
        "when",
        "where",
        "which",
        "with",
    }
)
_LEARNING_RATE = 0.08
_FEATURE_BUCKETS = 4_096
_QUERY_FEATURES = 48
_LEARNING_QUEUE_CAPACITY = 256
_LEARNING_BATCH_SIZE = 64
_ERROR_PREFIXES = (
    "error",
    "tool error",
    "mcp tool reported an error",
    "tool execution failed",
)


def _terms(value: str) -> set[str]:
    return {
        word.casefold().strip("._/-")
        for word in _WORD.findall(value.casefold())
        if len(word.strip("._/-")) > 2
        and word.casefold().strip("._/-") not in _STOP_WORDS
    }


def _feature_key(value: str) -> str:
    # Fixed-width hashing bounds model storage and keeps request text out of the DB.
    digest = hashlib.blake2b(value.encode(), digest_size=2).digest()
    return f"{int.from_bytes(digest, 'big') % _FEATURE_BUCKETS:03x}"


def _call_failed(call: dict[str, Any]) -> bool:
    if call.get("success") is False:
        return True
    status = str(call.get("status") or "").strip().lower()
    if status in {"error", "failed", "failure"}:
        return True
    if status in {"ok", "success", "succeeded"}:
        return False
    result = str(call.get("output") or "").lstrip().lower()
    return result.startswith(_ERROR_PREFIXES)


def _recent_tool_calls(run) -> list[dict[str, Any]]:
    return [
        call
        for call in getattr(run, "tool_calls_log", [])
        if isinstance(call, dict) and not call.get("internal") and not call.get("dedup")
    ]


def _session_failure_penalties(recent_calls: list[dict[str, Any]]) -> dict[str, float]:
    """Compute a bounded in-run score penalty for tools currently failing."""
    window = recent_calls[-12:]
    recent_failures: dict[str, int] = {}
    consecutive_failures: dict[str, int] = {}
    for call in window:
        name = str(call.get("tool") or "")
        if not name:
            continue
        if _call_failed(call):
            recent_failures[name] = recent_failures.get(name, 0) + 1
            consecutive_failures[name] = consecutive_failures.get(name, 0) + 1
        else:
            consecutive_failures[name] = 0
    return {
        name: min(3.0, 0.75 * consecutive_failures.get(name, 0) + 0.25 * count)
        for name, count in recent_failures.items()
        if count > 0
    }


def _context_features(run, agent_name: str) -> set[str]:
    state = run.request_state
    query = str(state.get("query") or "")
    task = str(getattr(run, "collaboration_task", "") or "")
    plan = state.get("_task_plan") or {}
    planned_tasks = plan.get("tasks", []) if isinstance(plan, dict) else []
    task_context = " ".join(
        str(item.get("task") or item.get("description") or item.get("question") or "")
        for item in planned_tasks
        if isinstance(item, dict)
    )
    query_terms = sorted(_terms(f"{query} {task} {task_context}"))[:_QUERY_FEATURES]
    features = {_feature_key(f"query:{term}") for term in query_terms}
    state_terms = sorted(_terms(task_context) - set(query_terms))[:16]
    features.update(_feature_key(f"task:{term}") for term in state_terms)
    findings = state.get("_shared_findings", {})
    items = findings.get("items", {}) if isinstance(findings, dict) else {}
    finding_text = (
        " ".join(
            f"{item.get('status', '')} {item.get('finding', '')}"
            for item in items.values()
            if isinstance(item, dict) and not item.get("carried_forward")
        )
        if isinstance(items, dict)
        else ""
    )
    finding_terms = sorted(_terms(finding_text) - set(query_terms))[:12]
    features.update(_feature_key(f"evidence:{term}") for term in finding_terms)
    if agent_name:
        features.add(_feature_key(f"agent:{agent_name}"))
    if role := state.get("agent_role"):
        features.add(_feature_key(f"role:{role}"))
    recent_calls = _recent_tool_calls(run)
    for position, call in enumerate(reversed(recent_calls[-3:]), start=1):
        name = str(call.get("tool") or "")
        if name:
            features.add(_feature_key(f"previous_tool_{position}:{name}"))
            failed = _call_failed(call)
            outcome = "failure" if failed else "success"
            features.add(_feature_key(f"previous_outcome:{outcome}"))
            features.add(_feature_key(f"previous_outcome_{position}:{outcome}"))
            if failed:
                features.add(_feature_key(f"recent_failure:{name}"))
    if not features:
        features.add(_feature_key("bias"))
    return features


def _candidate(tool: Any) -> dict[str, Any] | None:
    name = str(getattr(tool, "name", "") or "")
    if not name:
        return None
    schema = getattr(tool, "params_json_schema", None) or {}
    return {
        "name": name,
        "provider": mcp_provider_for_tool(name) or "local",
        "description": str(getattr(tool, "description", "") or "")[:500],
        "schema": schema if isinstance(schema, dict) else {},
    }


class OnlineToolRecommender:
    """Online logistic ranker with sparse, atomic PostgreSQL weight updates."""

    def __init__(self, session_factory=None, *, evolution_control=None) -> None:
        self._session_factory = session_factory
        self._evolution_control = evolution_control
        self._local_weights: dict[tuple[str, str], tuple[float, int]] = {}
        self._pending_weights: dict[tuple[str, str], tuple[float, int]] = {}
        self._weight_lock = threading.Lock()
        self._learning_queue: (
            queue.Queue[dict[tuple[str, str], tuple[float, int]]] | None
        ) = None
        if session_factory is not None:
            self._learning_queue = queue.Queue(maxsize=_LEARNING_QUEUE_CAPACITY)
            threading.Thread(
                target=self._persist_worker,
                name="tool-ranker-writer",
                daemon=True,
            ).start()

    def recommend(self, run, agent) -> dict[str, Any] | None:
        state = run.request_state
        tools = []
        # AgentTeam binds every tool permitted to this agent, including deferred
        # MCP schemas and local wrappers. `is_enabled` controls model exposure;
        # recommendation may activate only a schema already registered here.
        for function_tool in getattr(agent, "tools", []) or []:
            candidate = _candidate(function_tool)
            if candidate is None:
                continue
            name = candidate["name"]
            provider = candidate["provider"]
            if (
                not knowledge_source_enabled(name, state)
                or name in state.get("_mcp_blocked_tools", set())
                or provider in state.get("_mcp_blocked_providers", set())
            ):
                continue
            tools.append(candidate)
        if not tools:
            return None

        context_features = _context_features(run, str(getattr(agent, "name", "")))
        session_penalties = _session_failure_penalties(_recent_tool_calls(run))
        names = [tool["name"] for tool in tools]
        weights = self._load_weights(names, context_features)
        query_terms = _terms(
            " ".join(
                (
                    str(state.get("query") or ""),
                    str(getattr(run, "collaboration_task", "") or ""),
                )
            )
        )
        scores: dict[str, float] = {}
        support: dict[str, int] = {}
        for tool in tools:
            name = tool["name"]
            learned_weight = 0.0
            observations = 0
            for feature in context_features:
                weight, updates = weights.get((name, feature), (0.0, 0))
                learned_weight += weight
                observations = max(observations, updates)
            learned_weight /= math.sqrt(len(context_features))
            searchable = _terms(
                f"{name} {tool['provider']} {tool['description']} "
                f"{json_schema_terms(tool['schema'])}"
            )
            overlap = len(query_terms & searchable) / math.sqrt(
                max(1, len(query_terms)) * max(1, len(searchable))
            )
            scores[name] = (
                learned_weight + (2.0 * overlap) - session_penalties.get(name, 0.0)
            )
            support[name] = observations

        ranked = sorted(
            tools,
            key=lambda tool: (scores[tool["name"]], tool["name"] == "discover_tools"),
            reverse=True,
        )
        best = ranked[0]
        probability = _sigmoid(scores[best["name"]])
        schema = best["schema"]
        required = schema.get("required") or []
        properties = schema.get("properties") or {}
        input_parts = []
        for key in required:
            details = properties.get(key) if isinstance(properties, dict) else None
            description = (
                str(details.get("description") or "")[:100]
                if isinstance(details, dict)
                else ""
            )
            input_parts.append(f"{key}{': ' + description if description else ''}")
        state["_tool_recommendation_pending"] = {
            "tool": best["name"],
            "candidate_names": names,
            "context_features": sorted(context_features),
            "scores": scores,
            "support": support,
            "observed": False,
        }
        # Deferred schemas already exist on this agent. Request-wide selection
        # makes the recommended schema callable next turn without a discovery call.
        state.setdefault("_mcp_activated_tools", set()).add(best["name"])
        return {
            "tool": best["name"],
            "provider": best["provider"],
            "probability": probability,
            "observations": support[best["name"]],
            "matched_terms": sorted(
                query_terms
                & _terms(f"{best['name']} {best['provider']} {best['description']}")
            ),
            "required_inputs": input_parts,
        }

    def observe(
        self,
        pending: dict[str, Any],
        selected_tool: str,
        succeeded: bool,
    ) -> dict[str, Any]:
        recommended_tool = str(pending.get("tool") or "")
        candidates = set(pending.get("candidate_names", []))
        if not recommended_tool or selected_tool not in candidates:
            return {}
        # The LLM's choice evaluates the suggestion; execution provides the
        # outcome label. Only penalize an ignored suggestion when the override succeeded.
        examples = [(selected_tool, 1.0 if succeeded else 0.0, 1.0)]
        if selected_tool != recommended_tool and succeeded:
            examples.append((recommended_tool, 0.0, 0.5))
        deltas: dict[tuple[str, str], float] = {}
        features = pending.get("context_features", [])
        for tool_name, target, strength in examples:
            score = float(pending.get("scores", {}).get(tool_name, 0.0))
            probability = _sigmoid(score)
            scale = _LEARNING_RATE * strength * (target - probability)
            scale /= math.sqrt(max(1, len(features)))
            for feature in features:
                deltas[(tool_name, feature)] = (
                    deltas.get((tool_name, feature), 0.0) + scale
                )
        self._apply_deltas(deltas)
        return {
            "recommended": recommended_tool,
            "selected": selected_tool,
            "accepted": selected_tool == recommended_tool,
            "succeeded": succeeded,
        }

    def observe_usefulness(self, example: dict[str, Any], usefulness: float) -> None:
        """Learn whether an executed tool call contributed to an investigation finding."""
        tool_name = str(example.get("selected") or "")
        features = example.get("context_features", [])
        if not tool_name or not features:
            return
        score = float(example.get("scores", {}).get(tool_name, 0.0))
        target = max(0.0, min(1.0, usefulness))
        scale = _LEARNING_RATE * (target - _sigmoid(score))
        scale /= math.sqrt(max(1, len(features)))
        self._apply_deltas({(tool_name, feature): scale for feature in features})

    def _load_weights(
        self, tools: list[str], features: set[str]
    ) -> dict[tuple[str, str], tuple[float, int]]:
        if self._session_factory is None:
            with self._weight_lock:
                return {
                    key: value
                    for key, value in self._local_weights.items()
                    if key[0] in tools and key[1] in features
                }
        with self._weight_lock:
            session = self._session_factory()
            try:
                rows = session.execute(
                    select(
                        ToolRecommendationWeight.tool_name,
                        ToolRecommendationWeight.feature_key,
                        ToolRecommendationWeight.weight,
                        ToolRecommendationWeight.updates,
                    ).where(
                        ToolRecommendationWeight.tool_name.in_(tools),
                        ToolRecommendationWeight.feature_key.in_(features),
                    )
                ).all()
                result = {
                    (row.tool_name, row.feature_key): (
                        float(row.weight),
                        int(row.updates),
                    )
                    for row in rows
                }
                pending_enabled = (
                    self._evolution_control is None
                    or self._evolution_control.enabled_in_session(session)
                )
                if pending_enabled:
                    for key, (weight, updates) in self._pending_weights.items():
                        if key[0] in tools and key[1] in features:
                            old_weight, old_updates = result.get(key, (0.0, 0))
                            result[key] = (old_weight + weight, old_updates + updates)
                return result
            finally:
                session.close()

    def _apply_deltas(self, deltas: dict[tuple[str, str], float]) -> None:
        if not deltas:
            return
        if (
            self._evolution_control is not None
            and not self._evolution_control.is_enabled()
        ):
            return
        with self._weight_lock:
            weights = (
                self._local_weights
                if self._learning_queue is None
                else self._pending_weights
            )
            for key, delta in deltas.items():
                old_weight, old_updates = weights.get(key, (0.0, 0))
                weights[key] = (old_weight + delta, old_updates + 1)
        if self._learning_queue is None:
            return
        # Queue puts block only the background feedback thread when saturated.
        # This preserves every label while capping pending work across concurrent
        # requests; query/model execution threads never perform database writes.
        self._learning_queue.put({key: (delta, 1) for key, delta in deltas.items()})

    def _persist_worker(self) -> None:
        assert self._learning_queue is not None
        while True:
            first = self._learning_queue.get()
            batch = dict(first)
            self._learning_queue.task_done()
            for _ in range(_LEARNING_BATCH_SIZE - 1):
                try:
                    update = self._learning_queue.get_nowait()
                except queue.Empty:
                    break
                for key, (delta, count) in update.items():
                    old_delta, old_count = batch.get(key, (0.0, 0))
                    batch[key] = (old_delta + delta, old_count + count)
                self._learning_queue.task_done()
            delay = 0.25
            while True:
                try:
                    persisted = self._persist_deltas(batch)
                    if not persisted:
                        self._remove_pending_deltas(batch)
                    break
                except Exception:
                    logger.exception(
                        "[tool_recommender] learning worker failed; retrying"
                    )
                    time.sleep(delay)
                    delay = min(30.0, delay * 2)

    def _persist_deltas(self, deltas: dict[tuple[str, str], tuple[float, int]]) -> bool:
        if not deltas or self._session_factory is None:
            return True
        values = [
            {
                "tool_name": name,
                "feature_key": feature,
                "weight": delta,
                "updates": count,
            }
            for (name, feature), (delta, count) in deltas.items()
        ]
        statement = insert(ToolRecommendationWeight).values(values)
        statement = statement.on_conflict_do_update(
            index_elements=[
                ToolRecommendationWeight.tool_name,
                ToolRecommendationWeight.feature_key,
            ],
            set_={
                "weight": ToolRecommendationWeight.weight + statement.excluded.weight,
                "updates": ToolRecommendationWeight.updates
                + statement.excluded.updates,
                "updated_at": statement.excluded.updated_at,
            },
        )
        with self._weight_lock:
            session = None
            try:
                session = self._session_factory()
                if (
                    self._evolution_control is not None
                    and not self._evolution_control.enabled_in_session(
                        session, lock=True
                    )
                ):
                    session.rollback()
                    return False
                session.execute(statement)
                session.commit()
                self._remove_pending_deltas_locked(deltas)
            except Exception:
                if session is not None:
                    session.rollback()
                raise
            finally:
                if session is not None:
                    session.close()
        return True

    def _remove_pending_deltas(
        self, deltas: dict[tuple[str, str], tuple[float, int]]
    ) -> None:
        with self._weight_lock:
            self._remove_pending_deltas_locked(deltas)

    def _remove_pending_deltas_locked(
        self, deltas: dict[tuple[str, str], tuple[float, int]]
    ) -> None:
        for key, (weight, updates) in deltas.items():
            pending_weight, pending_updates = self._pending_weights.get(key, (0.0, 0))
            if pending_updates <= updates:
                self._pending_weights.pop(key, None)
            else:
                self._pending_weights[key] = (
                    pending_weight - weight,
                    pending_updates - updates,
                )


def json_schema_terms(schema: dict[str, Any]) -> str:
    properties = schema.get("properties") or {}
    if not isinstance(properties, dict):
        return ""
    return " ".join(
        f"{name} {value.get('description', '')}"
        for name, value in properties.items()
        if isinstance(value, dict)
    )


def _sigmoid(value: float) -> float:
    return 1 / (1 + math.exp(-max(-20.0, min(20.0, value))))
