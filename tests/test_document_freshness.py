import json
import unittest

from src.agents.tools.search_tools import _compact


class DocumentFreshnessTests(unittest.TestCase):
    def test_page_creation_and_current_revision_dates_survive_compaction(self):
        page = {
            "title": "Service design",
            "createdAt": "2021-03-01T00:00:00Z",
            "version": {"number": 4, "createdAt": "2026-10-02T00:00:00Z"},
            "body": "Design context",
        }
        result = _compact(json.dumps(page), lookup=True)
        self.assertIn("created: 2021-03-01", result)
        self.assertIn("updated: 2026-10-02", result)
        self.assertIn("Design context", result)

    def test_search_metadata_and_jira_fields_keep_dates_without_fabricating_missing_dates(
        self,
    ):
        results = [
            {"title": "Recent design", "metadata": {"lastModified": "2026-09-04"}},
            {
                "key": "CORE-1",
                "fields": {"updated": "2026-10-10", "created": "2026-02-02"},
            },
            {"title": "Undated design", "summary": "No metadata"},
        ]
        result = _compact(json.dumps({"results": results}), lookup=False)
        self.assertIn("updated: 2026-09-04", result)
        self.assertIn("updated: 2026-10-10", result)
        self.assertNotIn("updated:", result.split("title: Undated design")[1])

    def test_explicit_update_date_takes_precedence_over_revision_fallback(self):
        result = _compact(
            json.dumps(
                {
                    "title": "Design",
                    "lastModifiedDate": "2026-11-01",
                    "version": {"createdAt": "2025-04-01"},
                }
            ),
            lookup=True,
        )
        self.assertIn("updated: 2026-11-01", result)
        self.assertNotIn("updated: 2025-04-01", result)
