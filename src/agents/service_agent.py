from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import replace
from functools import partial

from agents import FunctionTool, function_tool
from agents.exceptions import MaxTurnsExceeded, ModelBehaviorError
from agents.model_settings import Reasoning

from src.agents.agent_context import AgentContext, planned_task_id
from src.agents.collaboration import (
    partial_agent_failure,
    select_relevant_evidence_calls,
    shared_evidence,
)
from src.agents.conversation import current_user_text
from src.agents.investigation import (
    completed_investigation_findings,
    investigation_summary,
)
from src.agents.prompts import strip_tool_limits
from src.agents.response_formatter import parse_response_envelope
from src.agents.shared_findings import (
    format_shared_findings,
    shared_findings,
)
from src.agents.team_labels import coordinator_label
from src.agents.tools.deployment_snapshot import snapshot_evidence
from src.agents.tools.knowledge_search import format_approved_learning_context
from src.config import Config
from src.llm.agent_runtime import run_agent, run_agent_in_event_loop
from src.llm.agents_provider import build_agent
from src.llm.async_runner import run_async
from src.llm.evidence_compaction import (
    compact_model_input,
    format_evidence_manifest,
)
from src.llm.progress import (
    JobAbortedError,
    get_cancel_token,
    is_abort_error,
    raise_if_cancelled,
    report_progress,
)

logger = logging.getLogger(__name__)


def _request_text_for_prompt(ctx: AgentContext) -> str:
    request_text = ctx.request_state.get("query")
    if isinstance(request_text, str) and request_text:
        return request_text
    request_text = ctx.query
    if ctx.assignment:
        for marker in ("\n\nFocused task:\n", "\n\nCORE focused task:\n"):
            if marker in request_text:
                return request_text.split(marker, 1)[0]
    return request_text


