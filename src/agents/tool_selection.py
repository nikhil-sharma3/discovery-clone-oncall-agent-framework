"""Deterministic filtering of discovered MCP schemas using query/tool names."""

from __future__ import annotations

import re

_MCP_PREFIXES = (
    "query_coralogix_",
    "repository_",
    "github_",
    "sourcebot_",
    "harness_",
    "eks_",
    "coralogix_",
    "rovo_",
    "slack_",
)

_CODE_TERMS = {
    "bug",
    "code",
    "config",
    "configuration",
    "debug",
    "debugging",
    "error",
    "enrichment",
    "failure",
    "feature",
    "flag",
    "flags",
    "implementation",
    "issue",
    "missing",
    "not",
    "proxy",
    "repository",
    "repo",
    "source",
    "state",
    "why",
    "github",
    "commit",
    "commits",
    "sha",
    "branch",
    "tag",
    "pr",
    "pull",
    "review",
    "diff",
}
_DEPLOY_TERMS = {
    "artifact",
    "cluster",
    "deploy",
    "deployed",
    "deployment",
    "execution",
    "harness",
    "k8s",
    "pipeline",
    "platform",
    "pod",
    "release",
    "rollout",
    "running",
    "version",
}
_PIPELINE_TERMS = {
    "harness",
    "pipeline",
    "pipelines",
    "execution",
    "executions",
    "history",
    "provenance",
    "inputset",
    "approval",
    "approvals",
}
_LOG_TERMS = {
    "exception",
    "error",
    "failure",
    "failed",
    "log",
    "logs",
    "missing",
    "panic",
    "request",
    "trace",
    "timeout",
    "unavailable",
}
_EKS_TERMS = {
    "eks",
    "k8s",
    "kubernetes",
    "cluster",
    "clusters",
    "namespace",
    "namespaces",
    "pod",
    "pods",
    "deployment",
    "deployments",
    "deployed",
    "rollout",
    "running",
    "container",
    "containers",
    "image",
    "images",
    "replica",
    "replicas",
    "scaling",
    "oom",
    "oomkilled",
    "crashloopbackoff",
    "pending",
    "node",
    "nodes",
    "ingress",
}
_METRIC_TERMS = {
    "cpu",
    "dashboard",
    "error-rate",
    "latency",
    "memory",
    "metric",
    "metrics",
    "p50",
    "p95",
    "p99",
    "promql",
    "rate",
    "throughput",
    "traffic",
}
_DOC_TERMS = {
    "architecture",
    "confluence",
    "docs",
    "documentation",
    "jira",
    "knowledge",
    "runbook",
    "wiki",
}


def select_coralogix_investigation_tools(names: list[str]) -> set[str]:
    """Keep both connections' query and schema-discovery operations together.

    A cross-provider top-N can otherwise omit prod queries or the label discovery
    needed to repair an empty query. Large unrelated tool schemas stay deferred.
    """
    operations = (
        "logs",
        "dataprime",
        "promql",
        "get_datetime",
        "get_metric_labels",
        "get_metric_label_values",
        "search_relevant_metrics",
        "search_for_fields",
        "search_labels",
    )
    return {
        name
        for name in names
        if name.startswith(("coralogix_", "query_coralogix_"))
        and any(operation in name for operation in operations)
        and not any(part in name for part in ("describe_dataprime", "list_dataprime", "show_dataprime"))
    }


def is_discovered_mcp_tool(name: str) -> bool:
    return name.startswith(_MCP_PREFIXES)


def mcp_provider_for_tool(name: str) -> str | None:
    for prefix in _MCP_PREFIXES:
        if name.startswith(prefix):
            return "coralogix" if prefix == "query_coralogix_" else prefix.removesuffix("_")
    return None


