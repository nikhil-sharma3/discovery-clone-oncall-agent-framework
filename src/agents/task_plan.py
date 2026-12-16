"""Validated dependency plans and bounded, request-local agent scheduling."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from typing import Any, cast

from src.agents.agent_context import AgentContext, AgentRole, planned_task_id
from src.agents.collaboration import evidence_fingerprint, normalized_question
from src.agents.evidence_requirements import required_evidence_providers
from src.agents.research_policy import knowledge_source_enabled
from src.agents.shared_findings import record_delegation_finding
from src.agents.team_labels import agent_progress_label
from src.agents.team_context import optional_profile_json
from src.agents.tool_selection import mcp_provider_for_tool
from src.llm.async_runner import run_async
from src.llm.progress import report_progress

logger = logging.getLogger(__name__)
_TELEMETRY_ENVIRONMENT_TERMS = optional_profile_json("coralogix/environments.json") or {
    "production": ["production", "prod"],
    "nonproduction": ["nonprod", "non-prod", "preprod", "pre-prod", "staging", "qa"],
}


@dataclass(frozen=True)
class TaskCondition:
    task_id: str
    check_id: str
    outcome: str


@dataclass(frozen=True)
class AgentTask:
    id: str
    agent: AgentRole
    task: str
    depends_on: tuple[str, ...] = ()
    required_coverage: tuple[str, ...] = ()
    success_criteria: str = ""
    dependency_reason: str = ""
    run_if: TaskCondition | None = None


@dataclass(frozen=True)
class TaskPlan:
    tasks: tuple[AgentTask, ...]

    def to_dict(self) -> dict:
        return {"tasks": [asdict(task) for task in self.tasks]}


def single_task_plan(role: AgentRole, question: str) -> TaskPlan:
    return TaskPlan((AgentTask("t1", role, question),))


def _conditional_skip_reason(
    state: dict, task: AgentTask, plan: TaskPlan
) -> str | None:
    condition = task.run_if
    if condition is None:
        return None
    prerequisite = next(item for item in plan.tasks if item.id == condition.task_id)
    checks = (
        state.get("_investigations", {}).get(prerequisite.agent, {}).get("checks", [])
    )
    check = next(
        (item for item in checks if item.get("id") == condition.check_id), None
    )
    if not check or check.get("status") != "checked":
        return (
            f"Conditional follow-up not run: prerequisite check {condition.check_id} "
            "did not establish a completed result."
        )
    outcome = check.get("outcome")
    if outcome != condition.outcome:
        detail = outcome or "not classified"
        return (
            f"Conditional follow-up not run: {condition.check_id} outcome was "
            f"{detail}; required {condition.outcome}. A positive or negative outcome "
            "requires complete coverage for the prerequisite check."
        )
    return None


def parse_plan(value: Any, *, maximum: int) -> TaskPlan:
    from src.agents.agent_routing_config import ALLOWED_KEYS

    tasks = value.get("tasks") if isinstance(value, dict) else None
    if not isinstance(tasks, list) or not 1 <= len(tasks) <= maximum:
        raise ValueError("Invalid task count")
    result, ids, roles = [], set(), set()
    for entry in tasks:
        task = _parse_task(entry, ids, roles, ALLOWED_KEYS)
        result.append(task)
        ids.add(task.id)
        roles.add(task.agent)
    return TaskPlan(tuple(result))


def _parse_task(  # noqa: C901 - validates the full task contract
    entry: Any, ids: set, roles: set, allowed: tuple
) -> AgentTask:
    if not isinstance(entry, dict):
        raise ValueError("Invalid task")
    name, role, question = entry.get("id"), entry.get("agent"), entry.get("task")
    dependencies = entry.get("depends_on", [])
    coverage = entry.get("required_coverage", [])
    success_criteria = entry.get("success_criteria", "")
    dependency_reason = entry.get("dependency_reason", "")
    condition = entry.get("run_if")
    if not isinstance(name, str) or not name.strip() or len(name) > 60 or name in ids:
        raise ValueError("Invalid/duplicate task ID")
    if role not in allowed or role in roles:
        raise ValueError("Invalid/duplicate agent")
    if not isinstance(question, str) or not question.strip():
        raise ValueError("Invalid focused task")
    question = question.strip()[:2800]
    if not isinstance(coverage, list):
        coverage = []
    coverage = [
        item.strip()[:240]
        for item in coverage
        if isinstance(item, str) and item.strip()
    ]
    dependency_reason = (
        dependency_reason.strip()[:600] if isinstance(dependency_reason, str) else ""
    )
    success_criteria = (
        success_criteria.strip()[:600] if isinstance(success_criteria, str) else ""
    )
    if not isinstance(dependencies, list) or any(
        not isinstance(dep, str) or dep not in ids for dep in dependencies
    ):
        raise ValueError("Unknown, forward or cyclic dependency")
    run_if = None
    if condition is not None:
        outcomes = {"supports", "contradicts", "inconclusive"}
        if (
            not isinstance(condition, dict)
            or condition.get("task_id") not in ids
            or not isinstance(condition.get("check_id"), str)
            or not condition["check_id"].strip()
            or condition.get("outcome") not in outcomes
        ):
            raise ValueError("Invalid task condition")
        run_if = TaskCondition(
            task_id=condition["task_id"],
            check_id=condition["check_id"].strip(),
            outcome=condition["outcome"],
        )
        if run_if.task_id not in dependencies:
            dependencies.append(run_if.task_id)
    unjustified = [
        dependency
        for dependency in dependencies
        if run_if is None or dependency != run_if.task_id
    ]
    if unjustified and not dependency_reason.strip():
        logger.warning(
            "Plan task %s had dependencies without a prerequisite reason; "
            "keeping bounded discovery parallel",
            name,
        )
        dependencies = [run_if.task_id] if run_if is not None else []
    return AgentTask(
        name,
        cast(AgentRole, role),
        question.strip(),
        tuple(dict.fromkeys(dependencies)),
        tuple(dict.fromkeys(item.strip() for item in coverage)),
        success_criteria.strip(),
        dependency_reason.strip(),
        run_if,
    )


def execute_plan(
    ctx: AgentContext,
    plan: TaskPlan,
    *,
    agents: dict,
    config: Any,
    learning_search: Callable[[str, str, dict[str, Any]], str] | None = None,
) -> str:
    """Use the existing SDK agent tools and collaboration guards on the shared loop."""
    return run_async(
        _execute_plan(
            ctx,
            plan,
            agents=agents,
            config=config,
            learning_search=learning_search,
        )
    )


async def _execute_plan(  # noqa: C901 - coordinates dependency-aware task execution
    ctx: AgentContext,
    plan: TaskPlan,
    *,
    agents: dict,
    config: Any,
    learning_search: Callable[[str, str, dict[str, Any]], str] | None = None,
) -> str:
    state = ctx.request_state
    pending = list(plan.tasks)
    completed: dict[str, str] = {}
    state["_planned_agent_roles"] = {task.agent for task in pending}
    state["_task_results"] = {}
    running: dict[asyncio.Task, AgentTask] = {}
    try:
        while pending or running:
            ready = [
                task
                for task in pending
                if all(dep in completed for dep in task.depends_on)
            ]
            skipped_any = False
            for task in list(ready):
                reason = _conditional_skip_reason(state, task, plan)
                if reason is None:
                    continue
                ready.remove(task)
                pending.remove(task)
                skipped_any = True
                completed[task.id] = reason
                state["_task_results"][task.id] = {
                    "agent": task.agent,
                    "findings": reason,
                    "skipped": True,
                }
                state.get("_planned_agent_roles", set()).discard(task.agent)
                state.setdefault("trace", []).append(
                    {
                        "event": "conditional_task_skipped",
                        "id": task.id,
                        "condition": asdict(task.run_if)
                        if task.run_if is not None
                        else None,
                        "reason": reason,
                    }
                )
            capacity = config.core_max_parallel_agents - len(running)
            for task in ready[:capacity]:
                state.setdefault("_active_agent_roles", set()).add(task.agent)
                future = asyncio.create_task(
                    _run_task(
                        ctx,
                        task,
                        agents=agents,
                        learning_search=learning_search,
                    )
                )
                running[future] = task
                pending.remove(task)
            if not running:
                if not pending:
                    break
                if skipped_any:
                    continue
                if not ready:
                    raise ValueError("Plan has no runnable task")
                continue
            done, _ = await asyncio.wait(running, return_when=asyncio.FIRST_COMPLETED)
            for future in done:
                task = running.pop(future)
                try:
                    finding = str(future.result())
                except Exception as error:
                    logger.exception("Planned task %s (%s) failed", task.id, task.agent)
                    finding = (
                        f"Partial findings: {task.agent} task interrupted "
                        f"({type(error).__name__}); preserve other evidence."
                    )
                completed[task.id] = finding
                state["_task_results"][task.id] = {
                    "agent": task.agent,
                    "findings": finding,
                }
                state["_planned_agent_roles"].discard(task.agent)
                state["_active_agent_roles"].discard(task.agent)
    finally:
        for future in running:
            future.cancel()
        if running:
            await asyncio.gather(*running, return_exceptions=True)
        state.pop("_planned_agent_roles", None)
        for task in plan.tasks:
            state.get("_active_agent_roles", set()).discard(task.agent)
    return "\n\n".join(completed[task.id] for task in plan.tasks)


async def _run_task(
    ctx: AgentContext,
    task: AgentTask,
    *,
    agents: dict,
    learning_search: Callable[[str, str, dict[str, Any]], str] | None = None,
) -> str:
    token = planned_task_id.set(task.id)
    started = time.monotonic()
    try:
        return await _run_assigned_task(
            ctx, task, agents=agents, learning_search=learning_search
        )
    finally:
        planned_task_id.reset(token)
        ctx.request_state.setdefault("trace", []).append(
            {
                "event": "planned_task_duration",
                "id": task.id,
                "seconds": round(time.monotonic() - started, 3),
            }
        )


async def _run_assigned_task(ctx, task, *, agents, learning_search):
    state = ctx.request_state
    if state.get("_research_budget_exhausted"):
        return f"Partial findings: {task.agent} task was not run because the shared research budget was reached."
    report_progress(
        ctx.progress_callback,
        "agent_task",
        f"{agent_progress_label(task.agent, state)} is investigating its task",
    )
    state.setdefault("trace", []).append(
        {
            "event": "planned_task_started",
            "id": task.id,
            "agent": task.agent,
            "depends_on": list(task.depends_on),
        }
    )
    if learning_search:
        task_context = learning_search(task.agent, task.task, state)
        state.setdefault("_agent_approved_learning_context", {})[task.agent] = (
            task_context
        )
    dependencies = {dep: state["_task_results"][dep] for dep in task.depends_on}
    required_providers = required_evidence_providers(task.task, task.agent)
    preloaded = _preload_task_provider_tools(
        agents[task.agent], task.agent, state, required_providers, task.task
    )
    source_directives = {
        "launchdarkly": (
            "Read the flag configuration in each requested environment. Discover an uncertain key first. "
            "If targeting depends on a segment or missing request attributes, identify the dependency "
            "before claiming a selected variation."
        ),
        "harness": "Use Harness for the requested deployment history/provenance before auxiliary repository searches.",
        "coralogix": (
            "For historical trends, regressions, or changes over time, obtain a "
            "successful scoped PromQL range query; an instant query or metric "
            "discovery alone does not answer the question."
        ),
        "eks": "Use a compact, scoped EKS query for the requested live workload state.",
    }
    question = (
        task.task
        + (
            "\nReuse existing shared findings and cached reads; avoid repeating "
            "already-completed queries. Batch independent reads and answer directly "
            "once you have supporting evidence (or explain any concrete source limitation)."
        )
        + (
            "\nTarget coverage: " + ", ".join(task.required_coverage)
            if task.required_coverage
            else ""
        )
        + ("\nGoal: " + task.success_criteria if task.success_criteria else "")
        + (
            "\nPreloaded tools ready to call directly: " + ", ".join(sorted(preloaded))
            if preloaded
            else ""
        )
        + (
            "\nHelpful source guidance: "
            + " ".join(
                source_directives[provider] for provider in sorted(required_providers)
            )
            if required_providers
            else ""
        )
        + ("\nPrior task outputs:\n" + json.dumps(dependencies) if dependencies else "")
    )
    if task.agent == "core":
        core_ctx = replace(
            ctx,
            query=f"{ctx.query}\n\nCORE focused task:\n{question}",
            assignment=question,
            draft=None,
        )
        return str(await agents[task.agent].run_in_event_loop(core_ctx))

    task_ctx = AgentContext(
        query=(
            f"Original user question:\n{state.get('query', ctx.query)}\n\n"
            f"Focused task:\n{question}"
        ),
        agent_role=task.agent,
        request_state=state,
        tool_calls_log=ctx.tool_calls_log,
        progress_callback=ctx.progress_callback,
        progress_review_tool=ctx.progress_review_tool,
        focused_task=task.task,
        assignment=question,
    )
    try:
        result = str(
            await agents[task.agent].run_in_event_loop(
                task_ctx, active_agents=("core", task.agent)
            )
        )
        record_delegation_finding(state, task.agent, result)
        collaboration_key = (
            task.agent
            + ":"
            + normalized_question(question)
            + ":"
            + evidence_fingerprint(ctx.tool_calls_log)
        )
        state.setdefault("_collaboration_results", {})[collaboration_key] = result
        return result
    finally:
        state.setdefault("trace", []).append(
            {"event": "planned_task_finished", "id": task.id, "agent": task.agent}
        )


def _preload_task_provider_tools(
    agent: Any,
    scope: str,
    state: dict,
    providers: set[str],
    task: str,
) -> set[str]:
    """Load a small, relevant schema set for evidence sources required by this task."""
    wrapped_agent = getattr(agent, "_agent", agent)
    registered = [
        tool
        for tool in (getattr(wrapped_agent, "tools", None) or [])
        if getattr(tool, "name", "")
    ]
    selection = state.setdefault("_mcp_tool_selection", {}).setdefault(scope, set())
    if not isinstance(selection, set):
        selection = set(selection)
        state["_mcp_tool_selection"][scope] = selection
    selected: set[str] = set()
    query = task.casefold()
    for provider in providers:
        candidates = [
            tool
            for tool in registered
            if mcp_provider_for_tool(str(tool.name)) == provider
            and knowledge_source_enabled(str(tool.name), state)
            and str(tool.name) not in state.get("_mcp_blocked_tools", set())
            and _tool_matches_task_environment(str(tool.name), provider, query)
        ]
        if provider in {"harness", "eks"}:
            preferred = (
                ("describe", "list", "execution", "diagnose", "pipeline", "get")
                if provider == "harness"
                else ("deployment_snapshot", "filter_resources", "list_resources")
            )
        elif provider == "launchdarkly":
            preferred = ("ld_get_flag", "ld_list_flags", "ld_get_segment")
        elif provider == "coralogix":
            preferred = (
                ("promql_range", "promql_instant", "search_relevant_metrics")
                if any(
                    term in query for term in ("memory", "metric", "telemetry", "trend")
                )
                else ("promql", "logs", "trace", "search_relevant_metrics")
            )
        else:
            preferred = ()
        ranked = sorted(
            candidates,
            key=lambda tool: (
                -sum(term in str(tool.name).casefold() for term in preferred),
                str(tool.name),
            ),
        )
        matched = [
            tool
            for tool in ranked
            if any(term in str(tool.name).casefold() for term in preferred)
        ]
        selected.update(str(tool.name) for tool in (matched or ranked)[:6])
    selection.update(selected)
    if providers:
        state.setdefault("trace", []).append(
            {
                "event": "task_provider_tools_preloaded",
                "agent": scope,
                "providers": sorted(providers),
                "tools": sorted(selected),
                "missing_providers": sorted(
                    provider
                    for provider in providers
                    if not any(
                        mcp_provider_for_tool(name) == provider for name in selected
                    )
                ),
            }
        )
    return selected


def _tool_matches_task_environment(name: str, provider: str, task: str) -> bool:
    if provider != "coralogix":
        return True
    normalized_name = name.casefold()
    normalized_task = task.casefold()
    production = any(
        term in normalized_task for term in _TELEMETRY_ENVIRONMENT_TERMS["production"]
    )
    nonproduction = any(
        term in normalized_task
        for term in _TELEMETRY_ENVIRONMENT_TERMS["nonproduction"]
    )
    if production and not nonproduction:
        return "_prod_" in normalized_name
    if nonproduction and not production:
        return "_nonprod_" in normalized_name
    return True
