import json
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

from src.integrations.coralogix_mcp_client import (
    CoralogixMcpClient,
    _metric_window,
    _parse_metric_time,
    _summarize_metric_evidence,
)
from src.llm.evidence_compaction import evidence_slice
from src.llm.run_context import AgentRunContext, current_request_context


class MetricWindowTests(unittest.TestCase):
    def setUp(self):
        self.start = (datetime.now(timezone.utc) - timedelta(days=90)).isoformat()
        self.end = (datetime.now(timezone.utc) - timedelta(days=76)).isoformat()

    def test_historical_two_week_hourly_metrics_reach_backend_unchanged(self):
        client = CoralogixMcpClient.__new__(CoralogixMcpClient)
        client._promql_range_tool_name = "query_promql_range"
        client._query_metric_tool = Mock(return_value="backend response")
        result = client.query_promql_range(
            query="sum(requests_total)", start=self.start, end=self.end, step="1h"
        )
        self.assertEqual(result, "backend response")
        args = client._query_metric_tool.call_args.args[1]
        self.assertEqual(args["start"], self.start.replace("+00:00", "Z"))
        self.assertEqual(args["end"], self.end.replace("+00:00", "Z"))
        self.assertEqual(args["step"], "1h")
        self.assertIsNone(_parse_metric_time(self.start)[1])

    def test_excessive_evaluation_budget_rejected_before_any_backend_call(self):
        client = CoralogixMcpClient.__new__(CoralogixMcpClient)
        client._promql_range_tool_name = "range"
        client._query_metric_tool = Mock()
        error = client.query_promql_range(
            query="up", start=self.start, end=self.end, step="1ms"
        )
        self.assertIn("Local PromQL evaluation budget", error)
        client._query_metric_tool.assert_not_called()
        self.assertIn("positive", _metric_window(self.start, self.end, "0s")[1])
        self.assertIn("after", _metric_window(self.end, self.start, "1h")[1])

    def test_shortened_series_keep_complete_sanitized_request_local_evidence(self):
        context = AgentRunContext()
        token = current_request_context.set(context)
        self.addCleanup(current_request_context.reset, token)
        raw = json.dumps(
            {
                "data": {
                    "result": [
                        {
                            "metric": {"service": "pcomp"},
                            "values": [[i, str(i)] for i in range(90)],
                            "secret": "never-return",
                        }
                    ]
                }
            }
        )
        preview = _summarize_metric_evidence(raw)
        self.assertIn("Metric preview shortened", preview)
        key = next(iter(context.request_state["_evidence_outputs"]))
        full = context.request_state["_evidence_outputs"][key]
        self.assertNotIn("never-return", full)
        self.assertEqual(len(json.loads(full)["data"]["result"][0]["values"]), 90)
        self.assertIn(
            '"89"', json.loads(evidence_slice(context.request_state, key))["content"]
        )