def select_mcp_tool_names(query: str, names: list[str]) -> set[str]:  # noqa: C901
    """Choose a small MCP schema set using only the query and tool names.

    Discovery remains a startup operation. This selector only decides which of the
    cached MCP tools are exposed to a model call.
    """
    candidates = sorted({name for name in names if is_discovered_mcp_tool(name)})
    if not candidates:
        return set()

    # Explicit exclusions should not activate an otherwise unrelated provider.
    # Keep this conservative: remove whole clearly negated clauses, not keywords
    # from positive questions such as "why is the deployment not running?".
    clauses = re.split(r"[\n;]|(?<=[.!?])\s+", query)
    positive_query = " ".join(
        clause
        for clause in clauses
        if not re.search(r"\b(?:not requested|out of scope|not needed)\b", clause, re.I)
        and not re.match(r"\s*(?:do not|don't|no need to|without)\b", clause, re.I)
    )
    normalized_query = re.sub(r"[^a-z0-9]+", " ", positive_query.lower())
    words = set(normalized_query.split())
    providers: set[str] = set()

    # On-call questions default to source inspection. Explicit task terms add the
    # operational surfaces likely to provide the next useful evidence.
    other_intent_terms = _DEPLOY_TERMS | _LOG_TERMS | _METRIC_TERMS | _DOC_TERMS | _EKS_TERMS
    if not words or words & _CODE_TERMS or not words & other_intent_terms:
        providers.update(("github", "sourcebot"))
    if words & _DEPLOY_TERMS:
        providers.add("github")
    needs_live_state = bool(words & (_EKS_TERMS | (_DEPLOY_TERMS - {"platform"})))
    has_eks_tools = any(name.startswith("eks_") for name in candidates)
    if words & _PIPELINE_TERMS or (needs_live_state and not has_eks_tools):
        providers.add("harness")
    if needs_live_state:
        providers.update(("eks", "github"))
    if words & _LOG_TERMS:
        providers.add("coralogix_logs")
    if words & _METRIC_TERMS:
        providers.add("coralogix_metrics")
    if words & _DOC_TERMS:
        providers.add("rovo")
    if "slack" in words or words & {"discussion", "discussions"}:
        providers.add("slack")
    if not providers:
        providers.update(("github", "sourcebot"))

    selected: set[str] = {name for name in candidates if name.startswith("repository_")}
    if words & {"actions", "workflow", "workflows", "job", "jobs", "ci", "build", "pipeline"}:
        selected.update(name for name in candidates if name.startswith("github_actions_"))
    for provider in providers:
        selected.update(_select_slack_tools(candidates, words) if provider == "slack"
                        else _select_provider_tools(provider, candidates, words))
    # Make link navigation and focused knowledge fallback available to every agent.
    # Availability does not require a Slack keyword or imply a search on every query.
    link_reader = "slack_read_link" if "slack_read_link" in candidates else "slack_read_thread"
    selected.update({link_reader, "slack_search_public"}.intersection(candidates))
    if {"repository_search", "repository_read_files"}.issubset(candidates):
        # Route ordinary file work through the cache-aware MCP wrappers. Raw
        # tools remain registered and may be exposed when explicitly requested.
        selected.difference_update(
            name for name in ("sourcebot_grep", "sourcebot_read_file", "github_get_file_contents") if name not in query.lower()
        )
    return selected


def _select_provider_tools(provider: str, names: list[str], words: set[str]) -> set[str]:
    if provider == "github":
        if words & {"login", "authenticate", "authentication", "permission", "permissions"}:
            preferred = ("get_me", "get_file_contents")
        elif words & {"pr", "pull", "review", "diff"}:
            preferred = ("pull_request_read", "get_file_contents", "search_pull_requests")
        elif words & {
            "deploy",
            "deployed",
            "deployment",
            "version",
            "artifact",
            "release",
            "commit",
            "commits",
            "sha",
            "branch",
            "tag",
        }:
            preferred = ("get_commit", "get_file_contents", "list_commits")
        else:
            preferred = ("search_code", "get_file_contents")
        return _ranked(names, lambda name: name.startswith("github_"), preferred, len(preferred)) | (
            set(names) & {"github_read"}
        )
    if provider == "sourcebot":
        preferred = (
            ("get_diff", "grep", "read_file", "list_tree")
            if words & {"pr", "pull", "review", "diff"}
            else ("grep", "read_file", "find_symbol_definitions", "glob", "list_tree")
        )
        return _ranked(names, lambda name: name.startswith("sourcebot_"), preferred, 2)
    if provider in {"harness", "eks"}:
        # These are generic read/discovery operations, not interchangeable
        # search variants. Keep the workflow complete: search -> describe/list
        # -> get/status must not require another model request to unlock tools.
        return {name for name in names if name.startswith(provider + "_")}
    if provider == "coralogix_logs":
        preferred = (
            "query_coralogix_",
            "query_dataprime",
            "query_logs",
            "search_logs",
            "get_datetime",
        )
        return _ranked(
            names,
            lambda name: (
                name.startswith(("coralogix_", "query_coralogix_"))
                and any(term in name for term in ("logs", "dataprime", "datetime"))
            ),
            preferred,
            3,
        )
    if provider == "coralogix_metrics":
        preferred = (
            "query_coralogix_",
            "promql",
            "search_relevant_metrics",
            "get_metric_labels",
            "get_metric_label_values",
            "search_dashboard",
            "search_labels",
        )
        return _ranked(
            names,
            lambda name: (
                name.startswith(("coralogix_", "query_coralogix_"))
                and any(term in name for term in ("promql", "metric", "dashboard", "labels"))
            ),
            preferred,
            4,
        )
    if provider == "rovo":
        preferred = (
            "search",
            "get_confluence_page",
            "get_jira_issue",
            "read",
            "list",
            "confluence",
            "jira",
        )
        return _ranked(names, lambda name: name.startswith("rovo_"), preferred, 4)
    return set()


def _select_slack_tools(names: list[str], words: set[str]) -> set[str]:
    preferred = ["slack_read_link", "slack_search_public", "slack_read_thread", "slack_search_channels", "slack_read_channel"]
    for terms, tool in (
        ({"private", "dm", "dms"}, "slack_search_public_and_private"),
        ({"file", "files"}, "slack_read_file"),
        ({"canvas"}, "slack_read_canvas"),
        ({"user", "users"}, "slack_search_users"),
        ({"members"}, "slack_list_channel_members"),
    ):
        if words & terms:
            preferred.insert(0, tool)
    return set(name for name in preferred if name in names)


def _ranked(
    names: list[str],
    predicate,
    preferred: tuple[str, ...],
    limit: int,
) -> set[str]:
    candidates = [name for name in names if predicate(name)]
    if not candidates:
        return set()

    def score(name: str) -> tuple[int, str]:
        rank = next(
            (index for index, token in enumerate(preferred) if token in name),
            len(preferred),
        )
        return rank, name

    return set(sorted(candidates, key=score)[:limit])
