"""Compact, scoped Deployment evidence for version and rollout investigations."""

import json

from pydantic import BaseModel, Field

from src.agents.tools.tool_def import ToolDef


class DeploymentSnapshotInput(BaseModel):
    cluster_name: str
    namespace: str
    workload_prefix: str = Field(
        min_length=1, description="Base workload name from inventory or EKS discovery."
    )
    aws_region: str | None = None


def projection_envelope(text: str) -> dict:
    """EKS MCP returns its JSON projection alongside a separate text summary."""
    for block in (text, *text.splitlines()):
        try:
            data = json.loads(block)
        except ValueError:
            continue
        if isinstance(data, dict) and isinstance(data.get("output"), str):
            return data
    return {}


def deployment_snapshot_tool(reader: ToolDef) -> ToolDef:
    def snapshot(cluster_name, namespace, workload_prefix, aws_region=None):
        prefix = json.dumps(workload_prefix)
        projection = (
            f'[.items[] | select(.metadata.name == {prefix} or (.metadata.name | startswith({prefix} + "-"))) | '
            "{workload:.metadata.name, desired:.spec.replicas, ready:(.status.readyReplicas // 0), "
            "images:[.spec.template.spec.containers[] | {name,image}]}]"
        )
        result = reader.invoke(
            {
                "cluster_name": cluster_name,
                "namespace": namespace,
                "kind": "Deployment",
                "aws_region": aws_region,
                "api_version": "apps/v1",
                "max_items": 5000,
                "jq_filter": projection,
            }
        )
        envelope = projection_envelope(result)
        try:
            rows = json.loads(envelope.get("output", ""))
        except ValueError:
            rows = None
        if isinstance(rows, list):
            return json.dumps(
                {
                    "cluster": cluster_name,
                    "namespace": namespace,
                    "complete": envelope.get("fetch_complete") is True
                    and envelope.get("output_truncated") is False,
                    "deployments": rows,
                },
                separators=(",", ":"),
            )
        return f"Error: EKS returned no usable deployment projection. Use eks_filter_resources. {result[:500]}"

    return ToolDef(
        name="eks_deployment_snapshot",
        description="Read compact Deployment template images and ready/desired counts for every matching fleet/cell "
        "in one cluster and namespace. Use first for deployed version questions. Verify running images with Pod "
        "status when needed. Deployer attribution comes from deployment history.",
        agent_roles=reader.agent_roles,
        func=snapshot,
        args_schema=DeploymentSnapshotInput,
        strict_json_schema=False,
    )


def _latest_snapshots(calls: list[dict]) -> dict:
    """Keep each latest successful target snapshot independently of the general excerpt budget."""
    targets = {}
    for call in calls:
        if call.get("tool") != "eks_deployment_snapshot" or call.get("dedup"):
            continue
        args = call.get("input") or {}
        key = (
            args.get("cluster_name"),
            args.get("namespace"),
            args.get("workload_prefix"),
        )
        if not all(isinstance(value, str) and value for value in key):
            continue
        if str(call.get("output", "")).startswith(("Error:", "Tool error")):
            targets.setdefault(
                key, {"unavailable": True, "complete": False, "deployments": []}
            )
            continue
        try:
            result = json.loads(call["output"])
            deployments = result["deployments"]
        except (ValueError, TypeError, KeyError):
            continue
        if not isinstance(deployments, list):
            continue
        targets[key] = result
    return targets


def snapshot_evidence(calls: list[dict]) -> str:
    targets = _latest_snapshots(calls)
    if not targets:
        return ""
    allowance = max(256, 18000 // len(targets))
    sections = []
    for (cluster, namespace, prefix), result in targets.items():
        if result.get("unavailable"):
            sections.append(f"{cluster}/{namespace} {prefix}: EKS read unavailable")
            continue
        rows = json.dumps(result["deployments"], separators=(",", ":"))
        if len(rows) > allowance:
            rows = (
                rows[:allowance] + "… (excerpt; full rows available in tool evidence)"
            )
        sections.append(
            f"{cluster}/{namespace} {prefix} complete={result['complete']}: {rows}"
        )
    return "\n".join(sections)
