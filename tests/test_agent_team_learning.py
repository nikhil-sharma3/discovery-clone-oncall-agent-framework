import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from src.agents.agent_context import AgentContext
from src.agents.agent_team import AgentTeam
from src.agents.core_coordinator import CoreCoordinator
from src.agents.service_agent import ServiceAgent
from src.agents.tools.knowledge_search import (
    format_approved_learning_context,
    search_agentic,
    search_vector,
)


class AgentTeamLearningTests(unittest.TestCase):
    def test_planned_agent_prompt_scopes_checklist_and_shared_evidence(self):
        ctx = AgentContext(
            query="Investigate service alpha deployment memory.",
            agent_role="deployment",
            focused_task="Inspect service alpha deployment memory configuration.",
            request_state={
                "_investigations": {
                    "deployment": {"checks": [{"question": "alpha deployment"}]},
                    "launchdarkly": {"checks": [{"question": "beta flag"}]},
                }
            },
            tool_calls_log=[
                {
                    "tool": "repository_read_files",
                    "input": {"repo": "service-alpha", "path": "deployment.yaml"},
                    "output": "memory configuration for alpha deployment",
                },
                {
                    "tool": "ld_get_flag",
                    "input": {"flag": "beta-rollout"},
                    "output": "beta rollout is enabled",
                },
            ],
        )
        agent = ServiceAgent.__new__(ServiceAgent)
        agent._agent_key = "deployment"

        message = agent.build_user_message(ctx)

        self.assertIn("repository_read_files", message)
        self.assertNotIn("ld_get_flag", message)
        self.assertIn('"deployment"', message)
        self.assertNotIn('"launchdarkly"', message)

    def test_automatic_learning_search_uses_recent_user_turns(self):
        team = AgentTeam.__new__(AgentTeam)
        team._memory_enabled = True
        team._memory_db = object()
        team._llm = object()
        team._config = SimpleNamespace(knowledge_search_mode="vector")
        result = "## EKS query pattern\nlearning_id: learn-1\n\nUse the app label."

        with patch(
            "src.agents.agent_team.search_vector", return_value=result
        ) as search:
            context, known = team.search_approved_learnings(
                ["older turn", "latest turn", "latest turn"]
            )

        self.assertEqual(context, result)
        self.assertEqual(known, {"learn-1": "EKS query pattern"})
        self.assertEqual(search.call_args.args[1], ["older turn", "latest turn"])
        self.assertEqual(search.call_args.args[2:], (10, None))
        self.assertNotIn("category", search.call_args.kwargs)

    def test_automatic_search_uses_configured_agentic_picker(self):
        team = AgentTeam.__new__(AgentTeam)
        team._memory_enabled = True
        team._memory_db = object()
        team._llm = object()
        team._config = SimpleNamespace(
            knowledge_search_mode="agentic",
            llm=SimpleNamespace(knowledge_model_id="knowledge-model"),
        )

        with patch(
            "src.agents.agent_team.search_agentic", return_value="approved context"
        ) as search:
            context, _known = team.search_approved_learnings(["question"])

        self.assertEqual(context, "approved context")
        self.assertEqual(search.call_args.args[2:5], (["question"], 10, None))
        self.assertEqual(search.call_args.kwargs["picker_model_id"], "knowledge-model")
        self.assertNotIn("category", search.call_args.kwargs)

    def test_task_search_adds_relevant_results_without_repeating_request_results(self):
        team = AgentTeam.__new__(AgentTeam)
        team._memory_enabled = True
        team._memory_db = object()
        team._llm = object()
        team._config = SimpleNamespace(knowledge_search_mode="vector")

        def search(_queries, *, limit, vector_only):
            self.assertEqual(limit, 10)
            self.assertTrue(vector_only)
            return (
                "## Request result\nlearning_id: known-1\n\nAlready in context."
                "\n\n---\n\n"
                "## Deployment pattern\nlearning_id: task-2\n\nUse bounded pages."
            )

        team._search_approved_learnings = search
        state = {"known_learnings": {"known-1": "Request result"}}
        state["_approved_learning_context"] = (
            "## Request result\nlearning_id: known-1\n\nAlready in context."
        )

        result = team.search_task_learnings(
            "deployment", "Find recent binder pipeline executions", state
        )

        self.assertNotIn("Request result", result)
        self.assertIn("Use bounded pages.", result)
        self.assertEqual(
            state["_agent_known_learnings"]["deployment"]["task-2"],
            "Deployment pattern",
        )
        self.assertNotIn("task-2", state["known_learnings"])

    def test_task_learning_from_one_agent_is_not_hidden_from_another_agent(self):
        team = AgentTeam.__new__(AgentTeam)
        team._memory_enabled = True
        team._memory_db = object()
        team._llm = object()
        team._config = SimpleNamespace(knowledge_search_mode="vector")
        task_result = "## Shared pattern\nlearning_id: task-1\n\nReuse this pattern."

        def search(_queries, *, limit, vector_only):
            self.assertEqual(limit, 10)
            self.assertTrue(vector_only)
            return task_result

        team._search_approved_learnings = search
        state = {"known_learnings": {}}

        deployment_result = team.search_task_learnings(
            "deployment", "Check deployment history", state
        )
        coralogix_result = team.search_task_learnings(
            "coralogix", "Check memory trend", state
        )

        self.assertIn("Reuse this pattern.", deployment_result)
        self.assertIn("Reuse this pattern.", coralogix_result)
        self.assertIn("task-1", state["_agent_known_learnings"]["deployment"])
        self.assertIn("task-1", state["_agent_known_learnings"]["coralogix"])

    def test_task_learning_search_uses_domain_store_and_caches_result(self):
        team = AgentTeam.__new__(AgentTeam)
        team._memory_enabled = True
        team._memory_db = object()
        team._llm = object()
        team._config = SimpleNamespace(
            knowledge_search_mode="agentic",
            llm=SimpleNamespace(knowledge_model_id="knowledge-model"),
        )
        state = {"known_learnings": {}}
        result = "## Deployment pattern\nlearning_id: learn-1\n\nUse page cursors."

        with (
            patch("src.agents.agent_team.search_vector", return_value=result) as vector,
            patch("src.agents.agent_team.search_agentic") as agentic,
        ):
            first = team.search_task_learnings("deployment", "Find deployments", state)
            second = team.search_task_learnings("deployment", "Find deployments", state)

        self.assertEqual(first, result)
        self.assertEqual(second, result)
        self.assertEqual(vector.call_count, 1)
        self.assertTrue(
            all(
                call.args[1] == ["deployment: Find deployments"]
                and call.args[2:] == (10, None)
                for call in vector.call_args_list
            )
        )
        self.assertTrue(
            all("category" not in call.kwargs for call in vector.call_args_list)
        )
        agentic.assert_not_called()

    def test_task_search_keeps_full_content_for_available_relevant_learnings(self):
        team = AgentTeam.__new__(AgentTeam)
        team._memory_enabled = True
        team._memory_db = object()
        team._llm = object()
        team._config = SimpleNamespace(knowledge_search_mode="vector")
        result = "\n\n---\n\n".join(
            f"## Learning {index}\nlearning_id: learn-{index}\n\n" + ("x" * 5_000)
            for index in range(6)
        )
        team._search_approved_learnings = Mock(return_value=result)
        state = {"known_learnings": {}}

        context = team.search_task_learnings("deployment", "Find a deployment", state)

        self.assertGreater(len(context), 12_000)
        self.assertEqual(context.count("learning_id: "), 6)
        self.assertIn("learn-1", state["_agent_known_learnings"]["deployment"])
        self.assertIn("learn-4", state["_agent_known_learnings"]["deployment"])
        self.assertIn("learn-5", state["_agent_known_learnings"]["deployment"])

    def test_automatic_search_skips_when_memory_is_disabled(self):
        team = AgentTeam.__new__(AgentTeam)
        team._memory_enabled = False
        with patch("src.agents.agent_team.search_vector") as search:
            self.assertEqual(team.search_approved_learnings(["question"]), ("", {}))
        search.assert_not_called()

    def test_search_results_show_when_to_use_for_both_search_modes(self):
        entry = {
            "memory_id": "learn-1",
            "title": "EKS workload query",
            "content": "Filter pods by the workload app label.",
            "category": "deployment",
            "when_to_use": "When locating a workload's running image.",
            "similarity": 0.9,
        }
        memory = Mock()
        memory.search_knowledge.return_value = [entry]
        memory.list_learnings.return_value = ([entry], 1)

        vector = search_vector(memory, ["deployment image"], 5, None)
        agentic = search_agentic(
            memory, None, ["deployment image"], 5, None, picker_model_id="unused"
        )

        self.assertIn(entry["when_to_use"], vector)
        self.assertIn(entry["when_to_use"], agentic)

    def test_approved_learning_context_is_shared_with_agent_messages(self):
        ctx = AgentContext(
            query="Investigate a service issue",
            agent_role="core",
            request_state={
                "_approved_learning_context": "## Reusable query pattern\nUse app labels.",
                "known_learnings": {"learn-1": "Reusable query pattern"},
            },
        )
        agent = ServiceAgent.__new__(ServiceAgent)
        agent._agent_key = "deployment"

        message = agent.build_user_message(ctx)

        self.assertIn(
            "Relevant approved domain/architecture knowledge retrieved at request start",
            message,
        )
        self.assertIn(
            "verify revision-sensitive code",
            format_approved_learning_context(ctx.request_state),
        )
        self.assertIn("Use app labels.", message)

    def test_task_specific_learning_context_is_only_added_to_matching_agent(self):
        state = {
            "_approved_learning_context": "## General\nlearning_id: general-1\n\nGeneral method.",
            "_agent_approved_learning_context": {
                "deployment": "## Harness\nlearning_id: harness-1\n\nPage deployments by time."
            },
        }

        deployment_context = format_approved_learning_context(state, "deployment")
        coralogix_context = format_approved_learning_context(state, "coralogix")

        self.assertIn("Page deployments by time.", deployment_context)
        self.assertNotIn("Page deployments by time.", coralogix_context)

    def test_focused_request_is_rearranged_without_dropping_assignment(self):
        agent = ServiceAgent.__new__(ServiceAgent)
        agent._agent_key = "deployment"
        ctx = AgentContext(
            query=(
                "Original user question:\nInvestigate alpha.\n\n"
                "Focused task:\nVerify deployment history and image."
            ),
            agent_role="deployment",
            request_state={"query": "Investigate alpha."},
            focused_task="Verify deployment history",
            assignment="Verify deployment history and image.",
        )

        message = agent.build_user_message(ctx)

        self.assertIn("Original user question:\nInvestigate alpha.", message)
        self.assertIn("Focused task:\nVerify deployment history and image.", message)
        self.assertNotIn("Original user question:\nOriginal user question:", message)

    def test_core_collation_searches_knowledge_for_the_synthesis_task(self):
        team = SimpleNamespace(search_task_learnings=Mock(return_value=""))
        core = CoreCoordinator.__new__(CoreCoordinator)
        core._team = team
        core._agents = {"core": SimpleNamespace(collate=Mock(return_value="answer"))}
        ctx = AgentContext(
            query="Why did memory increase?",
            agent_role="core",
            request_state={},
        )

        self.assertEqual(core.collate(ctx, "findings"), "answer")

        team.search_task_learnings.assert_called_once_with(
            "core",
            "Synthesize the evidence and resolve material gaps for: Why did memory increase?",
            ctx.request_state,
        )

    def test_learning_evidence_tools_include_collaborating_agents(self):
        team = AgentTeam.__new__(AgentTeam)
        team._memory_enabled = True
        team._knowledge = {"core": SimpleNamespace(agent="knowledge-agent")}
        team._direct_tool_defs = {
            "core": [SimpleNamespace(name="repository_read_files")],
            "coralogix": [SimpleNamespace(name="query_coralogix_promql")],
            "deployment": [SimpleNamespace(name="eks_get_resource")],
        }

        with patch(
            "src.agents.agent_team.schedule_background_learning_review"
        ) as schedule:
            findings = [
                {
                    "id": "finding-1",
                    "status": "unreviewed",
                    "finding": "PComp uses a shared binder plugin cache.",
                }
            ]
            team.schedule_learning_review(
                "core",
                "What changed?",
                "Partial answer",
                [],
                shared_findings=findings,
            )

        evidence_tools = schedule.call_args.kwargs["evidence_tools"]
        self.assertIn("repository_read_files", evidence_tools)
        self.assertIn("query_coralogix_promql", evidence_tools)
        self.assertIn("eks_get_resource", evidence_tools)
        self.assertNotIn("read_investigation_evidence", evidence_tools)
        self.assertEqual(schedule.call_args.kwargs["shared_findings"], findings)


if __name__ == "__main__":
    unittest.main()