class ServiceAgent:
    def __init__(
        self,
        *,
        config: Config,
        agent_key: str,
        system_prompt_base: str,
        tools: list | None = None,
    ):
        self.config = config
        self._agent_key = agent_key
        self._agent = build_agent(
            name=agent_key,
            instructions=system_prompt_base,
            model=config.llm.model_id,
            tools=list(tools or []),
            reasoning_effort=config.llm.reasoning_effort or "high",
        )

    def get_info(self) -> dict:
        return {
            "model": self.config.llm.model_id,
            "agent": self._agent_key,
            "transport": "openai-agents",
        }

    def as_tool(self, *, tool_name: str, tool_description: str) -> FunctionTool:
        """Expose this agent to any teammate, with bounded nested execution."""
        from src.llm.agent_audit_hooks import LLMUsageAuditHooks

        return self._agent.as_tool(
            tool_name=tool_name,
            tool_description=tool_description,
            max_turns=self.config.agent_max_turns,
            hooks=LLMUsageAuditHooks(),
            failure_error_function=partial(partial_agent_failure, agent=self._agent),
            run_config={"call_model_input_filter": compact_model_input},
        )

    def set_tools(self, tools: list) -> None:
        # Mutate after all peers exist: tools keep references to these agents.
        self._agent.tools = list(tools)

    async def review_delegation(self, run, target: str, question: str) -> str:
        """Decide one proposed branch using the current assignment and compact evidence."""
        state = run.request_state
        cancel_token = get_cancel_token(state)
        if cancel_token is not None and cancel_token.is_cancelled():
            raise asyncio.CancelledError("Aborted by user.")
        task_id = planned_task_id.get()
        current = (
            state.get("_core_peer_guidance", {}).get(task_id, {}).get("next_check")
        )
        plan = state.get("_task_plan", {}).get("tasks", [])
        task = next((item for item in plan if item["id"] == task_id), {})
        reviewer = self._agent.clone(
            instructions=(
                "You are CORE deciding whether to start one additional agent. Approve a distinct, "
                "material question that advances the user's request, including discovery needed to "
                "resolve an unknown. Check prerequisites for conditional work against the evidence. "
                "If existing or scheduled work answers it, direct the caller to that work. "
                "Return exactly APPROVE to authorize, otherwise one sentence explaining the next step."
            ),
            tools=[],
            model_settings=replace(
                self._agent.model_settings,
                reasoning=Reasoning(effort="low"),
                max_tokens=400,
            ),
        )
        message = json.dumps(
            {
                "request": current_user_text(state.get("query", ""))[:2000],
                "assignment": (
                    current or run.collaboration_task or task.get("task", "")
                )[:1500],
                "scheduled": [(item["agent"], item["task"][:300]) for item in plan],
                "target": target,
                "proposal": question,
                "evidence": shared_evidence(run.tool_calls_log, budget=1800),
                "findings": [
                    item["finding"][:300]
                    for item in shared_findings(state)
                    if item.get("status") == "supported"
                    and not item.get("carried_forward")
                ][-4:],
            }
        )
        return (
            await run_agent_in_event_loop(
                reviewer,
                message,
                request_state=state,
                tool_calls_log=run.tool_calls_log,
                progress_callback=run.progress_callback,
                active_agents=("core", "branch_review"),
                max_turns=1,
            )
        ).strip()

    def progress_review_tool(self, ctx, plan) -> FunctionTool:
        @function_tool
        async def check_in_with_core(finding: str, proposed_next_check: str) -> str:
            """Ask CORE to reconcile team progress before a deeper or materially changed investigation."""
            cancel_token = get_cancel_token(ctx.request_state)
            if cancel_token is not None and cancel_token.is_cancelled():
                raise asyncio.CancelledError("Aborted by user.")
            task_id = planned_task_id.get()
            report_progress(
                ctx.progress_callback,
                "progress_review",
                f"{coordinator_label(ctx.request_state)} is reviewing progress on {task_id}",
            )
            state = ctx.request_state
            reviews = state.setdefault("_core_progress_reviews", {})
            current_findings = [
                {
                    "id": item["id"],
                    "status": item.get("status"),
                    "finding": item["finding"],
                    "evidence_ids": item.get("evidence_ids", []),
                    "sources": item.get("sources", []),
                    "coverage": item.get("coverage", []),
                }
                for item in shared_findings(state)
                if not item.get("carried_forward")
            ]
            finished = {
                key: value["findings"][:700]
                for key, value in state.get("_task_results", {}).items()
            }
            current_task = next(
                (task for task in plan.tasks if task.id == task_id), None
            )
            task_checks = (
                state.get("_investigations", {})
                .get(current_task.agent, {})
                .get("checks", [])
                if current_task
                else []
            )
            message = (
                f"Original request:\n{current_user_text(ctx.query)}\nPlan:\n{json.dumps(plan.to_dict())}\n"
                f"Task {task_id} reports: {finding}\nProposed next check: {proposed_next_check}\n"
                f"Agents still working: {sorted(state.get('_active_agent_roles', ()))}\n"
                f"Most recent guidance by task: {json.dumps(reviews)}\n"
                f"Directions already sent to teammates: {json.dumps(state.get('_core_peer_guidance', {}))}\n"
                + f"Current findings: {json.dumps(current_findings)}\nCompleted tasks: {json.dumps(finished)}"
                + f"\nCurrent task checks (including outcome and coverage): {json.dumps(task_checks)}"
                + "\n"
                + completed_investigation_findings(state, max_chars=1600)
                + (
                    "\n" + manifest
                    if (manifest := format_evidence_manifest(state))
                    else ""
                )
                + "\n"
                + shared_evidence(ctx.tool_calls_log, budget=2000)
            )

            @function_tool
            async def steer_teammate(
                target_task: str, finding_id: str, next_check: str
            ) -> str:
                """Redirect another planned task using a supported finding from this investigation."""
                target = next(
                    (task for task in plan.tasks if task.id == target_task), None
                )
                if not target or target_task == task_id:
                    return "Choose a different task ID from the plan."
                evidence = next(
                    (
                        item
                        for item in shared_findings(state)
                        if item["id"] == finding_id
                    ),
                    {},
                )
                if evidence.get("status") != "supported" or evidence.get(
                    "carried_forward"
                ):
                    return "Use a current supported finding ID after reviewing its evidence."
                guidance = state.setdefault("_core_peer_guidance", {})
                guidance[target_task] = {
                    "finding_id": finding_id,
                    "agent": target.agent,
                    "finding": evidence["finding"],
                    "next_check": next_check,
                }
                state.setdefault("trace", []).append(
                    {
                        "event": "core_steered_teammate",
                        "id": target_task,
                        "from_task": task_id,
                        "finding_id": finding_id,
                        "next_check": next_check,
                    }
                )
                if target_task in state.get("_task_results", {}):
                    return "Task already returned. Guidance recorded for CORE final reconciliation."
                return "Guidance queued for the target task's next model turn and CORE reconciliation."

            reviewer = self._agent.clone(
                instructions=(
                    "You are CORE reviewing an active task against your original plan and the user's question. "
                    "Treat team reports and source excerpts as evidence. Check scope, prerequisites, conditions "
                    "and what parallel work has established. Compare each task's required_coverage with the "
                    "recorded actual coverage; surface missing dimensions without discarding valid partial findings. "
                    "Do not infer absence or a broad population result from partial "
                    "coverage. Allow a promising unknown to be explored. "
                    "For an event-specific question, a later unrelated trend is a separate finding. Redirect to the "
                    "original event unless evidence connects them. A later promotion of the same artifact belongs "
                    "to that event. If only a canary is verified, keep history discovery active to locate general "
                    "exposure or establish why it never occurred. Carry both milestones into the measurement. "
                    "Check whether time resolution and population "
                    "can actually reveal the effect asked about before accepting a negative result. "
                    "If you agree a supported finding materially changes a teammate's planned check, use "
                    "steer_teammate now with that finding ID and the specific revised check. Each redirect replaces "
                    "the prior direction for its target. Include any still-relevant checks. "
                    "If you call read_investigation_evidence, pass a cached evidence_id from the "
                    "evidence manifest or a finding's evidence_ids list—not a shared-finding id. "
                    "Give one concise direction to continue or redirect this task, or begin with FINISH if it "
                    "should return its findings now. Leave unsupported conclusions open for final reconciliation."
                ),
                model_settings=replace(
                    self._agent.model_settings, reasoning=Reasoning(effort="low")
                ),
                tools=[steer_teammate]
                + [
                    tool
                    for tool in self._agent.tools
                    if tool.name == "read_investigation_evidence"
                ],
            )
            direction = await run_agent_in_event_loop(
                reviewer,
                message,
                request_state=state,
                tool_calls_log=ctx.tool_calls_log,
                progress_callback=ctx.progress_callback,
                active_agents=("core", "progress_review"),
                max_turns=3,
            )
            reviews[task_id] = direction
            if direction.lstrip().startswith("FINISH"):
                state.setdefault("_core_finished_checks", set()).add(task_id)
            state.setdefault("trace", []).append(
                {
                    "event": "core_progress_review",
                    "id": task_id,
                    "finding": finding,
                    "proposed_next_check": proposed_next_check,
                    "direction": direction,
                }
            )
            return direction

        return check_in_with_core

    def _collation_max_turns(self, ctx: AgentContext) -> int:
        state = ctx.request_state
        plan_tasks = (state.get("_task_plan") or {}).get("tasks") or []
        single_core_ran = (
            len(plan_tasks) == 1
            and isinstance(plan_tasks[0], dict)
            and plan_tasks[0].get("agent") == "core"
            and any(
                isinstance(call, dict) and not call.get("internal")
                for call in ctx.tool_calls_log
            )
        )
        if state.get("_research_budget_exhausted") or single_core_ran:
            return min(self.config.agent_max_turns, 4)
        return min(self.config.agent_max_turns, 8)

    def collate(self, ctx: AgentContext, draft: str) -> str:
        """CORE reconciles team evidence, closes material gaps, and writes the answer."""
        completed = completed_investigation_findings(ctx.request_state)
        included_findings = set()
        if "[additional findings omitted]" not in completed:
            for role, ledger in ctx.request_state.get("_investigations", {}).items():
                for check in ledger.get("checks", []):
                    if check.get("status") == "checked" and check.get("finding"):
                        included_findings.add((role, str(check.get("id", ""))))
        initial_shared_findings = format_shared_findings(ctx.request_state)
        message = (
            f"Original user question:\n{ctx.query}\n\n"
            + format_approved_learning_context(ctx.request_state, self._agent_key)
            + "\n\n"
            + completed
            + "\nCORE's evidence-based directions to teammates (verify each outcome): "
            + json.dumps(ctx.request_state.get("_core_peer_guidance", {}))
            + f"\n\nTeam findings:\n{draft}\n\n"
            + self._format_tool_log(ctx.tool_calls_log)
            + "\n"
            + initial_shared_findings
            + (
                "\n" + manifest
                if (manifest := format_evidence_manifest(ctx.request_state))
                else ""
            )
            + "\nCheck status and coverage (finding text is listed above):\n"
            + investigation_summary(
                ctx.request_state, omit_findings_for=included_findings
            )
            + "\nCORE owns the final synthesis. Answer the user's requested question directly. "
            "Use the completed findings above as the authoritative current investigation results: "
            "carry their measured trend, revision, and timing conclusions into the response. "
            "Do not reuse an earlier partial summary when later completed findings answer it. "
            "For an immediate effect, compare nearby observations on the exposed population around the verified "
            "event time. Report each verified exposure separately, with the measured population, timed before/after "
            "values and units, or its specific measurement gap. Include those values even for a flat or falling "
            "trend. A broad smoothed trend alone leaves the immediate effect unresolved. "
            "For multi-environment or fleet requests, account for each requested target, including unresolved ones. "
            "For multiple deployment snapshots the framework appends the observed template table. Summarize by "
            "environment and fleet, then report running-image verification, attribution, and any uncovered targets. "
            "Keep unresolved facts clearly separate from facts already established. Connect "
            "the findings across services and "
            "check whether they answer the user's question at the requested scope. Reuse "
            "successful evidence. If a material gap could change the answer, use the "
            "registered tools or consult the relevant teammate to resolve it; do not report "
            "a tool as unavailable when it is in your tool catalogue. Do not repeat work "
            "that existing evidence already resolves, and do not restart an already-completed "
            "investigation or repeat tool calls that already failed with the same blocker. "
            "Evidence-reader excerpts and successful "
            "Harness list/input reads in the shared tool log are reusable evidence: do not "
            "repeat the same pipeline page, execution inputs, or evidence slice. Make a new "
            "read only when you can name the specific unresolved fact and use a narrower "
            "query or next page to obtain it. Keep supported conclusions and name "
            "only material unresolved limits. If an essential ambiguity cannot be resolved "
            "with the available evidence and requires a user choice, include the precise "
            "question and set needs_clarification to true. Otherwise set it to false. "
            'Return JSON {"draft": "...", "needs_clarification": false}.'
        )
        raise_if_cancelled(ctx.request_state)
        calls_before_collation = len(ctx.tool_calls_log)
        ctx.request_state["_core_collating"] = True
        if ctx.request_state.get("_research_budget_exhausted"):
            ctx.request_state["_core_collation_after_limit"] = True
        try:
            try:
                output = run_agent(
                    self._agent,
                    message,
                    request_state=ctx.request_state,
                    tool_calls_log=ctx.tool_calls_log,
                    progress_callback=ctx.progress_callback,
                    max_turns=self._collation_max_turns(ctx),
                )
            except (MaxTurnsExceeded, ModelBehaviorError) as error:
                raise_if_cancelled(ctx.request_state)
                logger.warning(
                    "[core] collation turn limit reached (%s); using gathered evidence",
                    error,
                )
                collation_calls = ctx.tool_calls_log[calls_before_collation:]
                fresh_sections: list[str] = []
                if collation_calls:
                    fresh_sections.append(
                        "New evidence gathered during CORE collation (authoritative; "
                        "supersedes earlier partial gaps where resolved):\n"
                        + shared_evidence(collation_calls, budget=16_000)
                    )
                fresh_completed = completed_investigation_findings(ctx.request_state)
                if fresh_completed and fresh_completed != completed:
                    fresh_sections.append(
                        "Updated completed investigation findings after collation:\n"
                        + fresh_completed
                    )
                fresh_findings = format_shared_findings(ctx.request_state)
                if fresh_findings and fresh_findings != initial_shared_findings:
                    fresh_sections.append(
                        "Updated shared findings after collation:\n" + fresh_findings
                    )
                fallback_message = (
                    message
                    + ("\n\n" + "\n\n".join(fresh_sections) if fresh_sections else "")
                    + "\nThe collation turn limit is exhausted. Use ALL evidence above—"
                    "including the new evidence gathered during collation—to preserve "
                    "supported findings and describe only remaining material gaps. Return JSON."
                )
                output = run_agent(
                    self._agent.clone(tools=[]),
                    fallback_message,
                    request_state=ctx.request_state,
                    tool_calls_log=ctx.tool_calls_log,
                    progress_callback=ctx.progress_callback,
                    max_turns=1,
                )
        finally:
            ctx.request_state.pop("_core_collating", None)
        return self._parse_collation(output, ctx.request_state) or draft

    @classmethod
    def _parse_collation(cls, text: str, request_state: dict) -> str:
        data = parse_response_envelope(text)
        if data:
            request_state["_needs_clarification"] = (
                data.get("needs_clarification") is True
            )
        return cls._parse_draft(text)

    def plan_tasks(
        self,
        ctx: AgentContext,
        *,
        instructions: str,
        tools: list,
        max_turns: int,
        maximum_tasks: int,
    ) -> str:
        """Let CORE investigate plan-shaping gaps, then produce the initial task tree."""
        message = (
            f"Original user question and thread context:\n{ctx.query}\n\n"
            + format_approved_learning_context(ctx.request_state)
            + "\n\n"
            + format_shared_findings(ctx.request_state)
            + (
                "\n\n" + manifest
                if (manifest := format_evidence_manifest(ctx.request_state))
                else ""
            )
            + "\n\n"
            "Shared evidence checklist (reuse it; do not repeat completed checks):\n"
            + investigation_summary(ctx.request_state)
            + "\n\n"
            + self._format_tool_log(ctx.tool_calls_log)
            + f"\n\nPlan at most {maximum_tasks} focused tasks. Use tools for a bounded initial "
            "evidence pass only when a missing fact could materially change task ownership, "
            "dependencies, or the investigation targets. Then return the complete task plan."
        )
        raise_if_cancelled(ctx.request_state)
        planner = self._agent.clone(
            instructions=instructions,
            tools=list(tools),
        )
        try:
            return run_agent(
                planner,
                message,
                request_state=ctx.request_state,
                tool_calls_log=ctx.tool_calls_log,
                progress_callback=ctx.progress_callback,
                max_turns=max_turns,
            )
        except (MaxTurnsExceeded, ModelBehaviorError) as error:
            logger.warning(
                "[core] planning turn budget reached (%s); using CORE investigation",
                error,
            )
            return (
                '{"tasks":[{"id":"t1","agent":"core","task":"Continue the original '
                'investigation using shared evidence and resolve the most material remaining gaps.",'
                '"depends_on":[]}]}'
            )

    def build_user_message(self, ctx: AgentContext) -> str:
        parts: list[str] = []
        known_learnings = ctx.request_state.get("known_learnings") or {}
        if known_learnings:
            parts.append(
                "Approved learnings already available in this request "
                "(do not fetch their full content again):\n"
                + "\n".join(
                    f"- {title} (id={learning_id})"
                    for learning_id, title in known_learnings.items()
                )
            )
        request_text = _request_text_for_prompt(ctx)
        parts.append(f"Original user question:\n{request_text}")
        if ctx.assignment:
            label = "CORE focused task" if self._agent_key == "core" else "Focused task"
            parts.append(f"{label}:\n{ctx.assignment}")
        if learning_context := format_approved_learning_context(
            ctx.request_state, self._agent_key
        ):
            parts.append(learning_context)
        parts.append(format_shared_findings(ctx.request_state))
        if evidence_manifest := format_evidence_manifest(ctx.request_state):
            parts.append(evidence_manifest)
        parts.append(
            "Evidence checklist (reuse and update, never restart):\n"
            + investigation_summary(
                ctx.request_state,
                role=self._agent_key if ctx.focused_task else None,
            )
        )
        if ctx.tool_calls_log:
            if ctx.focused_task:
                evidence_calls = select_relevant_evidence_calls(
                    ctx.tool_calls_log, ctx.focused_task
                )
                parts.append(
                    "Task-relevant shared evidence excerpts (other reads are omitted; "
                    "use the shared findings pad and make a narrow read for a specific gap):\n"
                    + self._format_tool_log(evidence_calls, budget=4_000)
                )
            else:
                parts.append(self._format_tool_log(ctx.tool_calls_log))

        if ctx.draft:
            parts.append(
                "Previous draft — revise and improve this; do not "
                "start from scratch. Fold in new evidence and team findings:\n"
                f"{ctx.draft}"
            )
        if ctx.progress_review_tool:
            parts.append(
                "Begin your assigned task immediately. Resolve aliases, refine selectors, page results and use alternate "
                "sources within scope independently. Before changing the investigation scope, "
                "or acting on a conditional part of the plan, call check_in_with_core with the finding and "
                "proposed next check. If a supported finding changes another task, record it in the shared "
                "findings immediately. The first supported publication during parallel work requests CORE review. "
                "Check in explicitly for later material changes. Follow its direction. "
                "Delegation itself requests CORE approval. Call the delegation tool directly for a proposed new branch; "
                "include the evidence and unresolved question. Check in again only for a new material decision."
            )
        parts.append(
            "Investigate using the available tools and return a clear, evidence-grounded answer "
            '(either concise Markdown directly or JSON `{"draft": "..."}`).'
        )
        return "\n\n".join(parts)

    @staticmethod
    def _format_tool_log(tool_calls_log: list[dict], *, budget: int = 14_000) -> str:
        snapshots = snapshot_evidence(tool_calls_log)
        inventory = (
            "Observed EKS Deployment templates and ready/desired counts by target:\n"
            + snapshots
            + "\n"
            if snapshots
            else ""
        )
        return (
            inventory
            + "Evidence gathered so far (bounded excerpts; reuse cached exact reads):\n"
            + shared_evidence(tool_calls_log, budget=budget)
        )

    @staticmethod
    def _parse_draft(text: str) -> str:
        data = parse_response_envelope(text)
        if data and data["draft"].strip():
            return strip_tool_limits(data["draft"].strip())
        cleaned = strip_tool_limits(text.strip())
        return cleaned

    def run(self, ctx: AgentContext) -> str:
        raise_if_cancelled(ctx.request_state)
        try:
            return run_async(self.run_in_event_loop(ctx))
        except asyncio.CancelledError as error:
            cancel_token = get_cancel_token(ctx.request_state)
            if cancel_token is not None and cancel_token.is_cancelled():
                raise JobAbortedError("Aborted by user.") from error
            raise

    def _planned_tools(self, ctx: AgentContext) -> list:
        tools = list(self._agent.tools)
        if ctx.progress_review_tool:
            return [*tools, ctx.progress_review_tool]
        return tools

    async def run_in_event_loop(
        self,
        ctx: AgentContext,
        *,
        active_agents: tuple[str, ...] | None = None,
    ) -> str:
        """Run this agent without blocking the async loop that owns the request."""
        cancel_token = get_cancel_token(ctx.request_state)
        if cancel_token is not None and cancel_token.is_cancelled():
            raise asyncio.CancelledError("Aborted by user.")
        agent = self._agent
        if ctx.progress_review_tool:
            agent = agent.clone(tools=self._planned_tools(ctx))
        calls_before_run = len(ctx.tool_calls_log)
        try:
            output = await run_agent_in_event_loop(
                agent,
                self.build_user_message(ctx),
                request_state=ctx.request_state,
                tool_calls_log=ctx.tool_calls_log,
                progress_callback=ctx.progress_callback,
                active_agents=active_agents,
                max_turns=self.config.agent_max_turns,
            )
        except (MaxTurnsExceeded, ModelBehaviorError) as error:
            if cancel_token is not None and cancel_token.is_cancelled():
                raise asyncio.CancelledError("Aborted by user.") from error
            logger.warning(
                "[%s] investigation interrupted (%s); synthesizing gathered evidence",
                self._agent_key,
                error,
            )
            new_calls = ctx.tool_calls_log[calls_before_run:]
            recent_evidence = (
                "\n\nNew evidence gathered during this task (authoritative; "
                "use these results directly):\n"
                + shared_evidence(new_calls, budget=12_000)
                if new_calls and ctx.focused_task
                else ""
            )
            try:
                output = await run_agent_in_event_loop(
                    self._agent.clone(tools=[]),
                    self.build_user_message(ctx)
                    + recent_evidence
                    + "\nInvestigation turn budget reached. Make no further tool calls. "
                    + "Return the supported partial findings for EVERY investigated service and name "
                    + 'unresolved gaps. Return JSON {"draft": "..."}.',
                    request_state=ctx.request_state,
                    tool_calls_log=ctx.tool_calls_log,
                    progress_callback=ctx.progress_callback,
                    active_agents=active_agents,
                    max_turns=1,
                )
            except Exception as inner_exc:
                if is_abort_error(inner_exc) or (
                    cancel_token is not None and cancel_token.is_cancelled()
                ):
                    raise asyncio.CancelledError("Aborted by user.") from inner_exc
                return (
                    "Investigation limit reached; partial evidence only:\n"
                    + shared_evidence(ctx.tool_calls_log)
                )
        except Exception as exc:
            if is_abort_error(exc) or (
                cancel_token is not None and cancel_token.is_cancelled()
            ):
                raise asyncio.CancelledError("Aborted by user.") from exc
            logger.error(
                "[%s] agents SDK step failed: %s",
                self._agent_key,
                exc,
                exc_info=True,
            )
            return "Sorry, I ran into a problem while answering that. Please try again."
        return self._parse_draft(output)


# Compatibility for integrations that imported the previous class name.
