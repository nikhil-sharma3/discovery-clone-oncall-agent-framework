import json
import logging
import unittest
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock, patch

from src.llm.agent_audit_hooks import LLMUsageAuditHooks
from src.log.logger import BoundedFormatter, configure_logging
from src.services.audit.capture import compact_tool_calls
from src.services.audit.query_audit_log import QueryAuditLog
from src.services.llm.token_tracker import TokenTracker
from tests.config_support import settings_env


class RuntimeAuditTests(unittest.TestCase):
    def test_payload_budget_deduplicates_prompts_without_losing_usage(self):
        with settings_env(
            {"AUDIT_CAPTURE_MODE": "compact", "AUDIT_MAX_CAPTURE_CHARS": "8192"}
        ):
            tracker = TokenTracker()
        for _ in range(40):
            tracker.track_request(
                model="test",
                service="agent:core",
                raw_usage={"input_tokens": 7, "output_tokens": 3},
                system_prompt="same prompt" * 1000,
                response_text="response" * 5000,
                input_items=[{"content": "data" * 5000}],
                tools_available=[{"name": "repository_search"}],
            )
        self.assertLessEqual(tracker.capture_used, 8192)
        self.assertTrue(tracker.capture_shortened)
        self.assertEqual(tracker.get_totals()["total_input_tokens"], 280)
        self.assertEqual(tracker.get_totals()["total_output_tokens"], 120)
        self.assertEqual(len({r["system_prompt_ref"] for r in tracker.llm_requests}), 1)
        self.assertTrue(
            all(r["system_prompt"] is None for r in tracker.llm_requests[1:])
        )
        self.assertEqual(
            len({r["tools_available_ref"] for r in tracker.llm_requests}), 1
        )

    def test_off_disables_debug_payloads_but_keeps_usage_status_and_error(self):
        with settings_env({"AUDIT_CAPTURE_MODE": "off"}):
            tracker = TokenTracker()
        tracker.track_request(
            model="test",
            service="agent:core",
            raw_usage={"input_tokens": 123},
            system_prompt="private prompt",
            input_items=["large data"],
            response_text="private response",
            tools_available=[{"name": "tool"}],
            status="error",
            error="max_output_tokens",
        )
        entry = tracker.llm_requests[0]
        for key in ["system_prompt", "input_items", "response_text", "tools_available"]:
            self.assertIsNone(entry[key])
        self.assertEqual(tracker.get_totals()["total_input_tokens"], 123)
        self.assertEqual(entry["error"], "max_output_tokens")

    def test_escape_heavy_payload_stays_within_serialized_budget(self):
        with settings_env(
            {"AUDIT_CAPTURE_MODE": "compact", "AUDIT_MAX_CAPTURE_CHARS": "4096"}
        ):
            tracker = TokenTracker()
        tracker.track_request(
            model="test",
            service="test",
            raw_usage={"input_tokens": 1},
            system_prompt='"\\\n' * 100000,
        )
        self.assertLessEqual(tracker.capture_used, 4096)
        self.assertLessEqual(
            len(
                json.dumps(tracker.llm_requests[0]["system_prompt"], ensure_ascii=False)
            ),
            4096,
        )

    def test_exported_tool_previews_are_bounded_without_mutating_evidence(self):
        calls = [
            {
                "tool": f"repository_{i}",
                "input": {"query": "Q" * 10000},
                "output": "E" * 100000,
            }
            for i in range(120)
        ]
        before = deepcopy(calls)
        with settings_env({"AUDIT_CAPTURE_MODE": "compact"}):
            preview, metadata = compact_tool_calls(calls)
        self.assertEqual(calls, before)
        self.assertEqual(len(preview), 100)
        self.assertEqual(metadata["tool_calls_total"], 120)
        self.assertLessEqual(metadata["tool_payload_chars"], 32768)
        self.assertLess(len(json.dumps(preview)), 65536)
        self.assertEqual(preview[-1]["tool"], "repository_119")

    def test_tool_audit_keeps_every_failure_message_ahead_of_success_payloads(self):
        calls = [
            {"tool": f"success_{i}", "input": "I" * 5000, "output": "S" * 5000}
            for i in range(120)
        ]
        failures = {
            60: "Error: failed in the middle of the call history " + "A" * 350,
            110: "Error: failed near the end " + "B" * 350,
        }
        for index, message in failures.items():
            calls[index] = {
                "tool": f"failed_{index}",
                "input": "request",
                "output": message,
            }

        preview, metadata = compact_tool_calls(calls, mode="compact")
        by_tool = {call["tool"]: call for call in preview}

        for index, message in failures.items():
            call = by_tool[f"failed_{index}"]
            self.assertFalse(call["success"])
            self.assertEqual(call["output"], message)
        self.assertEqual(metadata["tool_failure_calls_total"], len(failures))
        self.assertEqual(metadata["tool_failure_calls_shown"], len(failures))
        self.assertLessEqual(
            metadata["tool_payload_chars"], metadata["tool_payload_limit"]
        )

    def test_off_mode_still_persists_failure_messages_for_audit(self):
        failure = "Tool error (harness_list_executions): connector timeout"
        preview, _ = compact_tool_calls(
            [
                {"tool": "repository_search", "output": "successful result"},
                {"tool": "harness_list_executions", "output": failure},
            ],
            mode="off",
        )
        self.assertIsNone(preview[0]["output"])
        self.assertEqual(preview[1]["output"], failure)

    def test_logging_caps_entries_and_quiets_http_chatter(self):
        record = logging.LogRecord(
            "test", logging.ERROR, "test.py", 1, "%s", ("X" * 100000,), None
        )
        message = BoundedFormatter("%(message)s").format(record)
        self.assertLessEqual(len(message), 8192)
        self.assertIn("shortened", message)
        names = [
            "httpx",
            "httpcore",
            "openai",
            "mcp",
            "slack_sdk",
            "urllib3",
            "werkzeug",
        ]
        old = {name: logging.getLogger(name).level for name in names}
        root = logging.getLogger()
        old_level, old_handlers = root.level, list(root.handlers)
        formatters = [(handler, handler.formatter) for handler in root.handlers]
        try:
            with settings_env({"LOG_LEVEL": "INFO", "LOG_PROMPTS": "false"}):
                configure_logging()
            self.assertEqual(logging.getLogger("httpx").level, logging.WARNING)
            self.assertEqual(logging.getLogger("mcp").level, logging.WARNING)
        finally:
            root.setLevel(old_level)
            for handler in list(root.handlers):
                if handler not in old_handlers:
                    root.removeHandler(handler)
                    handler.close()
            for name, level in old.items():
                logging.getLogger(name).setLevel(level)
            for handler, formatter in formatters:
                handler.setFormatter(formatter)

    def test_audit_does_not_copy_raw_reasoning_trace(self):
        response = SimpleNamespace(
            output=[
                SimpleNamespace(
                    type="reasoning",
                    summary=[],
                    content=[SimpleNamespace(text="RAW_TRACE" * 10000)],
                ),
                SimpleNamespace(
                    type="message",
                    content=[SimpleNamespace(type="output_text", text="Final answer")],
                ),
            ]
        )
        self.assertEqual(LLMUsageAuditHooks._assistant_text(response), "Final answer")

    def test_persistence_uses_summaries_and_caps_rows_even_for_slack(self):
        session = Mock()
        stored = SimpleNamespace(
            query_id="id",
            created_at=SimpleNamespace(isoformat=lambda: "now"),
            question="question",
            response="answer",
            metadata_json={},
            total_latency_ms=1,
        )
        requests = [
            {
                "model": "test",
                "service": "core",
                "raw_usage": {"input_tokens": 1},
                "system_prompt": "PROMPT",
                "input_items": "INPUT",
                "response_text": "RESPONSE",
                "tools_available": ["SCHEMA"],
            }
            for _ in range(120)
        ]
        with patch(
            "src.services.audit.query_audit_log.QueryAuditLogRecord",
            return_value=stored,
        ) as record:
            QueryAuditLog(lambda: session).record(
                query_id="id",
                question="question",
                response="answer",
                tool_calls=[],
                token_usage={"llm_requests": requests, "total_input_tokens": 120},
                total_latency_ms=1,
            )
        metadata = record.call_args.kwargs["metadata_json"]
        self.assertEqual(len(metadata["llm_requests"]), 100)
        self.assertEqual(metadata["llm_requests_total"], 120)
        self.assertEqual(metadata["total_input_tokens"], 120)
        self.assertNotIn("PROMPT", json.dumps(metadata))
        self.assertNotIn("INPUT", json.dumps(metadata))
        session.close.assert_called_once()
