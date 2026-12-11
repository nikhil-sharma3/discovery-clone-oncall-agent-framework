import json
import unittest
from unittest.mock import Mock

from src.agents.tools.llm_wiki_context import create_wiki_context_tool

SHA = "a" * 40


def route(read, keyword="enrichment"):
    return {
        "name": "config",
        "coverage": "strong",
        "match": {"keywords": [keyword]},
        "read": read,
    }


class LlmWikiContext(unittest.TestCase):
    def setUp(self):
        self.files = {
            "wiki/context-router.json": json.dumps(
                {
                    "version": 1,
                    "default_for_code_changes": "skip_wiki",
                    "routes": [route(["engineering/config.md"])],
                }
            ),
            "wiki/engineering/config.md": "Configuration intent; source: app/config.go",
            "wiki/.llm-wiki-state.json": json.dumps(
                {"version": 4, "last_codebase_scan_commit": SHA}
            ),
        }
        self.fetch = Mock(side_effect=self.load)
        self.tool = create_wiki_context_tool(self.fetch)

    def load(self, repo, path, ref):
        if path not in self.files:
            raise ValueError("not found")
        return self.files[path], "blob-sha"

    def run_tool(self, **kwargs):
        return json.loads(
            self.tool.invoke(
                {
                    "repo": "um-token-validator",
                    "task": "Explain enrichment configuration",
                    **kwargs,
                }
            )
        )

    def test_localized_known_path_skips_all_remote_reads(self):
        output = self.run_tool(localized=True, paths=["app/config.go"])
        self.assertEqual(output["status"], "skipped")
        self.fetch.assert_not_called()

    def test_no_relevant_route_reads_only_router_then_skips(self):
        self.assertEqual(
            self.run_tool(task="Rename unrelated helper")["status"], "skipped"
        )
        self.assertEqual(self.fetch.call_count, 1)

    def test_matching_route_reads_only_selected_page_and_freshness(self):
        output = self.run_tool(ref=SHA)
        self.assertEqual(output["status"], "selected")
        self.assertEqual(
            [p["path"] for p in output["pages"]], ["wiki/engineering/config.md"]
        )
        self.assertEqual(output["freshness"]["status"], "same_revision")
        self.assertEqual(self.fetch.call_count, 3)

    def test_unpinned_head_does_not_claim_freshness(self):
        self.assertEqual(self.run_tool()["freshness"]["status"], "unknown")

    def test_different_cursor_is_reported_without_claiming_staleness(self):
        output = self.run_tool(ref="b" * 40)
        self.assertEqual(output["freshness"]["status"], "different_revision")
        self.assertIn("does not prove a page stale", output["guidance"])

    def test_config_and_configuration_match_without_broad_substrings(self):
        self.files["wiki/context-router.json"] = json.dumps(
            {"version": 1, "routes": [route(["engineering/config.md"], "config")]}
        )
        self.assertEqual(
            self.run_tool(task="Explain feature flag configuration")["status"],
            "selected",
        )
        self.assertEqual(
            self.run_tool(task="Reconfigure unrelated helper")["status"], "skipped"
        )

    def test_missing_freshness_preserves_useful_pages(self):
        del self.files["wiki/.llm-wiki-state.json"]
        output = self.run_tool()
        self.assertEqual(output["status"], "selected")
        self.assertEqual(output["freshness"]["status"], "unknown")

    def test_missing_or_invalid_router_falls_back_without_crawl(self):
        for content in ("broken JSON", json.dumps({"version": 999})):
            self.fetch.reset_mock()
            self.files["wiki/context-router.json"] = content
            self.assertEqual(self.run_tool()["status"], "skipped")
            self.assertEqual(self.fetch.call_count, 1)

    def test_out_of_repo_reference_is_never_fetched(self):
        self.files["wiki/context-router.json"] = json.dumps(
            {"version": 1, "routes": [route(["../../other/secrets.md"])]}
        )
        self.assertEqual(self.run_tool()["status"], "skipped")
        self.assertEqual(self.fetch.call_count, 1)

    def test_page_reads_bounded_and_duplicate_paths_reused(self):
        pages = [f"engineering/{i}.md" for i in range(8)]
        self.files.update({f"wiki/{p}": "page" for p in pages})
        self.files["wiki/context-router.json"] = json.dumps(
            {"version": 1, "routes": [route(pages + pages)]}
        )
        output = self.run_tool()
        self.assertEqual(len(output["pages"]), 3)
        self.assertEqual(self.fetch.call_count, 5)

    def test_unit_router_reads_only_matching_unit_pages(self):
        self.files["wiki/context-router.json"] = json.dumps(
            {
                "version": 2,
                "layout": "monorepo",
                "units": [
                    {
                        "id": "auth",
                        "router": "../services/auth/wiki/context-router.json",
                    },
                    {
                        "id": "layout",
                        "router": "../services/layout/wiki/context-router.json",
                    },
                ],
                "routes": [
                    route(["../services/auth/wiki/context-router.json"]),
                    route(["../services/layout/wiki/context-router.json"], "layout"),
                ],
            }
        )
        self.files["services/auth/wiki/context-router.json"] = json.dumps(
            {"version": 1, "routes": [route(["engineering/config.md"])]}
        )
        self.files["services/auth/wiki/engineering/config.md"] = "Auth config intent"
        self.files["wiki/.llm-wiki-state.json"] = json.dumps(
            {
                "version": 4,
                "units": {
                    "auth": {"last_codebase_scan_commit": SHA},
                    "layout": {"last_codebase_scan_commit": "b" * 40},
                },
            }
        )
        output = self.run_tool(ref=SHA)
        self.assertEqual(
            [p["path"] for p in output["pages"]],
            ["services/auth/wiki/engineering/config.md"],
        )
        self.assertEqual(output["freshness"]["status"], "same_revision")
        self.assertNotIn(
            "services/layout/wiki/context-router.json",
            [c.args[1] for c in self.fetch.call_args_list],
        )

    def test_exact_symbol_and_path_routes_work_without_keyword_match(self):
        self.files["wiki/context-router.json"] = json.dumps(
            {
                "version": 1,
                "routes": [
                    {
                        "name": "symbol",
                        "match": {
                            "symbols": ["ProxyStateEnricher"],
                            "paths": ["app/config/**"],
                        },
                        "read": ["engineering/config.md"],
                    }
                ],
            }
        )
        self.assertEqual(
            self.run_tool(
                task="Explain this component", symbols=["ProxyStateEnricher"]
            )["status"],
            "selected",
        )
        self.assertEqual(
            self.run_tool(task="Explain this component", paths=["app/config/model.go"])[
                "status"
            ],
            "selected",
        )


if __name__ == "__main__":
    unittest.main()
