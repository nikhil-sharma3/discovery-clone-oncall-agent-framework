from __future__ import annotations

import logging
from typing import Any

from agents import Agent
from src.agents.agent_context import AgentContext
from src.agents.collaboration import (
    evidence_fingerprint,
    normalized_question,
    record_stop,
    reserve_round,
    shared_evidence,
)
from src.agents.investigation import completion_gap, investigation_summary
from src.agents.research_policy import (
    documentation_enabled,
    is_external_documentation_tool,
    knowledge_source_enabled,
)
from src.agents.tool_selection import mcp_provider_for_tool
from src.agents.verification_prompts import (
    VERIFICATION_INSTRUCTIONS,
    build_verification_message,
)
from src.agents.verification_runtime import (
    parse_verdict,
)
from src.config import Config
from src.llm.agent_runtime import run_agent
from src.llm.agents_provider import build_agent
from src.llm.evidence_compaction import format_evidence_manifest

logger = logging.getLogger(__name__)

_TEAM_AGENTS = (
    "pcomp",
    "gql_router",
    "layout_service",
    "auth_services",
    "deployment",
    "launchdarkly",
    "atlassian",
    "coralogix",
    "core",
)


class VerificationAgent:
    def __init__(
        self,
        config: Config,
        tool_catalog: dict[str, list[dict[str, Any]]] | None = None,
        tools: list | None = None,
    ):
        self._maximum = config.collaboration_max_rounds
        llm = config.llm
        self._tool_catalog = tool_catalog or {}
        self._agent: Agent = build_agent(
            name="verification",
            instructions=VERIFICATION_INSTRUCTIONS,
            model=llm.verification_model_id,
            tools=tools or [],
            reasoning_effort=llm.reasoning_effort or "high",
        )
        logger.debug(
            "✅ VerificationAgent initialized (model=%s)",
            llm.verification_model_id,
        )

    def verify(self, ctx: AgentContext, draft: str) -> str | None:
        state = ctx.request_state
        remaining = max(0, self._maximum - state.get("collaboration_rounds_used", 0))
        correction_only = bool(
            ctx.verifications and ctx.verifications[-1].get("correction_only")
        )
        gap = completion_gap(ctx)
        verdict = self._run_critic(ctx, draft, 0 if correction_only else remaining)
        verdict = self._apply_hard_gap(gap, verdict)
        verdict["correction_audit"] = correction_only
        ctx.verifications.append(verdict)
        status = verdict.get("status")
        if (
            verdict["is_correct"]
            and status in (None, "complete")
            and not verdict.get("next_investigations")
        ):
            verdict["stop_reason"] = "evidence_sufficient"
            record_stop(
                state,
                "evidence_sufficient",
                "Evidence sufficiently answers the question.",
            )
            return draft
        if status in {"blocked", "needs_clarification"}:
            blocker = (
                verdict.get("blocker")
                or verdict.get("summary")
                or "No available source can resolve the remaining evidence gap."
            )
            return self._stop(ctx, draft, verdict, status, blocker)
        if correction_only:
            return self._stop(
                ctx,
                draft,
                verdict,
                "correction_limit",
                "The evidence-based correction could not be verified; some findings remain unverified.",
            )

        if stopped := self._stop_if_research_exhausted(ctx, draft, verdict):
            return stopped

        checks = verdict.get("next_investigations") or []
        if not checks and verdict.get("issues"):
            # Wording/factual corrections use existing evidence, not a research round.
            verdict["correction_only"] = True
            return None
        if not checks:
            return self._stop(
                ctx,
                draft,
                verdict,
                "no_actionable_check",
                "No available check was identified to resolve the remaining evidence gap.",
            )

        key = (
            normalized_question(" ".join(sorted(checks)))
            + ":"
            + evidence_fingerprint(ctx.tool_calls_log)
        )
        previous = state.setdefault("_verification_checks", set())
        if key in previous:
            return self._stop(
                ctx,
                draft,
                verdict,
                "unchanged_evidence",
                "The requested follow-up was already attempted with unchanged evidence; the remaining gap is unresolved.",
            )
        if not reserve_round(state, self._maximum):
            verdict["budget_exhausted"] = True
            return self._stop(
                ctx,
                draft,
                verdict,
                "round_limit",
                "The collaboration round limit was reached before the remaining evidence gap could be resolved.",
            )
        previous.add(key)
        state["verify_followups_requested"] = (
            state.get("verify_followups_requested", 0) + 1
        )
        verdict["followup_round"] = state["collaboration_rounds_used"]
        return None

    @staticmethod
    def _apply_hard_gap(
        gap: dict[str, Any] | None, verdict: dict[str, Any]
    ) -> dict[str, Any]:
        if not gap or gap["status"] not in {"blocked", "needs_clarification"}:
            return verdict
        if verdict.get("is_correct"):
            verdict = {
                **verdict,
                "is_correct": False,
                "status": gap["status"],
                "blocker": gap["blocker"],
            }
        if verdict.get("next_investigations"):
            return {**gap, "summary": verdict.get("summary", gap["summary"])}
        return verdict

    @staticmethod
    def _stop_if_research_exhausted(
        ctx: AgentContext, draft: str, verdict: dict[str, Any]
    ) -> str | None:
        if (
            not ctx.request_state.get("_research_budget_exhausted")
            or verdict["is_correct"]
        ):
            return None
        blocker = (
            verdict.get("blocker")
            or "The remaining claim is not supported by the evidence gathered before the research budget ran out."
        )
        return VerificationAgent._stop(
            ctx, draft, verdict, "research_budget_exhausted", blocker
        )

    @staticmethod
    def _stop(
        ctx: AgentContext, draft: str, verdict: dict, reason: str, blocker: str
    ) -> str:
        verdict["stop_reason"] = reason
        verdict["blocker"] = blocker
        verdict["next_investigations"] = []
        record_stop(ctx.request_state, reason, blocker)
        return (
            draft
            if blocker.casefold() in draft.casefold()
            else draft + "\n\n" + blocker
        )

    def _run_critic(
        self, ctx: AgentContext, draft: str, followups_remaining: int
    ) -> dict[str, Any]:
        may_research = (
            followups_remaining > 0
            and not ctx.request_state.get("_research_budget_exhausted")
            and not (ctx.verifications and ctx.verifications[-1].get("correction_only"))
        )
        manifest = format_evidence_manifest(ctx.request_state)
        message = build_verification_message(
            query=ctx.query,
            agent_role=ctx.agent_role,
            agents=(
                tuple(role for role in _TEAM_AGENTS if role != ctx.agent_role)
                + (("knowledge",) if documentation_enabled(ctx.request_state) else ())
            ),
            direct_tools=(
                self._format_tool_catalog(
                    "verification",
                    blocked_mcp_tools=ctx.request_state.get(
                        "_mcp_blocked_tools", set()
                    ),
                    blocked_providers=ctx.request_state.get(
                        "_mcp_blocked_providers", set()
                    ),
                    allow_documentation=documentation_enabled(ctx.request_state),
                    selected_tools=(
                        set(ctx.request_state.get("_mcp_activated_tools", set()))
                        | {
                            name
                            for selected in ctx.request_state.get(
                                "_mcp_tool_selection", {}
                            ).values()
                            if isinstance(selected, (set, list, tuple))
                            for name in selected
                        }
                    ),
                )
                if may_research
                else (
                    "Final evidence review only; no additional research calls are allowed in this pass. "
                    "Assess the tool results already gathered. Do not reject a supported finding, "
                    "or report tool unavailability, just because you cannot make another call. "
                    "If evidence is insufficient, identify the specific unsupported claim and gap."
                )
            ),
            followups_remaining=followups_remaining,
            maximum_followups=self._maximum,
            tool_context=(
                shared_evidence(ctx.tool_calls_log)
                + (f"\n\n{manifest}" if manifest else "")
                + "\n\nEvidence checklist:\n"
                + investigation_summary(ctx.request_state)
            ),
            draft=draft,
        )
        try:
            research_tools = [
                tool
                for tool in getattr(self._agent, "tools", [])
                if may_research
                and knowledge_source_enabled(tool.name, ctx.request_state)
            ]
            raw = run_agent(
                self._agent.clone(tools=research_tools),
                message,
                request_state=ctx.request_state,
                tool_calls_log=ctx.tool_calls_log,
                progress_callback=ctx.progress_callback,
                max_turns=4 if research_tools else 1,
            )
            return parse_verdict(raw)
        except Exception as error:
            logger.warning("Response verification failed: %s", error)
            return {
                "is_correct": False,
                "status": "blocked",
                "blocker": f"Verification unavailable: {error}",
                "issues": ["Verification failed."],
                "next_investigations": [],
                "summary": "Verification unavailable.",
            }

    def _format_tool_catalog(
        self,
        agent_role: str,
        blocked_mcp_tools: set[str] | None = None,
        blocked_providers: set[str] | None = None,
        allow_documentation: bool = False,
        selected_tools: set[str] | None = None,
    ) -> str:
        tools = self._tool_catalog.get(agent_role, [])
        if not tools:
            if agent_role == "verification":
                return "Use discover_tools with focused keywords to load matching shared MCP tools."
            return "None"
        lines = []
        blocked = blocked_mcp_tools or set()
        for tool in tools:
            if agent_role == "verification" and selected_tools is not None:
                if (
                    tool.get("name") == "discover_tools"
                    or tool.get("name") not in selected_tools
                ):
                    continue
            if (
                is_external_documentation_tool(str(tool.get("name") or ""))
                and not allow_documentation
            ):
                continue
            if tool.get("name") in blocked or mcp_provider_for_tool(
                tool.get("name", "")
            ) in (blocked_providers or set()):
                continue
            schema = tool.get("args_schema") or {}
            properties = schema.get("properties") or {}
            required = set(schema.get("required") or [])
            arguments = ", ".join(
                f"{name}{'*' if name in required else ''}" for name in properties
            )
            lines.append(f"- {tool.get('name')}({arguments})")
        if agent_role == "verification":
            selected = "\n".join(lines) or "No MCP schemas are preselected."
            return (
                "Shared catalogue: use discover_tools with focused keywords to load permitted tools. "
                "Schemas already selected across the investigation:\n" + selected
            )
        return "\n".join(lines)
