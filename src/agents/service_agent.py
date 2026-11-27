from __future__ import annotations

import logging
from functools import partial

from agents.exceptions import MaxTurnsExceeded, ModelBehaviorError

from agents import FunctionTool
from src.agents.agent_context import AgentContext
from src.agents.collaboration import partial_agent_failure, shared_evidence
from src.agents.investigation import (
    completed_investigation_findings,
    investigation_summary,
)
from src.agents.prompts import strip_tool_limits
from src.agents.response_formatter import parse_response_envelope
from src.agents.shared_findings import format_shared_findings
from src.agents.tools.knowledge_search import format_approved_learning_context
from src.config import Config
from src.llm.agent_runtime import run_agent, run_agent_in_event_loop
from src.llm.async_runner import run_async
from src.llm.agents_provider import build_agent
from src.llm.evidence_compaction import compact_model_input

logger = logging.getLogger(__name__)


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

    def collate(self, ctx: AgentContext, draft: str) -> str:
        """CORE reconciles team evidence, closes material gaps, and writes the answer."""
        message = (
            f"Original user question:\n{ctx.query}\n\n"
            + format_approved_learning_context(ctx.request_state, self._agent_key)
            + "\n\n"
            + completed_investigation_findings(ctx.request_state)
            + f"\n\nTeam findings:\n{draft}\n\n"
            + self._format_tool_log(ctx.tool_calls_log)
            + "\n"
            + format_shared_findings(ctx.request_state)
            + "\nEvidence checklist:\n"
            + investigation_summary(ctx.request_state)
            + "\nCORE owns the final synthesis. Answer the user's requested question directly. "
            "Use the completed findings above as the authoritative current investigation results: "
            "carry their measured trend, revision, and timing conclusions into the response. "
            "Do not reuse an earlier partial summary when later completed findings answer it. "
            "Keep unresolved facts clearly separate from facts already established. Connect "
            "the findings across services and "
            "check whether they answer the user's question at the requested scope. Reuse "
            "successful evidence. If a material gap could change the answer, use the "
            "registered tools or consult the relevant teammate to resolve it; do not report "
            "a tool as unavailable when it is in your tool catalogue. Do not repeat work "
            "that existing evidence already resolves. Evidence-reader excerpts and successful "
            "Harness list/input reads in the shared tool log are reusable evidence: do not "
            "repeat the same pipeline page, execution inputs, or evidence slice. Make a new "
            "read only when you can name the specific unresolved fact and use a narrower "
            "query or next page to obtain it. Keep supported conclusions and name "
            "only material unresolved limits. If an essential ambiguity cannot be resolved "
            "with the available evidence and requires a user choice, include the precise "
            "question and set needs_clarification to true. Otherwise set it to false. "
            'Return JSON {"draft": "...", "needs_clarification": false}.'
        )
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
                    max_turns=self.config.agent_max_turns,
                )
            except (MaxTurnsExceeded, ModelBehaviorError) as error:
                logger.warning(
                    "[core] collation turn limit reached (%s); using gathered evidence",
                    error,
                )
                output = run_agent(
                    self._agent.clone(tools=[]),
                    message
                    + "\nThe collation turn limit is exhausted. Use the evidence above; "
                    "preserve supported findings and describe any material gap. Return JSON.",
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
            + "\n\n"
            "Shared evidence checklist (reuse it; do not repeat completed checks):\n"
            + investigation_summary(ctx.request_state)
            + "\n\n"
            + self._format_tool_log(ctx.tool_calls_log)
            + f"\n\nPlan at most {maximum_tasks} focused tasks. Use tools for a bounded initial "
            "evidence pass only when a missing fact could materially change task ownership, "
            "dependencies, or the investigation targets. Then return the complete task plan."
        )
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
        parts.append(f"Original user question:\n{ctx.query}")
        if learning_context := format_approved_learning_context(
            ctx.request_state, self._agent_key
        ):
            parts.append(learning_context)
        parts.append(format_shared_findings(ctx.request_state))
        parts.append(
            "Evidence checklist (reuse and update, never restart):\n"
            + investigation_summary(ctx.request_state)
        )
        if ctx.tool_calls_log:
            parts.append(self._format_tool_log(ctx.tool_calls_log))

        if ctx.draft:
            parts.append(
                "Previous draft — revise and improve this; do not "
                "start from scratch. Fold in new evidence and team findings:\n"
                f"{ctx.draft}"
            )
        parts.append(
            'Investigate using the available tools and return a final draft JSON ({"draft": ...}).'
        )
        return "\n\n".join(parts)

    @staticmethod
    def _format_tool_log(tool_calls_log: list[dict]) -> str:
        return (
            "Evidence gathered so far (bounded excerpts; reuse cached exact reads):\n"
            + shared_evidence(tool_calls_log)
        )

    @staticmethod
    def _parse_draft(text: str) -> str:
        data = parse_response_envelope(text)
        if data and data["draft"].strip():
            return strip_tool_limits(data["draft"].strip())
        cleaned = strip_tool_limits(text.strip())
        return cleaned

    def run(self, ctx: AgentContext) -> str:
        return run_async(self.run_in_event_loop(ctx))

    async def run_in_event_loop(
        self,
        ctx: AgentContext,
        *,
        active_agents: tuple[str, ...] | None = None,
    ) -> str:
        """Run this agent without blocking the async loop that owns the request."""
        try:
            output = await run_agent_in_event_loop(
                self._agent,
                self.build_user_message(ctx),
                request_state=ctx.request_state,
                tool_calls_log=ctx.tool_calls_log,
                progress_callback=ctx.progress_callback,
                active_agents=active_agents,
                max_turns=self.config.agent_max_turns,
            )
        except (MaxTurnsExceeded, ModelBehaviorError) as error:
            logger.warning(
                "[%s] investigation interrupted (%s); synthesizing gathered evidence",
                self._agent_key,
                error,
            )
            try:
                output = await run_agent_in_event_loop(
                    self._agent.clone(tools=[]),
                    self.build_user_message(ctx)
                    + "\nInvestigation turn budget reached. Make no further tool calls. "
                    + "Return the supported partial findings for EVERY investigated service and name "
                    + 'unresolved gaps. Return JSON {"draft": "..."}.',
                    request_state=ctx.request_state,
                    tool_calls_log=ctx.tool_calls_log,
                    progress_callback=ctx.progress_callback,
                    active_agents=active_agents,
                    max_turns=1,
                )
            except Exception:
                return (
                    "Investigation limit reached; partial evidence only:\n"
                    + shared_evidence(ctx.tool_calls_log)
                )
        except Exception as exc:
            logger.error(
                "[%s] agents SDK step failed: %s",
                self._agent_key,
                exc,
                exc_info=True,
            )
            return "Sorry, I ran into a problem while answering that. Please try again."
        return self._parse_draft(output)


# Compatibility for integrations that imported the previous class name.
