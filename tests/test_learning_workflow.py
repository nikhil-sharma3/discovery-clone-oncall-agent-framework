import unittest

from src.agents.learning_workflow import (
    _successful_evidence,
)


class LearningWorkflowTests(unittest.TestCase):
    def test_evidence_can_come_from_any_agent_and_any_query_source(self):
        calls = [
            {"tool": "ld_get_flag", "input": {"project": "auth"}, "output": "flag enabled"},
            {"tool": "eks_get_resource", "input": {"namespace": "hs-core"}, "output": "replicas: 2"},
            {"tool": "coralogix_query_promql", "output": "Error: unavailable"},
            {"tool": "delegate_to_auth_services", "output": "The flag is enabled"},
        ]

        evidence = _successful_evidence(calls, {"ld_get_flag", "eks_get_resource", "coralogix_query_promql"})

        self.assertEqual([item["tool"] for item in evidence], ["ld_get_flag", "eks_get_resource"])


if __name__ == "__main__":
    unittest.main()
