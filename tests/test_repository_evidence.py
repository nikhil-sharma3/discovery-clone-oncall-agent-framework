import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from src.agents.tool_selection import select_mcp_tool_names
from src.agents.tools.repository_tools import create_repository_tools
from src.llm.run_context import AgentRunContext, current_request_context


class RepositoryEvidence(unittest.TestCase):
    def setUp(self):
        self.ctx = AgentRunContext()
        self.token = current_request_context.set(self.ctx)
        self.github = Mock(
            return_value="successfully downloaded text file (SHA: abc123)\n"
            + "\n".join(f"line {i}" for i in range(1, 301))
        )
        self.grep = Mock(return_value="Results truncated. Found 20 matches")
        self.search = Mock(return_value='[{"path":"app/config.go"}]')
        self.tools = {
            t.name: t
            for t in create_repository_tools(
                [
                    SimpleNamespace(
                        name="github_get_file_contents", invoke=self.github
                    ),
                    SimpleNamespace(name="sourcebot_grep", invoke=self.grep),
                    SimpleNamespace(name="github_search_code", invoke=self.search),
                ]
            )
        }

    def tearDown(self):
        current_request_context.reset(self.token)

    def read(self, **kwargs):
        return self.tools["repository_read_files"].invoke(
            {
                "files": [
                    {"repo": "um-token-validator", "path": "app/config.go", **kwargs}
                ]
            }
        )

    def test_default_schema_selection_uses_cache_aware_tools(self):
        names = list(self.tools) + [
            "github_get_file_contents",
            "github_search_code",
            "sourcebot_read_file",
            "sourcebot_grep",
        ]
        selected = select_mcp_tool_names(
            "Enable proxy state enrichment for new platform", names
        )
        self.assertIn("repository_search", selected)
        self.assertIn("repository_read_files", selected)
        self.assertNotIn("sourcebot_read_file", selected)
        self.assertNotIn("github_get_file_contents", selected)
        self.assertEqual(
            selected, select_mcp_tool_names("Use sourcebot_read_file", names)
        )

    def test_overlapping_ranges_and_pattern_share_one_github_download(self):
        self.assertIn("10: line 10", self.read(start_line=10, end_line=30))
        self.assertIn("25: line 25", self.read(start_line=25, end_line=40))
        self.assertIn("90: line 90", self.read(pattern="line 90"))
        self.github.assert_called_once()

    def test_cache_shared_across_agents_not_investigations(self):
        self.read()
        other = AgentRunContext(request_state=self.ctx.request_state)
        token = current_request_context.set(other)
        try:
            self.read(start_line=50, end_line=80)
        finally:
            current_request_context.reset(token)
        self.github.assert_called_once()
        token = current_request_context.set(AgentRunContext())
        try:
            self.read()
        finally:
            current_request_context.reset(token)
        self.assertEqual(self.github.call_count, 2)

    def test_different_refs_cannot_share_file_content(self):
        self.read(ref="first")
        self.read(ref="second")
        self.assertEqual(self.github.call_count, 2)

    def test_search_uses_scoped_github_first(self):
        output = self.tools["repository_search"].invoke(
            {"repo": "um-token-validator", "query": "enabled_platforms", "path": "wiki"}
        )
        self.assertIn("GitHub search identified files", output)
        q = self.search.call_args.args[0]["query"]
        self.assertIn("repo:hotstar/um-token-validator", q)
        self.assertIn("path:wiki", q)
        self.grep.assert_not_called()

    def test_incomplete_github_search_with_paths_does_not_fall_back(self):
        self.search.return_value = (
            '{"incomplete_results":true,"items":[{"path":"app/config.go"}]}'
        )
        output = self.tools["repository_search"].invoke(
            {"repo": "um-token-validator", "query": "enabled_platforms"}
        )
        self.assertIn("identified files", output)
        self.grep.assert_not_called()

    def test_search_uses_cached_current_code_before_remote_search(self):
        self.read()
        output = self.tools["repository_search"].invoke(
            {"repo": "um-token-validator", "query": "line 90"}
        )
        self.assertIn("zero new provider calls", output)
        self.grep.assert_not_called()
        self.search.assert_not_called()

    def test_empty_github_search_uses_sourcebot_afterwards(self):
        order = []
        self.search.side_effect = lambda args: (
            order.append("github") or '{"items":[],"total_count":0}'
        )
        self.grep.side_effect = lambda args: (
            order.append("sourcebot") or "Found 1 match in wiki/configuration.md"
        )
        output = self.tools["repository_search"].invoke(
            {"repo": "um-token-validator", "query": "enabled_platforms", "path": "wiki"}
        )
        self.assertEqual(order, ["github", "sourcebot"])
        self.assertIn("Sourcebot fallback executed", output)
        self.assertEqual(self.grep.call_args.args[0]["path"], "wiki")

    def test_github_error_falls_back_once_and_reuses_search_across_agents(self):
        self.search.return_value = "MCP tool reported an error: unavailable"
        args = {"repo": "um-token-validator", "query": "enabled_platforms", "path": "."}
        first = self.tools["repository_search"].invoke(args)
        token = current_request_context.set(
            AgentRunContext(request_state=self.ctx.request_state)
        )
        try:
            second = self.tools["repository_search"].invoke({**args, "path": "./"})
        finally:
            current_request_context.reset(token)
        self.assertEqual(first, second)
        self.search.assert_called_once()
        self.grep.assert_called_once()
        self.assertNotIn("path:.", self.search.call_args.args[0]["query"])
        self.assertNotIn("path", self.grep.call_args.args[0])

    def test_root_path_does_not_hide_cached_files(self):
        self.read()
        output = self.tools["repository_search"].invoke(
            {"repo": "um-token-validator", "query": "line 90", "path": "."}
        )
        self.assertIn("zero new provider calls", output)
        self.search.assert_not_called()
        self.grep.assert_not_called()

    def test_without_sourcebot_search_returns_github_result(self):
        self.search.return_value = '{"items":[],"total_count":0}'
        tools = {
            t.name: t
            for t in create_repository_tools(
                [
                    SimpleNamespace(
                        name="github_get_file_contents", invoke=self.github
                    ),
                    SimpleNamespace(name="github_search_code", invoke=self.search),
                ]
            )
        }
        output = tools["repository_search"].invoke(
            {"repo": "um-token-validator", "query": "missing"}
        )
        self.assertIn("No Sourcebot fallback is configured", output)
        self.search.assert_called_once()

    def test_new_cached_evidence_takes_precedence_over_old_index_result(self):
        self.tools["repository_search"].invoke(
            {"repo": "um-token-validator", "query": "line 90"}
        )
        self.read()
        output = self.tools["repository_search"].invoke(
            {"repo": "um-token-validator", "query": "line 90"}
        )
        self.assertIn("zero new provider calls", output)
        self.search.assert_called_once()

    def test_directory_response_never_cached_as_file(self):
        self.github.return_value = '[{"name":"app","type":"dir"}]'
        output = self.read()
        self.assertIn("not a complete text file", output)
        self.assertEqual(self.ctx.request_state["_repository_files"], {})

    def test_missing_wiki_router_is_not_downloaded_again(self):
        self.github.return_value = "MCP tool reported an error. File not found"
        for _ in range(2):
            result = self.tools["repository_wiki_context"].invoke(
                {
                    "repo": "um-token-validator",
                    "task": "Explain enrichment architecture",
                }
            )
            self.assertIn("skipped", result)
        self.github.assert_called_once()
        self.grep.assert_not_called()
        self.search.assert_not_called()

    def test_batched_reads_keep_results_per_service(self):
        output = self.tools["repository_read_files"].invoke(
            {
                "files": [
                    {
                        "repo": "um-token-validator",
                        "path": "app/config.go",
                        "pattern": "line 90",
                    },
                    {
                        "repo": "seceng-gateway-enrich-service",
                        "path": "wiki/README.md",
                        "start_line": 1,
                        "end_line": 20,
                    },
                ]
            }
        )
        self.assertIn("um-token-validator", output)
        self.assertIn("seceng-gateway-enrich-service", output)
        self.assertEqual(self.github.call_count, 2)


if __name__ == "__main__":
    unittest.main()
