import unittest
from types import SimpleNamespace
from unittest.mock import patch

from src.agents.agent_team import AgentTeam


class AgentTeamLearningTests(unittest.TestCase):
    def test_learning_evidence_tools_include_collaborating_agents(self):
        team = AgentTeam.__new__(AgentTeam)
        team._memory_enabled = True
        team._knowledge = {"core": SimpleNamespace(agent="knowledge-agent")}
        team._direct_tool_defs = {
            "core": [SimpleNamespace(name="repository_read_files")],
            "coralogix": [SimpleNamespace(name="query_coralogix_promql")],
            "deployment": [SimpleNamespace(name="eks_get_resource")],
        }

        with patch("src.agents.agent_team.schedule_background_learning_review") as schedule:
            team.schedule_learning_review("core", "What changed?", "Partial answer", [])

        evidence_tools = schedule.call_args.kwargs["evidence_tools"]
        self.assertIn("repository_read_files", evidence_tools)
        self.assertIn("query_coralogix_promql", evidence_tools)
        self.assertIn("eks_get_resource", evidence_tools)
        self.assertNotIn("read_investigation_evidence", evidence_tools)


if __name__ == "__main__":
    unittest.main()
