import base64
import json
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

from pydantic import BaseModel

from src.agents.tools.github_read_tools import (
    create_github_read_tools,
    pat_first_github_tools,
)
from src.agents.tools.repository_tools import (
    cached_sourcebot_range,
    create_repository_tools,
    remember_github_file,
)
from src.agents.tools.tool_def import ToolDef
from src.integrations.github_read_client import GitHubReadClient
from src.llm.evidence_compaction import evidence_slice
from src.llm.run_context import AgentRunContext, current_request_context


class GitHubPatPriorityTests(unittest.TestCase):
    def setUp(self):
        self.context = AgentRunContext()
        token = current_request_context.set(self.context)
        self.addCleanup(current_request_context.reset, token)
        self.reader = SimpleNamespace(
            _token="fixture-token",
            repository=Mock(
                return_value="successfully downloaded text file (SHA: abc123)\nFull PAT file"
            ),
            search=Mock(),
        )
        self.mcp = Mock(
            return_value="successfully downloaded text file (SHA: abc123)\nMCP fallback file"
        )

    def tools(self, cache=None):
        return {
            tool.name: tool
            for tool in create_repository_tools(
                [SimpleNamespace(name="github_get_file_contents", invoke=self.mcp)],
                cache,
                github_reader=self.reader,
            )
        }

    def read(self, tools, pattern=""):
        return tools["repository_read_files"].invoke(
            {
                "files": [
                    {
                        "repo": "um-token-validator",
                        "path": "app/config.go",
                        "pattern": pattern,
                    }
                ]
            }
        )

    def test_cache_remains_first_then_pat_before_mcp(self):
        cache = SimpleNamespace(
            resolve=Mock(return_value="a" * 40),
            read_file=Mock(return_value=("Local file", "blob")),
        )
        self.assertIn("Local file", self.read(self.tools(cache)))
        self.reader.repository.assert_not_called()
        self.mcp.assert_not_called()
        self.context.request_state.clear()
        tools = self.tools()
        self.assertIn("Full PAT file", self.read(tools))
        self.assertIn("Full PAT file", self.read(tools))
        self.reader.repository.assert_called_once()
        self.mcp.assert_not_called()

    def test_external_owner_uses_github_mcp_without_local_cache_or_pat(self):
        search = Mock(return_value='{"items":[{"path":"src/retry.go"}]}')
        read = Mock(
            return_value="successfully downloaded text file (SHA: abc123)\nfunc Retry() {}"
        )
        cache = SimpleNamespace(
            resolve=Mock(
                side_effect=AssertionError("external repo touched local cache")
            )
        )
        tools = {
            tool.name: tool
            for tool in create_repository_tools(
                [
                    SimpleNamespace(name="github_search_code", invoke=search),
                    SimpleNamespace(name="github_get_file_contents", invoke=read),
                ],
                cache,
                github_reader=self.reader,
            )
        }

        result = tools["repository_search"].invoke(
            {"repo": "other-org/hs-launchdarkly-golib", "query": "Retry"}
        )
        self.assertIn("src/retry.go", result)
        self.assertIn(
            "repo:other-org/hs-launchdarkly-golib", search.call_args.args[0]["query"]
        )
        file_result = tools["repository_read_files"].invoke(
            {
                "files": [
                    {
                        "repo": "github.com/other-org/hs-launchdarkly-golib",
                        "path": "src/retry.go",
                    }
                ]
            }
        )
        self.assertIn("func Retry", file_result)
        self.assertEqual(read.call_args.args[0]["owner"], "other-org")
        self.assertEqual(read.call_args.args[0]["repo"], "hs-launchdarkly-golib")
        self.reader.search.assert_not_called()
        self.reader.repository.assert_not_called()
        cache.resolve.assert_not_called()

    def test_dependency_pat_fallback_and_sourcebot_range_share_full_file(self):
        sha = "a" * 40
        entry = dict(repo="hs-launchdarkly-golib", ref=sha, path="v2/pkg/init.go")
        tools = self.tools()
        self.assertIn(
            "Full PAT file", tools["repository_read_files"].invoke({"files": [entry]})
        )
        self.reader.repository.assert_called_once()
        self.mcp.assert_not_called()
        self.assertIn("1: Full PAT file", cached_sourcebot_range(dict(entry, limit=1)))
        self.assertIsNone(cached_sourcebot_range(dict(entry, ref="b" * 40)))
        direct = dict(
            repo=entry["repo"], path="v2/pkg/manager.go", sha=sha, owner="hotstar"
        )
        remember_github_file(
            direct, "successfully downloaded text file (SHA: abc123)\nfirst\nsecond"
        )
        self.assertIn(
            "2: second",
            cached_sourcebot_range(dict(entry, path=direct["path"], offset=2, limit=1)),
        )

    def test_pat_file_404_skips_future_pat_calls_only_when_repository_probe_denied(
        self,
    ):
        for repo_status in (200, 404):
            with self.subTest(repo_status=repo_status):
                self.context.request_state.clear()
                client = GitHubReadClient("fixture")
                missing = Mock(status_code=404)
                missing.iter_content.return_value = [b'{"message": "Not Found"}']
                probe = MagicMock()
                probe.__enter__.return_value.status_code = repo_status
                client._get = Mock(side_effect=[missing, probe, missing])
                path = "/repos/hotstar/hs-launchdarkly-golib/contents/"
                for filename in ("missing.go", "another.go"):
                    with self.assertRaises(ValueError):
                        client.request(path + filename)
                self.assertEqual(client._get.call_count, 2 if repo_status == 404 else 3)

    def test_full_files_bypass_mcp_tool_payload_limit_and_keep_later_lines(self):
        self.reader.repository.return_value = (
            "successfully downloaded text file (SHA: abc123)\n"
            + "line\n" * 30000
            + "important final config"
        )
        result = self.read(self.tools(), pattern="important final config")
        self.assertIn("important final config", result)
        self.assertIn("fully cached", result)
        self.mcp.assert_not_called()

    def test_pat_failure_falls_back_once_and_retains_original_failure(self):
        self.reader.repository.side_effect = ValueError("PAT HTTP 403")
        self.assertIn("MCP fallback file", self.read(self.tools()))
        self.mcp.assert_called_once()
        self.assertTrue(
            any(
                call["tool"] == "github_pat_get_file_contents"
                and "403" in call["output"]
                for call in self.context.tool_calls_log
            )
        )

    def test_advertised_mcp_names_are_overlaid_pat_first(self):
        class Args(BaseModel):
            repo: str
            sha: str

        mcp = Mock(return_value="MCP")
        original = ToolDef(
            name="github_get_commit",
            description="Read commit",
            func=mcp,
            args_schema=Args,
        )
        self.reader.named = Mock(return_value="PAT commit")
        tool = pat_first_github_tools([original], self.reader)[0]
        self.assertEqual(
            tool.invoke({"repo": "um-token-validator", "sha": "a" * 40}), "PAT commit"
        )
        mcp.assert_not_called()
        self.reader.named.side_effect = ValueError("PAT unavailable")
        self.assertIn(
            "MCP", tool.invoke({"repo": "um-token-validator", "sha": "a" * 40})
        )
        mcp.assert_called_once()
        mcp.return_value = "Error: MCP unavailable"
        self.assertTrue(
            tool.invoke({"repo": "um-token-validator", "sha": "a" * 40}).startswith(
                "Error:"
            )
        )

    def test_large_metadata_is_retrievable_and_hooks_config_is_redacted(self):
        self.reader.read_resource = Mock(
            return_value=("prefix " + "x" * 18000 + "last complete detail", True)
        )
        tool = create_github_read_tools(self.reader, [])[0]
        result = json.loads(
            tool.invoke(
                {"repo": "um-token-validator", "resource": "pull_request", "number": 1}
            )
        )
        self.assertTrue(result["has_next_page"])
        self.assertTrue(result["excerpt_shortened"])
        self.assertIn(
            "last complete detail",
            evidence_slice(
                self.context.request_state,
                result["evidence_id"],
                pattern="last complete detail",
            ),
        )
        self.reader.read_resource.return_value = (
            json.dumps([{"id": 1, "config": {"secret": "DO-NOT-EXPOSE"}}]),
            False,
        )
        tool.invoke({"repo": "um-token-validator", "resource": "hooks"})
        self.assertNotIn("DO-NOT-EXPOSE", str(self.context.request_state))

    def test_missing_pat_does_not_make_anonymous_api_request_before_mcp(self):
        reader = GitHubReadClient("")
        mcp = SimpleNamespace(
            name="github_get_commit", invoke=Mock(return_value="MCP commit")
        )
        tool = create_github_read_tools(reader, [mcp])[0]
        with patch("src.integrations.github_actions_read_client.requests.get") as get:
            self.assertIn(
                "MCP commit",
                tool.invoke({"repo": "um-token-validator", "resource": "commit"}),
            )
        get.assert_not_called()

    def test_direct_file_reads_keep_complete_content_and_get_only(self):
        data = {
            "type": "file",
            "sha": "a" * 40,
            "encoding": "base64",
            "content": base64.b64encode(b"complete source").decode(),
        }
        response = SimpleNamespace(
            status_code=200,
            headers={},
            iter_content=lambda _: iter([json.dumps(data).encode()]),
            close=Mock(),
        )
        with patch(
            "src.integrations.github_actions_read_client.requests.get",
            return_value=response,
        ) as get:
            result = GitHubReadClient("fixture-token").repository(
                "get_file_contents",
                {
                    "owner": "hotstar",
                    "repo": "um-token-validator",
                    "path": "app/config.go",
                    "sha": "b" * 40,
                },
            )
        self.assertIn("complete source", result)
        self.assertEqual(get.call_args.kwargs["params"]["ref"], "b" * 40)
        self.assertFalse(get.call_args.kwargs["allow_redirects"])

    def test_list_filters_are_preserved_in_direct_reads(self):
        client = GitHubReadClient("fixture-token")
        client.request = Mock(return_value=(b"[]", False))
        client.named(
            "github_list_pull_requests",
            {
                "owner": "hotstar",
                "repo": "um-token-validator",
                "state": "closed",
                "base": "master",
            },
        )
        self.assertEqual(client.request.call_args.args[1]["state"], "closed")
        self.assertEqual(client.request.call_args.args[1]["base"], "master")
        client.request.assert_called_once()
