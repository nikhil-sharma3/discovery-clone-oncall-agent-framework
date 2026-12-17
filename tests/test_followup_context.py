import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from pydantic import ValidationError

from src.agents.shared_findings import format_shared_findings, restore_shared_findings
from src.agents.thread_context import (
    ThreadNotes,
    compact_thread,
    investigation_note,
    thread_shared_findings,
)
from src.api.query_routes import prepare_thread_question
from src.integrations.slack.agent import SlackAgentMixin
from src.integrations.slack.thread_context import SlackThreadContextMixin


def context_note():
    return {
        "version": 1,
        "observed_at": "2026-11-13T01:00:00+00:00",
        "agent": "auth_services",
        "status": "blocked",
        "checks": [
            {
                "id": "config",
                "status": "checked",
                "finding": "Config key is feature.enabled",
            },
            {
                "id": "targeting",
                "status": "blocked",
                "finding": "LD authentication required",
            },
        ],
        "source_revisions": [{"repo": "um-token-validator", "commit": "a" * 40}],
        "source_files": [{"repo": "um-token-validator", "path": "app/config.go"}],
        "scope": "prod-sgp",
        "truncated": False,
    }


class FollowupContextTests(unittest.TestCase):
    def test_compaction_keeps_every_user_message_latest_answers_sources_and_blockers(
        self,
    ):
        transcript = [
            "[user]: only prod SGP; do not change anything",
            "[assistant]: " + "older explanation " * 1000,
            "[user]: check targeting",
            "[assistant]: latest evidence",
            "[user]: explain that",
            "[assistant]: latest reply",
        ]
        compact, replaced = compact_thread(transcript, {1: context_note()})
        self.assertEqual(replaced, 1)
        output = "\n".join(compact)
        for value in (
            transcript[0],
            transcript[2],
            transcript[3],
            transcript[4],
            transcript[5],
            "app/config.go",
            "a" * 40,
            "LD authentication required",
        ):
            self.assertIn(value, output)
        self.assertLess(len(output), len("\n".join(transcript)) // 2)
        self.assertEqual(compact_thread(transcript)[0], transcript)
        incomplete = {**context_note(), "truncated": True}
        self.assertEqual(compact_thread(transcript, {1: incomplete})[1], 0)

    def test_api_roundtrip_validates_notes_and_reports_actual_context_size(self):
        history = [
            {
                "role": "assistant",
                "content": "old " * 5000,
                "investigation_context": context_note(),
            },
            {"role": "assistant", "content": "recent"},
            {"role": "assistant", "content": "latest"},
        ]
        query, metadata = prepare_thread_question(
            {"question": "check PP too", "thread_history": history}
        )
        self.assertEqual(metadata["messages_compacted"], 1)
        self.assertLess(
            metadata["approx_context_tokens"], metadata["original_context_tokens"]
        )
        self.assertIn("prod-sgp", query)
        self.assertIn("new scope", query)
        self.assertTrue(query.endswith("check PP too"))
        with self.assertRaises((ValidationError, ValueError)):
            prepare_thread_question(
                {
                    "question": "next",
                    "thread_history": [
                        {
                            "role": "assistant",
                            "content": "old",
                            "investigation_context": {
                                **context_note(),
                                "checks": [{"large": "x" * 65000}],
                            },
                        }
                    ],
                }
            )
        fresh, _ = prepare_thread_question({"question": "unrelated question"})
        self.assertNotIn("app/config.go", fresh)

    def test_notes_are_built_from_checklist_and_revisions_not_raw_tool_payloads(self):
        state = {
            "_investigations": {"auth_services": {"checks": context_note()["checks"]}},
            "_repository_revisions": {("um-token-validator", "HEAD"): "a" * 40},
            "_repository_files": {
                ("um-token-validator", "app/config.go", "HEAD"): (
                    "private full source",
                    "blob",
                )
            },
        }
        note = investigation_note(
            SimpleNamespace(
                request_state=state,
                agent_role="auth_services",
                verifications=[{"status": "blocked"}],
            )
        )
        self.assertIn("app/config.go", str(note))
        self.assertNotIn("private full source", str(note))
        self.assertEqual(note["checks"][1]["status"], "blocked")

    def test_followup_note_carries_shared_findings_pad(self):
        finding = {
            "id": "auth-flow",
            "status": "supported",
            "finding": "Gateway delegates token checks to validator.",
            "reasoning_chain": [
                "Gateway config names validator → call site invokes validator"
            ],
            "evidence_tools": ["github_search_code"],
            "sources": ["repo/path/auth.go"],
            "updated_by": "core",
            "updated_at": "2026-11-19T00:00:00+00:00",
        }
        note = investigation_note(
            SimpleNamespace(
                request_state={
                    "_shared_findings": {"version": 1, "items": {"auth-flow": finding}}
                },
                agent_role="core",
                verifications=[],
            )
        )
        self.assertEqual(note["shared_findings"], [finding])
        history = [
            {"role": "assistant", "content": "summary", "investigation_context": note}
        ]
        query, _ = prepare_thread_question(
            {"question": "continue", "thread_history": history}
        )
        self.assertEqual(thread_shared_findings(history), [finding])
        state = {}
        restore_shared_findings(state, thread_shared_findings(history))
        complete_prompt_context = query + "\n" + format_shared_findings(state)
        self.assertIn("auth-flow", complete_prompt_context)
        self.assertIn("validator", complete_prompt_context)

    def test_followup_note_preserves_expanded_findings_and_checklist(self):
        findings = {
            f"finding-{index}": {
                "id": f"finding-{index}",
                "status": "inference",
                "finding": f"Compact finding {index}.",
            }
            for index in range(32)
        }
        checks = [
            {
                "id": f"check-{index}",
                "status": "open",
                "question": "Review.",
                "finding": f"Check detail {index}.",
                "evidence_call_numbers": [index + 1],
                "evidence_usefulness": "unclear",
            }
            for index in range(24)
        ]
        note = investigation_note(
            SimpleNamespace(
                request_state={
                    "_investigations": {"core": {"checks": checks}},
                    "_shared_findings": {"version": 1, "items": findings},
                    "_repository_revisions": {("repository", "main"): "abc123"},
                    "_repository_files": {("repository", "src/auth.go", "main"): True},
                },
                agent_role="core",
                verifications=[],
            )
        )
        self.assertIsNotNone(note)
        self.assertEqual(len(note["checks"]), 24)
        self.assertEqual(len(note["shared_findings"]), 32)
        history = [
            {"role": "assistant", "content": "summary", "investigation_context": note}
        ]
        self.assertEqual(len(thread_shared_findings(history)), 32)
        query, _ = prepare_thread_question(
            {"question": "continue", "thread_history": history}
        )
        state = {}
        restore_shared_findings(state, thread_shared_findings(history))
        full_context = query + "\n" + format_shared_findings(state)
        self.assertIn("check-23", query)
        self.assertIn("Check detail 23.", query)
        self.assertIn("evidence_call_numbers", query)
        self.assertIn("abc123", query)
        self.assertIn("src/auth.go", query)
        self.assertIn("Compact finding 31.", full_context)

    def test_slack_notes_are_bounded_expire_and_are_isolated_by_thread(self):
        clock = [0]
        notes = ThreadNotes(limit=2, ttl=10, clock=lambda: clock[0])
        for message in ("1", "2", "3"):
            notes.put(("channel", "thread", message), context_note())
        self.assertIsNone(notes.get(("channel", "thread", "1")))
        self.assertIsNone(notes.get(("channel", "different-thread", "3")))
        self.assertIsNotNone(notes.get(("channel", "thread", "3")))
        clock[0] = 11
        self.assertIsNone(notes.get(("channel", "thread", "3")))

    def test_thread_shared_findings_marks_superseded_and_evicts_oldest_superseded_first(
        self,
    ):
        sup_old = {
            "id": "sup-old",
            "status": "supported",
            "finding": "Oldest baseline",
            "updated_at": "2026-12-01T00:00:00+00:00",
        }
        sup_new = {
            "id": "sup-new",
            "status": "supported",
            "finding": "Newer baseline",
            "updated_at": "2026-12-10T00:00:00+00:00",
        }
        actives = [
            {
                "id": f"active-{i}",
                "status": "supported",
                "finding": f"Active finding {i}",
                "updated_at": f"2026-12-05T00:00:{i:02d}+00:00",
            }
            for i in range(30)
        ]
        replacement = {
            "id": "active-replacement",
            "status": "supported",
            "finding": "Corrected all-type finding",
            "supersedes": ["sup-old", "sup-new"],
            "updated_at": "2026-12-16T00:00:00+00:00",
        }
        history = [
            {
                "role": "assistant",
                "content": "turn 1",
                "investigation_context": {
                    **context_note(),
                    "shared_findings": [sup_old, sup_new, *actives[:30]],
                },
            },
            {
                "role": "assistant",
                "content": "turn 2",
                "investigation_context": {
                    **context_note(),
                    "shared_findings": [replacement],
                },
            },
        ]
        merged = {item["id"]: item for item in thread_shared_findings(history)}
        self.assertEqual(len(merged), 32)
        self.assertNotIn("sup-old", merged)
        self.assertIn("sup-new", merged)
        self.assertEqual(merged["sup-new"]["status"], "superseded")
        self.assertEqual(merged["sup-new"]["superseded_by"], "active-replacement")
        self.assertIn("active-0", merged)
        self.assertIn("active-replacement", merged)


class SlackFollowupContextTests(unittest.IsolatedAsyncioTestCase):
    async def test_slack_threads_reuse_only_their_posted_message_notes(self):
        class Client(SlackAgentMixin, SlackThreadContextMixin):
            pass

        client = Client()
        client._get_bot_user_id = AsyncMock(return_value="BOT")
        client._read_thread = AsyncMock(
            return_value=[{"ts": "2", "user": "BOT", "text": "Prior response"}]
        )
        client._remember_thread_note(
            "channel", "thread", "2", {"investigation_context": context_note()}
        )
        history = await client._load_query_context("channel", "thread", True)
        query = await client._build_thread_query("and PP?", history)
        self.assertIn("app/config.go", query)
        other = await client._load_query_context("channel", "other-thread", True)
        self.assertNotIn(
            "app/config.go", await client._build_thread_query("unrelated", other)
        )
