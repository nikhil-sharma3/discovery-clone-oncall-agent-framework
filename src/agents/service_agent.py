from __future__ import annotations

import json
import logging
import re
from functools import partial

from agents.exceptions import MaxTurnsExceeded, ModelBehaviorError

from agents import FunctionTool
from src.agents.agent_context import AgentContext
from src.agents.collaboration import partial_agent_failure, shared_evidence
from src.agents.investigation import investigation_summary
from src.agents.prompts import CORRECTION_TEMPLATE, SOURCE_FRESHNESS_RULES, strip_tool_limits
from src.config import Config
from src.llm.agent_runtime import run_agent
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
        """CORE owns final synthesis; collation cannot launch more investigation."""
        output = run_agent(
            self._agent.clone(
                tools=[],
                instructions=(
                    "You are CORE, collating the supplied team findings. Preserve facts, "
                    "citations, evidence scope and material unresolved checks. Add no claims "
                    'or research. Return concise Markdown in JSON {"draft": "..."}. '
                    "Answer directly, normally within 120 words; use short paragraphs/bullets "
                    "and short source links suitable for Slack. Avoid wide tables and repeated caveats. "
                    "Architecture orientation is not evidence of live state:\n"
                    + self._architecture_context()
                    + "\n\n" + SOURCE_FRESHNESS_RULES
                ),
            ),
            f"Original user question:\n{ctx.query}\n\nTeam findings:\n{draft}\n\n"
            + self._format_tool_log(ctx.tool_calls_log)
            + "\nEvidence checklist:\n"
            + investigation_summary(ctx.request_state)
            + (
                "\nApply only these evidence-supported corrections: " + json.dumps(ctx.verifications[-1].get("issues", []))
                if ctx.verifications and ctx.verifications[-1].get("correction_only")
                else ""
            )
            + "\nCollate a concise final draft from these findings and evidence. "
            "Preserve supported conclusions, citations and material blockers. "
            "Do not add claims, expand scope, or request more investigation. "
            'Return JSON {"draft": "..."}.',
            request_state=ctx.request_state,
            tool_calls_log=ctx.tool_calls_log,
            progress_callback=ctx.progress_callback,
            max_turns=1,
        )
        return self._parse_draft(output) or draft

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
            logger.warning("[core] planning turn budget reached (%s); using CORE investigation", error)
            return (
                '{"tasks":[{"id":"t1","agent":"core","task":"Continue the original '
                'investigation using shared evidence and resolve the most material remaining gaps.",'
                '"depends_on":[]}]}'
            )

    @staticmethod
    def _architecture_context() -> str:
        from pathlib import Path
        return Path(__file__).with_name("context").joinpath("core.md").read_text(encoding="utf-8")

    def build_user_message(self, ctx: AgentContext) -> str:
        parts: list[str] = []
        known_learnings = ctx.request_state.get("known_learnings") or {}
        if known_learnings:
            parts.append(
                "Approved learnings already available in this request "
                "(do not fetch their full content again):\n"
                + "\n".join(f"- {title} (id={learning_id})" for learning_id, title in known_learnings.items())
            )
        last_verdict = ctx.verifications[-1] if ctx.verifications else None
        verifier_rejected = bool(last_verdict and not last_verdict.get("is_correct", True))

        if verifier_rejected and ctx.draft:
            parts.append(
                CORRECTION_TEMPLATE.format(
                    issues=json.dumps(last_verdict.get("issues") or [], indent=2),
                    next_investigations=json.dumps(
                        last_verdict.get("next_investigations") or [],
                        indent=2,
                    ),
                    summary=last_verdict.get("summary") or "",
                )
            )

        parts.append(f"Original user question:\n{ctx.query}")
        parts.append("Evidence checklist (reuse and update, never restart):\n" + investigation_summary(ctx.request_state))
        if ctx.tool_calls_log:
            parts.append(self._format_tool_log(ctx.tool_calls_log))

        if verifier_rejected and ctx.draft:
            parts.append(f"Previous draft:\n{ctx.draft}")
            parts.append(
                "Correct the draft using the existing evidence; no new tool calls are needed."
                if not last_verdict.get("next_investigations")
                else "Investigate only the named verification gaps using available tools, then return an updated draft JSON."
            )
            return "\n\n".join(parts)

        if ctx.draft:
            parts.append(
                "Previous draft — revise and improve this; do not "
                "start from scratch. Fold in any new evidence and "
                "verification feedback:\n"
                f"{ctx.draft}"
            )
        if last_verdict:
            parts.append(
                "Latest verification feedback:\n"
                f"issues={last_verdict.get('issues')}\n"
                f"next={last_verdict.get('next_investigations')}\n"
                f"summary={last_verdict.get('summary')}"
            )
        parts.append('Investigate using the available tools and return a final draft JSON ({"draft": ...}).')
        return "\n\n".join(parts)

    @staticmethod
    def _format_tool_log(tool_calls_log: list[dict]) -> str:
        return "Evidence gathered so far (bounded excerpts; reuse cached exact reads):\n" + shared_evidence(tool_calls_log)

    @staticmethod
    def _parse_draft(text: str) -> str:
        match = re.search(r"\{.*\}", text, re.DOTALL)
        if match:
            try:
                data = json.loads(match.group())
            except json.JSONDecodeError:
                data = None
            if isinstance(data, dict):
                draft = data.get("draft")
                if isinstance(draft, str) and draft.strip():
                    cleaned = strip_tool_limits(draft.strip())
                    return cleaned
        cleaned = strip_tool_limits(text.strip())
        return cleaned

    def run(self, ctx: AgentContext) -> str:
        verdict = ctx.verifications[-1] if ctx.verifications else None
        correction_only = bool(
            ctx.draft and verdict and not verdict.get("is_correct", True) and not verdict.get("next_investigations")
        )
        try:
            output = run_agent(
                self._agent.clone(tools=[]) if correction_only else self._agent,
                self.build_user_message(ctx),
                request_state=ctx.request_state,
                tool_calls_log=ctx.tool_calls_log,
                progress_callback=ctx.progress_callback,
                max_turns=(1 if correction_only else self.config.agent_max_turns),
            )
        except (MaxTurnsExceeded, ModelBehaviorError) as error:
            logger.warning("[%s] investigation interrupted (%s); synthesizing gathered evidence", self._agent_key, error)
            try:
                output = run_agent(
                    self._agent.clone(tools=[]),
                    self.build_user_message(ctx)
                    + "\nInvestigation turn budget reached. Make no further tool calls. "
                    + "Return the supported partial findings for EVERY investigated service and name "
                    + 'unresolved gaps. Return JSON {"draft": "..."}.',
                    request_state=ctx.request_state,
                    tool_calls_log=ctx.tool_calls_log,
                    progress_callback=ctx.progress_callback,
                    max_turns=1,
                )
            except Exception:
                return "Investigation limit reached; partial evidence only:\n" + shared_evidence(ctx.tool_calls_log)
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
