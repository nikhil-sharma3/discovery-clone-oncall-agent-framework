import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from src.agents.agent_context import AgentContext
from src.agents.agent_team import AgentTeam
from src.agents.service_agent import ServiceAgent
from src.agents.tools.knowledge_search import (
    format_approved_learning_context,
    search_agentic,
    search_vector,
)


class AgentTeamLearningTests(unittest.TestCase):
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
        self.assertEqual(search.call_args.args[2:], (5, None))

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
        self.assertEqual(search.call_args.args[2:5], (["question"], 5, None))
        self.assertEqual(search.call_args.kwargs["picker_model_id"], "knowledge-model")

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

        message = agent.build_user_message(ctx)

        self.assertIn(
            "Approved reusable knowledge retrieved at investigation start", message
        )
        self.assertIn(
            "verify revision-sensitive code",
            format_approved_learning_context(ctx.request_state),
        )
        self.assertIn("Use app labels.", message)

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
