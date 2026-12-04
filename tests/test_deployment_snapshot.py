import json
import unittest
from unittest.mock import Mock

from src.agents.tools.deployment_snapshot import (
    deployment_snapshot_tool,
    snapshot_evidence,
)


def envelope(workloads, complete=True):
    rows = [
        {
            "workload": name,
            "ready": ready,
            "desired": desired,
            "images": [{"name": "main", "image": image}],
        }
        for name, ready, desired, image in workloads
    ]
    return "Filtered Deployments\n" + json.dumps(
        {
            "fetch_complete": complete,
            "output_truncated": False,
            "output": json.dumps(rows),
        }
    )


class DeploymentSnapshots(unittest.TestCase):
    def test_preserves_multiple_targets_even_after_later_history_calls(self):
        reader = Mock(agent_roles=["deployment"])
        tool = deployment_snapshot_tool(reader)
        calls = []
        for cluster, rows, complete in [
            ("qa", [("pc", 1, 1, "pc:old")], True),
            ("pp", [("pc", 0, 1, "pc:new")], True),
            (
                "sgp",
                [("pc-ads-cell-0", 1, 1, "pc:old"), ("pc-watch", 3, 3, "pc:new")],
                False,
            ),
            ("eu", [("pc", 1, 1, "pc:old")], True),
            ("load", [], False),
            ("dev", [], True),
        ]:
            reader.invoke.return_value = envelope(rows, complete)
            args = {
                "cluster_name": cluster,
                "namespace": "hs-core",
                "workload_prefix": "pc",
            }
            calls.append(
                {"tool": tool.name, "input": args, "output": tool.invoke(args)}
            )
        calls.extend([{"tool": "harness_get", "output": "no matching actor"}] * 20)
        calls.append(
            {
                "tool": tool.name,
                "input": {
                    "cluster_name": "load2",
                    "namespace": "hs-core",
                    "workload_prefix": "pc",
                },
                "output": "Error: provider unavailable",
            }
        )
        evidence = snapshot_evidence(calls)
        self.assertIn("load2/hs-core pc: EKS read unavailable", evidence)
        for value in (
            "qa",
            "pp",
            "sgp",
            "eu",
            "pc:old",
            "pc:new",
            "pc-ads-cell-0",
            "pc-watch",
            '"ready":0',
            '"desired":1',
        ):
            self.assertIn(value, evidence)
        self.assertIn("load/hs-core pc complete=False: []", evidence)
        self.assertIn("dev/hs-core pc complete=True: []", evidence)
        self.assertIn("sgp/hs-core pc complete=False", evidence)
        self.assertEqual(reader.invoke.call_args.args[0]["kind"], "Deployment")

    def test_provider_error_never_becomes_an_empty_inventory(self):
        reader = Mock(agent_roles=["deployment"])
        reader.invoke.return_value = "Error: source unavailable"
        result = deployment_snapshot_tool(reader).invoke(
            {"cluster_name": "qa", "namespace": "hs-core", "workload_prefix": "pc"}
        )
        self.assertTrue(result.startswith("Error:"))
        self.assertEqual(
            snapshot_evidence([{"tool": "eks_deployment_snapshot", "output": result}]),
            "",
        )
