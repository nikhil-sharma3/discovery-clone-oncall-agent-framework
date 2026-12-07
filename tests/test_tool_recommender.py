from types import SimpleNamespace
import unittest

from src.agents.tool_recommender import OnlineToolRecommender


def candidate(name, description):
    return SimpleNamespace(
        name=name,
        description=description,
        params_json_schema={
            "type": "object",
            "properties": {
                "trace_id": {"type": "string", "description": "Exact trace ID"}
            },
            "required": ["trace_id"],
        },
    )


class ToolRecommenderTests(unittest.TestCase):
    def test_ranks_registered_mcp_wrappers_and_learns_success_feedback(self):
        run = SimpleNamespace(
            request_state={"query": "Find the Coralogix trace for this trace ID"},
            collaboration_task="",
            tool_calls_log=[],
        )
        agent = SimpleNamespace(
            name="core",
            tools=[
                candidate(
                    "query_coralogix_nonprod_trace",
                    "Retrieve bounded Coralogix logs and spans by exact trace ID",
                ),
                candidate(
                    "github_search_code",
                    "Search source files in GitHub repositories",
                ),
            ],
        )
        recommender = OnlineToolRecommender()

        recommendation = recommender.recommend(run, agent)

        self.assertEqual(recommendation["tool"], "query_coralogix_nonprod_trace")
        self.assertEqual(recommendation["provider"], "coralogix")
        self.assertIn("trace_id: Exact trace ID", recommendation["required_inputs"])
        self.assertIn(
            "query_coralogix_nonprod_trace",
            run.request_state["_mcp_activated_tools"],
        )
        pending = run.request_state["_tool_recommendation_pending"]
        feedback = recommender.observe(
            pending, "query_coralogix_nonprod_trace", succeeded=True
        )
        self.assertTrue(feedback["accepted"])

        updated = recommender.recommend(run, agent)

        self.assertGreater(updated["observations"], 0)
        self.assertGreater(updated["probability"], recommendation["probability"])


if __name__ == "__main__":
    unittest.main()
