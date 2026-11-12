import unittest

from pydantic import ValidationError

from src.agents.agent_router import AgentRouter
from src.agents.tools.auth_context import AuthContextArgs, create_auth_context_tools
from src.agents.tools.remote_mcp_tools import SERVICE_REPOSITORIES
from src.integrations.read_only_mcp_client import _validate_scope


class AuthContextTests(unittest.TestCase):
    def setUp(self):
        self.tool = create_auth_context_tools()[0]

    def test_dummy_service_routes_to_auth_and_is_readable_across_relevant_roles(self):
        for name in ("seceng-gateway-dummy-service", "gateway-dummy-service", "dummy service"):
            self.assertEqual(AgentRouter._route_by_clear_ownership("Explain " + name), "auth_services")
        for role in ("auth_services", "core", "deployment"):
            self.assertIsNone(
                _validate_scope(
                    "github",
                    "get_file_contents",
                    {
                        "owner": "hotstar",
                        "repo": "seceng-gateway-dummy-service",
                        "path": "src/main/go/com/hotstar/app/main.go",
                    },
                    set(SERVICE_REPOSITORIES[role]),
                )
            )
        self.assertEqual(
            AgentRouter._route_by_clear_ownership("What image is deployed for gateway-dummy-service in QA?"), "deployment"
        )

    def test_selected_topics_only_and_no_duplicate_sections(self):
        text = self.tool.invoke({"topics": ["tenants", "tenants", "token_refresh"]})
        self.assertEqual(text.count("Topic: tenants"), 1)
        self.assertIn("Cricinfo", text)
        self.assertIn("RegenerateToken", text)
        self.assertNotIn("Topic: deployment", text)
        self.assertIn("not current runtime evidence", text)

    def test_unknown_topics_cannot_read_arbitrary_local_paths(self):
        for topics in ([], ["../../.env"], ["unregistered"], ["enrichment"] * 4):
            with self.assertRaises(ValidationError):
                self.tool.invoke({"topics": topics})

    def test_every_advertised_topic_is_packaged_and_readable(self):
        schema = AuthContextArgs.model_json_schema()
        topics = schema["properties"]["topics"]["items"]["enum"]
        for topic in topics:
            result = self.tool.invoke({"topics": [topic]})
            self.assertIn(f"Topic: {topic}", result)
            self.assertGreater(len(result), 500)


if __name__ == "__main__":
    unittest.main()
