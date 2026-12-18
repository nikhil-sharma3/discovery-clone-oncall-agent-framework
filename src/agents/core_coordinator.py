from __future__ import annotations

import json
import logging
from dataclasses import replace
from typing import Any

from src.agents.agent_context import AgentContext, AgentRole
from src.agents.agent_routing_config import (
    AGENT_CATALOG,
    ALLOWED_KEYS,
    CORE_PLANNING_PROMPT,
    SERVICE_AGENT_PROMPTS,
)
from src.agents.identity_profile import (
    IDENTITY_AGENT_CATALOG,
    IDENTITY_TEAM,
    identity_agent_prompt,
    identity_planning_prompt,
)
from src.agents.service_agent import ServiceAgent
from src.agents.task_plan import TaskPlan, parse_plan, single_task_plan
from src.config import Config
from src.llm.progress import is_abort_error, is_job_cancelled, raise_if_cancelled

logger = logging.getLogger(__name__)


def _parse_plan_payload(raw: str) -> dict[str, Any]:
    """Extract the task-plan JSON object even when prose or fences surround it."""
    text = (raw or "").strip()
    try:
        parsed = json.loads(text)
        if isinstance(parsed, str):
            text = parsed.strip()
            parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass
    decoder = json.JSONDecoder()
    for index, char in enumerate(text):
        if char != "{":
            continue
        try:
            value, _ = decoder.raw_decode(text[index:])
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict) and isinstance(value.get("tasks"), list):
            return value
    raise ValueError("Planner response did not contain a valid tasks JSON object.")


class CoreCoordinator:
    def __init__(
        self,
        *,
        config: Config,
        llm: Any,
        team: Any,
    ):
        self._config = config
        self._llm = llm
        self._team = team
        self._agents: dict[AgentRole, ServiceAgent] = {
            key: self._create_agent(key) for key in ALLOWED_KEYS
        }
        for key, agent in self._agents.items():
            agent.set_tools(
                self._team.service_agent_tools(key, service_agents=self._agents)
            )
        self._team.connect_knowledge_agents(self._agents)
        self._identity_agents: dict[AgentRole, ServiceAgent] = {
            key: self._create_identity_agent(key) for key in ALLOWED_KEYS
        }
        for key, agent in self._identity_agents.items():
            agent.set_tools(
                self._team.service_agent_tools(
                    key, service_agents=self._identity_agents
                )
            )

    def _create_agent(
        self,
        key: AgentRole,
        service_agents: dict[AgentRole, ServiceAgent] | None = None,
    ) -> ServiceAgent:
        tools = self._team.service_agent_tools(key, service_agents=service_agents)
        system_prompt = SERVICE_AGENT_PROMPTS[key]
        agent = ServiceAgent(
            config=self._config,
            agent_key=key,
            system_prompt_base=system_prompt,
            tools=tools,
        )
        logger.info(
            "[core_coordinator] created agent key=%s type=%s tools=%d",
            key,
            type(agent).__name__,
            len(tools),
        )
        return agent

    def _create_identity_agent(self, key: AgentRole) -> ServiceAgent:
        return ServiceAgent(
            config=self._config,
            agent_key=f"identity_{key}",
            system_prompt_base=identity_agent_prompt(key, SERVICE_AGENT_PROMPTS[key]),
            tools=self._team.service_agent_tools(key),
        )

    def plan(self, query: str, *, ctx: AgentContext) -> TaskPlan:
        raise_if_cancelled(ctx.request_state)
        try:
            identity = ctx.request_state.get("team") == IDENTITY_TEAM
            planner = (
                self._identity_agents["core"] if identity else self._agents["core"]
            )
            planner_instructions = (
                identity_planning_prompt(CORE_PLANNING_PROMPT)
                if identity
                else CORE_PLANNING_PROMPT
            )
            catalog = IDENTITY_AGENT_CATALOG if identity else AGENT_CATALOG
            raw = planner.plan_tasks(
                ctx,
                instructions=planner_instructions
                + "\nAgent catalog:\n"
                + json.dumps(catalog),
                tools=self._team.core_planning_tools(),
                max_turns=self._config.agent_max_turns,
                maximum_tasks=self._config.core_max_tasks,
            )
            parsed = _parse_plan_payload(raw)
            return parse_plan(parsed, maximum=self._config.core_max_tasks)
        except Exception as error:
            if is_abort_error(error) or is_job_cancelled(ctx.request_state):
                raise
            logger.warning(
                "Task planning failed (%s); assigning one CORE investigation",
                type(error).__name__,
            )
            return single_task_plan(
                "core",
                "Interpret the full question and thread context; investigate or delegate as needed.",
            )

    def execute_plan(self, ctx: Any, plan: TaskPlan) -> str:
        from src.agents.task_plan import execute_plan

        agents = (
            self._identity_agents
            if ctx.request_state.get("team") == IDENTITY_TEAM
            else self._agents
        )
        if len(plan.tasks) > 1 or plan.tasks[0].agent != "core":
            ctx = replace(
                ctx,
                progress_review_tool=agents["core"].progress_review_tool(ctx, plan),
            )
        raise_if_cancelled(ctx.request_state)
        result = execute_plan(
            ctx,
            plan,
            agents=agents,
            config=self._config,
            learning_search=self._team.search_task_learnings,
        )
        raise_if_cancelled(ctx.request_state)
        return result

    def follow_up(self, ctx: Any) -> str:
        agents = (
            self._identity_agents
            if ctx.request_state.get("team") == IDENTITY_TEAM
            else self._agents
        )
        return agents["core"].run(ctx)

    def get_info(self) -> dict:
        return self._agents["core"].get_info()

    def collate(self, ctx: Any, draft: str) -> str:
        raise_if_cancelled(ctx.request_state)
        identity = ctx.request_state.get("team") == IDENTITY_TEAM
        self._team.search_task_learnings(
            "core",
            f"Synthesize the evidence and resolve material gaps for: {ctx.query}",
            ctx.request_state,
        )
        raise_if_cancelled(ctx.request_state)
        agents = self._identity_agents if identity else self._agents
        return agents["core"].collate(ctx, draft)
