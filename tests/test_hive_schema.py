import unittest
from unittest.mock import MagicMock, patch

import requests
from pydantic import ValidationError

from src.agents.tools.hive_schema import create_hive_schema_tools
from src.config import Config, HiveCdnTarget
from src.integrations.hive_schema_client import HiveSchemaClient
from tests.config_support import settings_env

URL = "https://cdn.graphql-hive.com/artifacts/v1/b80704fc-b7ee-4116-b834-56251965d598/supergraph"
TOKEN = "test-secret-not-for-output"
SDL = """schema @link(url: "https://specs.apollo.dev/join/v0.3") { query: Query }
enum join__Graph {
  CONTENT @join__graph(name: "cdds", url: "http://content/graphql")
  USERS @join__graph(name: "umdds", url: "http://users/graphql")
}
type Query {
  content(id: ID!): Content @join__field(graph: CONTENT)
}
type Content @join__type(graph: CONTENT) {
  id: ID!
}
"""


def response(body=SDL.encode(), status=200):
    result = MagicMock()
    result.status_code = status
    result.iter_content.return_value = [body]
    result.__enter__.return_value = result
    return result


class HiveSchemaTests(unittest.TestCase):
    def client(self, **kwargs):
        return HiveSchemaClient({"dev": HiveCdnTarget(URL, TOKEN)}, **kwargs)

    def test_configured_trusted_ca_is_used_without_disabling_verification(self):
        with patch(
            "src.integrations.hive_schema_client.requests.get", return_value=response()
        ) as get:
            self.client(ca_bundle=".local-certs/hive-ca-bundle.pem").get("dev")
        self.assertEqual(
            get.call_args.kwargs["verify"], ".local-certs/hive-ca-bundle.pem"
        )

    def test_get_is_authenticated_read_only_cached_and_no_redirects(self):
        client = self.client()
        with patch(
            "src.integrations.hive_schema_client.requests.get", return_value=response()
        ) as get:
            first = client.get("dev")
            self.assertIs(first, client.get("dev"))
        get.assert_called_once_with(
            URL,
            headers={"X-Hive-CDN-Key": TOKEN},
            timeout=(5, 20),
            allow_redirects=False,
            stream=True,
            verify=True,
        )
        self.assertEqual(len(first.sha256), 64)
        self.assertNotIn(TOKEN, repr(first))
        self.assertNotIn(TOKEN, repr(HiveCdnTarget(URL, TOKEN)))

    def test_environment_credentials_do_not_cross_targets(self):
        client = HiveSchemaClient(
            {"dev": HiveCdnTarget(URL, "dev-key"), "qa": HiveCdnTarget(URL, "qa-key")}
        )
        with patch(
            "src.integrations.hive_schema_client.requests.get", return_value=response()
        ) as get:
            client.get("dev")
            client.get("qa")
        self.assertEqual(
            [c.kwargs["headers"]["X-Hive-CDN-Key"] for c in get.call_args_list],
            ["dev-key", "qa-key"],
        )

    def test_cache_expires_and_failed_download_is_not_cached(self):
        client = self.client(cache_seconds=0)
        with patch(
            "src.integrations.hive_schema_client.requests.get",
            side_effect=[response(status=401), response(), response()],
        ) as get:
            with self.assertRaisesRegex(ValueError, "HTTP 401"):
                client.get("dev")
            client.get("dev")
            client.get("dev")
        self.assertEqual(get.call_count, 3)

    def test_credential_cannot_be_sent_to_an_arbitrary_url(self):
        for url in [
            "http://cdn.graphql-hive.com/artifacts/v1/x/supergraph",
            "https://evil.example/supergraph",
            URL + "?token=x",
            URL + "#fragment",
            URL.replace("cdn.graphql-hive.com", "user@cdn.graphql-hive.com"),
            URL.replace("supergraph", "other"),
        ]:
            client = HiveSchemaClient({"dev": HiveCdnTarget(url, TOKEN)})
            with patch("src.integrations.hive_schema_client.requests.get") as get:
                with self.assertRaisesRegex(ValueError, "HTTPS supergraph"):
                    client.get("dev")
                get.assert_not_called()

    def test_missing_access_and_tls_failures_are_specific_and_do_not_echo_credentials(
        self,
    ):
        tool = create_hive_schema_tools(HiveSchemaClient({}))[0]
        self.assertIn("not configured", tool.invoke({"environment": "dev"}))
        tool = create_hive_schema_tools(self.client())[0]
        with patch(
            "src.integrations.hive_schema_client.requests.get",
            side_effect=requests.exceptions.SSLError(TOKEN),
        ):
            result = tool.invoke({"environment": "dev"})
        self.assertIn("TLS certificate verification", result)
        self.assertNotIn(TOKEN, result)
        with patch(
            "src.integrations.hive_schema_client.requests.get",
            return_value=response(TOKEN.encode(), status=403),
        ):
            result = tool.invoke({"environment": "dev"})
        self.assertIn("HTTP 403", result)
        self.assertNotIn(TOKEN, result)

    def test_non_schema_and_oversized_download_are_rejected(self):
        for body in (b"<html>not a graph</html>", b"\xff"):
            with patch(
                "src.integrations.hive_schema_client.requests.get",
                return_value=response(body),
            ):
                with self.assertRaises(ValueError):
                    self.client().get("dev")
        with (
            patch("src.integrations.hive_schema_client.MAX_SCHEMA_BYTES", 10),
            patch(
                "src.integrations.hive_schema_client.requests.get",
                return_value=response(),
            ),
        ):
            with self.assertRaisesRegex(ValueError, "size limit"):
                self.client().get("dev")

    def test_schema_tool_returns_targeted_evidence_not_full_schema(self):
        tool = create_hive_schema_tools(self.client())[0]
        with patch(
            "src.integrations.hive_schema_client.requests.get", return_value=response()
        ):
            overview = tool.invoke({"environment": "dev"})
            match = tool.invoke(
                {"environment": "dev", "query": "content(id", "max_lines": 4}
            )
            exact = tool.invoke({"environment": "dev", "start_line": 7, "max_lines": 1})
        self.assertIn("cdds", overview)
        self.assertIn("SHA256:", match)
        self.assertIn("Literal matches: 1", match)
        self.assertIn("7:   content(id", exact)
        self.assertNotIn("10:   id", exact)
        for output in (overview, match, exact):
            self.assertNotIn(TOKEN, output)
            self.assertIn("does not prove", output)
        with self.assertRaises(ValidationError):
            tool.invoke({"environment": "other"})
        with self.assertRaises(ValidationError):
            tool.invoke({"environment": "dev", "max_lines": 1000})

    def test_urls_and_tokens_load_from_environment(self):
        with settings_env({"HIVE_CDN_DEV": TOKEN, "HIVE_CDN_DEV_URL": URL}, clear=True):
            config = Config.load()
        self.assertEqual(config.hive_cdn["dev"].url, URL)
        self.assertEqual(config.hive_cdn["dev"].token, TOKEN)
        self.assertEqual(len(config.hive_cdn), 6)
