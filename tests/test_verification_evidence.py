import unittest
from unittest.mock import patch

from src.agents.agent_context import AgentContext
from src.agents.verification_agent import VerificationAgent
from src.agents.verification_runtime import format_evidence


def excerpt(path, start, end, marker="", sha="abc"):
    return (
        f"Repo: hotstar/service\nPath: {path}\nRef: HEAD; file SHA: {sha}; cached: True\n"
        f"URL: https://github.com/hotstar/service/blob/HEAD/{path}\n"
        "File has 1000 lines, fully cached for this investigation.\n"
        + "\n".join(
            f"{n}: {marker if n == end else 'source'}" for n in range(start, end + 1)
        )
    )


class VerificationEvidenceTests(unittest.TestCase):
    def test_every_file_in_batch_survives_and_overlaps_are_merged(self):
        first = excerpt("first.go", 1, 100, "first fact")
        last = excerpt("last.go", 1, 100, "last fact")
        calls = [
            {"tool": "repository_read_files", "output": first + "\n\n---\n\n" + last},
            {
                "tool": "repository_read_files",
                "output": excerpt("last.go", 90, 110, "later fact").replace(
                    "100: source", "100: last fact"
                ),
            },
        ]
        result = format_evidence(calls)
        for fact in ("first fact", "last fact", "later fact"):
            self.assertIn(fact, result)
        self.assertEqual(result.count("Path: last.go"), 1)
        self.assertNotIn("middle omitted", result)

    def test_old_source_is_retained_and_different_revisions_are_not_combined(self):
        calls = [
            {
                "tool": "repository_read_files",
                "output": excerpt("old.go", 1, 3, "old source", "old"),
            },
            {
                "tool": "repository_read_files",
                "output": excerpt("old.go", 1, 3, "new source", "new"),
            },
        ]
        calls += [
            {
                "tool": "repository_search",
                "input": {"query": str(i)},
                "output": "metadata",
            }
            for i in range(30)
        ]
        result = format_evidence(calls)
        self.assertIn("old source", result)
        self.assertIn("new source", result)
        self.assertEqual(result.count("Path: old.go"), 2)

    def test_wording_correction_gets_one_final_audit_without_research(self):
        verifier = VerificationAgent.__new__(VerificationAgent)
        verifier._maximum = 3
        ctx = AgentContext(query="How does this work?", agent_role="auth_services")
        rejected = {
            "is_correct": False,
            "issues": ["Clarify existing fact"],
            "next_investigations": [],
            "summary": "Clarify",
        }
        accepted = {
            "is_correct": True,
            "issues": [],
            "next_investigations": [],
            "summary": "Corrected",
        }
        with patch.object(
            verifier, "_run_critic", side_effect=[rejected, accepted]
        ) as critic:
            self.assertIsNone(verifier.verify(ctx, "initial"))
            self.assertTrue(ctx.verifications[-1]["correction_only"])
            self.assertEqual(verifier.verify(ctx, "corrected"), "corrected")
            self.assertEqual(critic.call_count, 2)
            self.assertEqual(critic.call_args.args[-1], 0)
            self.assertTrue(ctx.verifications[-1]["correction_audit"])
