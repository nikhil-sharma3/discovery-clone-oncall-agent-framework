from __future__ import annotations

import json
import logging
from typing import Any

from src.agents.agent_context import AgentContext, AgentRole
from src.agents.agent_routing_config import AGENT_CATALOG, ALLOWED_KEYS, ROUTING_PROMPT, SERVICE_AGENT_PROMPTS
from src.agents.service_agent import ServiceAgent
from src.agents.task_plan import TaskPlan, parse_plan, single_task_plan
from src.config import Config
from src.llm.agent_runtime import run_agent
from src.llm.agents_provider import build_agent

logger = logging.getLogger(__name__)


class AgentRouter:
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
        self._agents: dict[AgentRole, ServiceAgent] = {key: self._create_agent(key) for key in ALLOWED_KEYS}
        for key, agent in self._agents.items():
            agent.set_tools(self._team.service_agent_tools(key, service_agents=self._agents))
        self._team.connect_knowledge_agents(self._agents)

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
            "[router] created agent key=%s type=%s tools=%d",
            key,
            type(agent).__name__,
            len(tools),
        )
        return agent

    def plan(self, query: str, forced_role: AgentRole | None = None, *, ctx: AgentContext) -> TaskPlan:
        if forced_role is not None:
            return single_task_plan(forced_role, "Answer the user's question using the supplied thread context.")
        try:
            planner = build_agent(
                name="routing",
                instructions=ROUTING_PROMPT + "\nAgent catalog:\n" + json.dumps(AGENT_CATALOG),
                model=self._config.llm.routing_model_id,
                tools=self._team.router_tools(),
                reasoning_effort=self._config.llm.reasoning_effort,
            )
            raw = run_agent(
                planner, (query or "") + f"\nAssign at most {self._config.router_max_tasks} focused tasks.",
                request_state=ctx.request_state, tool_calls_log=ctx.tool_calls_log,
                progress_callback=ctx.progress_callback, max_turns=self._config.router_max_turns,
            )
            parsed = json.loads(raw)
            return parse_plan(parsed, maximum=self._config.router_max_tasks)
        except Exception as error:
            logger.warning("Task planning failed (%s); assigning one CORE investigation", type(error).__name__)
            return single_task_plan(
                "core", "Interpret the full question and thread context; investigate or delegate as needed."
            )

    def execute_plan(self, ctx: Any, plan: TaskPlan) -> str:
        from src.agents.task_plan import execute_plan
        return execute_plan(ctx, plan, agents=self._agents, config=self._config)

    def follow_up(self, ctx: Any) -> str:
        return self._agents["core"].run(ctx)

    def get_info(self) -> dict:
        return self._agents["core"].get_info()

    def collate(self, ctx: Any, draft: str) -> str:
        return self._agents["core"].collate(ctx, draft)
