"""Read-only Harness NG pipeline execution API client."""

from __future__ import annotations

import json
from math import gcd
import os
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from urllib.parse import quote, urlsplit

import requests

from src.settings import setting

# Execution graphs can include large internal Harness node payloads. Read them
# only into the bounded local projector; tool responses remain capped at 28k.
_MAX_RESPONSE_BYTES = 16 * 1024 * 1024
_MAX_ERROR_RESPONSE_BYTES = 4_096
_MAX_OUTPUT_CHARS = 28_000
_MAX_EXECUTION_ROWS = 100
_MAX_AUTO_PAGES = 5
_MAX_DETAIL_BATCH = 10
_EXECUTION_FIELDS = {
    "pipelineIdentifier": ("pipelineidentifier",),
    "pipelineName": ("pipelinename", "name"),
    "planExecutionId": ("planexecutionid", "executionid"),
    "status": ("status",),
    "startTs": ("startts", "starttime", "startedat"),
    "endTs": ("endts", "endtime", "endedat"),
    "runTime": ("runtime", "duration"),
    "serviceIdentifier": ("serviceidentifier", "serviceref"),
    "environmentIdentifier": (
        "environmentidentifier",
        "envidentifier",
        "environmentref",
    ),
    "infrastructureIdentifier": ("infrastructureidentifier", "infrastructureref"),
}
_GRAPH_FIELDS = {
    "name": ("name", "nodename", "nodeidentifier", "identifier"),
    "type": ("nodetype", "nodegroup", "stepType", "stageType"),
    "status": ("status", "nodeStatus"),
    "startTs": ("startts", "starttime", "startedat"),
    "endTs": ("endts", "endtime", "endedat"),
    "duration": ("runtime", "duration"),
}
_SENSITIVE_KEYS = {
    "apikey",
    "authorization",
    "command",
    "config",
    "consoleoutput",
    "credential",
    "credentials",
    "environmentvariables",
    "input",
    "inputs",
    "inputsetyaml",
    "logs",
    "password",
    "payload",
    "privatekey",
    "script",
    "secret",
    "secrets",
    "token",
    "yaml",
}
_REDACTED = "[omitted]"


def _normal_key(key: object) -> str:
    return re.sub(r"[^a-z0-9]", "", str(key).lower())


def _sanitize(
    value: object, *, depth: int = 0, budget: list[int] | None = None
) -> object:
    """Bound and redact arbitrary Harness response trees without dropping execution structure."""
    budget = budget if budget is not None else [20_000]
    budget[0] -= 1
    if budget[0] < 0:
        return "[response item limit reached]"
    if depth >= 16:
        return "[nested response omitted]"
    if isinstance(value, dict):
        return {
            str(key): (
                _REDACTED
                if _normal_key(key) in _SENSITIVE_KEYS
                else _sanitize(item, depth=depth + 1, budget=budget)
            )
            for key, item in list(value.items())[:200]
        }
    if isinstance(value, list):
        items = [
            _sanitize(item, depth=depth + 1, budget=budget) for item in value[:200]
        ]
        if len(value) > 200:
            items.append(f"[{len(value) - 200} more items omitted]")
        return items
    if isinstance(value, str):
        return value[:4_000] + ("…[truncated]" if len(value) > 4_000 else "")
    return value


def _decode_chunks(response: requests.Response) -> bytes:
    advertised = response.headers.get("Content-Length")
    if advertised and advertised.isdecimal() and int(advertised) > _MAX_RESPONSE_BYTES:
        raise ValueError(
            "Harness response exceeded the 16 MiB local-read limit; inspect this execution individually."
        )
    chunks: list[bytes] = []
    total = 0
    for chunk in response.iter_content(16_384):
        total += len(chunk)
        if total > _MAX_RESPONSE_BYTES:
            raise ValueError(
                "Harness response exceeded the 16 MiB local-read limit; inspect this execution individually."
            )
        chunks.append(chunk)
    return b"".join(chunks)


def _extract_error_detail(  # noqa: C901
    response: requests.Response, api_key: str = ""
) -> str:
    """Extract a bounded, sanitized Harness error message/code from a 4xx/5xx body."""
    chunks: list[bytes] = []
    total = 0
    try:
        for chunk in response.iter_content(1024):
            if not chunk:
                continue
            remaining = _MAX_ERROR_RESPONSE_BYTES - total
            if remaining <= 0:
                break
            chunks.append(chunk[:remaining])
            total += min(len(chunk), remaining)
            if total >= _MAX_ERROR_RESPONSE_BYTES:
                break
    except Exception:
        return ""
    raw = b"".join(chunks).decode("utf-8", errors="replace").strip()
    if not raw:
        return ""
    summary = ""
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        parsed = None
    if isinstance(parsed, dict):
        parts: list[str] = []
        code = parsed.get("code")
        if isinstance(code, str) and code.strip():
            parts.append(f"code={code.strip()}")
        for key in ("message", "detailedMessage", "error"):
            val = parsed.get(key)
            if isinstance(val, str) and val.strip():
                parts.append(val.strip())
                break
        resp_messages = parsed.get("responseMessages")
        if isinstance(resp_messages, list):
            for entry in resp_messages[:3]:
                if isinstance(entry, dict):
                    msg = entry.get("message") or entry.get("code")
                    if (
                        isinstance(msg, str)
                        and msg.strip()
                        and msg.strip() not in parts
                    ):
                        parts.append(msg.strip())
        summary = " | ".join(parts)
    else:
        summary = re.sub(r"\s+", " ", raw)
    if api_key and api_key in summary:
        summary = summary.replace(api_key, _REDACTED)
    return summary[:400]


def _first_value(source: dict, aliases: tuple[str, ...]) -> object | None:
    normalized = {_normal_key(key): value for key, value in source.items()}
    for alias in aliases:
        value = normalized.get(_normal_key(alias))
        if value is not None and isinstance(value, (str, int, float, bool)):
            return value[:300] if isinstance(value, str) else value
    return None


def _compact_deployment_stages(  # noqa: C901
    item: dict, environment_identifiers: list[str] | None = None
) -> list[dict]:
    layout_nodes = item.get("layoutNodeMap")
    if not isinstance(layout_nodes, dict):
        return []
    selected_environments = set(environment_identifiers or [])
    stages = []
    for node in layout_nodes.values():
        if not isinstance(node, dict):
            continue
        module_info = node.get("moduleInfo")
        cd_info = module_info.get("cd") if isinstance(module_info, dict) else None
        infra = (
            cd_info.get("infraExecutionSummary") if isinstance(cd_info, dict) else None
        )
        if not isinstance(infra, dict):
            continue
        environment_id = _first_value(infra, ("identifier", "environmentIdentifier"))
        if selected_environments and environment_id not in selected_environments:
            continue
        node_type = str(node.get("nodeType", "")).strip()
        node_group = str(node.get("nodeGroup", "")).strip().upper()
        if node_type.lower() != "deployment" and node_group != "STAGE":
            continue
        stage = {
            "stage": _first_value(node, ("name", "nodeIdentifier")),
            "status": _first_value(node, ("status",)),
            "environmentIdentifier": environment_id,
            "environment": _first_value(infra, ("name",)),
            "infrastructureIdentifier": _first_value(
                infra, ("infrastructureIdentifier",)
            ),
            "infrastructure": _first_value(infra, ("infrastructureName",)),
            "startTs": _first_value(node, ("startTs",)),
            "endTs": _first_value(node, ("endTs",)),
        }
        service_info = cd_info.get("serviceInfo") if isinstance(cd_info, dict) else None
        if isinstance(service_info, dict):
            service_id = _first_value(service_info, ("identifier", "serviceIdentifier"))
            if service_id is not None:
                stage["serviceIdentifier"] = service_id
            artifacts = service_info.get("artifacts")
            primary = artifacts.get("primary") if isinstance(artifacts, dict) else None
            if isinstance(primary, dict):
                for source, target in (
                    ("imagePath", "image"),
                    ("tag", "artifactTag"),
                    ("digest", "artifactDigest"),
                ):
                    value = _first_value(primary, (source,))
                    if value is not None:
                        stage[target] = value
        stages.append(stage)
    return stages


def _execution_trigger_fields(trigger: object) -> dict:
    if not isinstance(trigger, dict):
        return {}
    fields = {}
    trigger_type = _first_value(trigger, ("triggerType",))
    if trigger_type is not None:
        fields["triggerType"] = trigger_type
    actor = trigger.get("triggeredBy")
    if isinstance(actor, dict):
        identity = {
            key: value
            for key in (
                "name",
                "identifier",
                "email",
                "triggerName",
                "triggerIdentifier",
            )
            if (value := _first_value(actor, (key,)))
        }
        if identity:
            fields["triggeredBy"] = identity
    return fields


def _stage_outcomes(item: dict) -> tuple[dict, list]:
    layout = item.get("layoutNodeMap")
    if not isinstance(layout, dict):
        return {}, []
    nodes = [node for node in layout.values() if isinstance(node, dict)]
    matrices = {
        node["nodeIdentifier"]: node
        for node in nodes
        if node.get("nodeType") == "MATRIX" and node.get("nodeIdentifier")
    }
    outcomes = {}
    rollouts = []
    for node in nodes:
        identifier = node.get("nodeIdentifier")
        if node.get("nodeType") == "Deployment":
            # Harness retains an unstarted template beside its executed matrix.
            if (
                identifier in matrices
                and node.get("status") == "NotStarted"
                and not node.get("startTs")
            ):
                continue
        elif node.get("nodeType") == "MATRIX" and node.get("nodeGroup") == "STRATEGY":
            end = node.get("endTs")
            stage = {"stage": node.get("name"), "status": node.get("status")}
            if isinstance(end, (int, float)):
                stage["endUTC"] = datetime.fromtimestamp(
                    end / 1000, timezone.utc
                ).isoformat(timespec="seconds")
            rollouts.append(stage)
        else:
            continue
        name = _first_value(node, ("name", "nodeIdentifier"))
        status = _first_value(node, ("status",))
        if name and status:
            outcomes.setdefault(status, []).append(name)
    return outcomes, rollouts


def _compact_execution(
    item: object, environment_identifiers: list[str] | None = None
) -> dict:
    if not isinstance(item, dict):
        return {"unparsedRecord": _sanitize(item)}
    nested_data = item.get("data")
    if isinstance(nested_data, dict) and not _first_value(
        item, _EXECUTION_FIELDS["planExecutionId"]
    ):
        item = nested_data
    summary = item.get("pipelineExecutionSummary")
    if isinstance(summary, dict):
        item = {**item, **summary}
    compact = {
        output: value
        for output, aliases in _EXECUTION_FIELDS.items()
        if (value := _first_value(item, aliases)) is not None
    }
    compact.update(_execution_trigger_fields(item.get("executionTriggerInfo")))
    module_info = item.get("moduleInfo")
    cd_info = module_info.get("cd") if isinstance(module_info, dict) else None
    service_ids = (
        cd_info.get("serviceIdentifiers") if isinstance(cd_info, dict) else None
    )
    if isinstance(service_ids, list):
        services = sorted(
            {value[:200] for value in service_ids if isinstance(value, str) and value}
        )
        if services:
            compact["services"] = services

    outcomes, rollouts = _stage_outcomes(item)
    if rollouts:
        compact["matrixStageOutcomes"] = rollouts
    if outcomes:
        compact["executionStageNamesByStatus"] = outcomes

    deployment_stages = _compact_deployment_stages(item, environment_identifiers)
    if deployment_stages:
        compact["deploymentStages"] = deployment_stages
        compact["environments"] = sorted(
            {
                stage["environmentIdentifier"]
                for stage in deployment_stages
                if stage.get("environmentIdentifier")
            }
        )
        compact["infrastructures"] = sorted(
            {
                stage["infrastructureIdentifier"]
                for stage in deployment_stages
                if stage.get("infrastructureIdentifier")
            }
        )
    return compact


def _pagination_data(result: object) -> tuple[dict, list]:  # noqa: C901 - normalizes multiple Harness pagination shapes
    if not isinstance(result, dict):
        raise TypeError("Harness execution-summary response has an unexpected shape.")
    data = result.get("data", result)
    if not isinstance(data, dict):
        raise TypeError("Harness execution-summary response has an unexpected shape.")
    content = data.get("content", [])
    if not isinstance(content, list):
        raise TypeError("Harness execution-summary content is not a list.")
    meta = {
        key: data[key]
        for key in (
            "totalElements",
            "totalPages",
            "numberOfElements",
            "number",
            "size",
            "first",
            "last",
        )
        if key in data
        and (isinstance(data[key], (str, int, float, bool)) or data[key] is None)
    }
    pageable = data.get("pageable")
    if isinstance(pageable, dict):
        for key in ("pageNumber", "pageSize", "offset", "paged", "unpaged"):
            if key in pageable and isinstance(pageable[key], (str, int, float, bool)):
                meta.setdefault(key, pageable[key])
    raw_total_pages = meta.get("totalPages")
    total_pages: int | None = None
    if isinstance(raw_total_pages, bool):
        total_pages = None
    elif isinstance(raw_total_pages, int):
        total_pages = raw_total_pages
    elif isinstance(raw_total_pages, (str, float)):
        try:
            total_pages = int(raw_total_pages)
        except (TypeError, ValueError):
            total_pages = None
    if total_pages is None:
        total_elements = meta.get("totalElements")
        size = meta.get("size", meta.get("pageSize"))
        if isinstance(total_elements, int) and isinstance(size, int) and size > 0:
            total_pages = (total_elements + size - 1) // size
    if total_pages is not None:
        meta["totalPages"] = total_pages
    return meta, content


def _rollout_view(row: dict, service_ids: list[str]) -> dict:
    """Keep stage-to-artifact associations when comparing multiple executions."""
    groups = {}
    for stage in row.get("deploymentStages", []):
        service = stage.get("serviceIdentifier")
        if service_ids and service not in service_ids:
            continue
        identity = {
            k: stage[k]
            for k in (
                "serviceIdentifier",
                "environmentIdentifier",
                "image",
                "artifactTag",
                "artifactDigest",
            )
            if k in stage
        }
        group = groups.setdefault(tuple(identity.items()), {**identity, "stages": []})
        milestone = {
            field: stage[field]
            for field in ("stage", "infrastructureIdentifier", "status")
            if field in stage
        }
        for source, target in (("startTs", "startUTC"), ("endTs", "endUTC")):
            timestamp = stage.get(source)
            if isinstance(timestamp, (int, float)):
                milestone[target] = datetime.fromtimestamp(
                    timestamp / 1000, timezone.utc
                ).isoformat(timespec="milliseconds")
            elif timestamp is not None:
                milestone[source] = timestamp
        group["stages"].append(milestone)
    return {
        **{
            k: row[k]
            for k in (
                "planExecutionId",
                "pipelineIdentifier",
                "status",
                "startTs",
                "endTs",
            )
            if k in row
        },
        "rollouts": list(groups.values()),
    }


def _compact_graph(graph: object) -> list[dict]:  # noqa: C901 - traverses inconsistent execution graph payloads
    nodes: list[dict] = []

    def walk(value: object, parents: tuple[str, ...] = (), depth: int = 0) -> None:
        if depth > 20 or len(nodes) >= 300:
            return
        if isinstance(value, dict):
            node = {
                output: candidate
                for output, aliases in _GRAPH_FIELDS.items()
                if (candidate := _first_value(value, aliases)) is not None
            }
            name = node.get("name")
            node_type = str(node.get("type", "")).lower()
            path = parents
            if name and node_type in {"stage", "pipeline"}:
                path = (*parents, str(name))
            if node.get("status") is not None and (name is not None or node_type):
                if path:
                    node["stagePath"] = " / ".join(path)[:300]
                node["_isStage"] = "stage" in node_type
                nodes.append(node)
            for key, child in value.items():
                if _normal_key(key) in _SENSITIVE_KEYS:
                    continue
                if isinstance(child, (dict, list)):
                    walk(child, path, depth + 1)
        elif isinstance(value, list):
            for child in value[:500]:
                walk(child, parents, depth + 1)

    walk(graph)
    stages = [
        {key: value for key, value in node.items() if key != "_isStage"}
        for node in nodes
        if node.get("_isStage", False)
    ]
    if stages:
        return stages[:40]
    return [
        {key: value for key, value in node.items() if key != "_isStage"}
        for node in nodes[:40]
    ]


class ReadOnlyHarnessApiClient:
    """Small, fixed-origin client for listing Harness pipeline executions and their DAG details."""

    def __init__(self, api_key: str, base_url: str, account_id: str = ""):
        self._api_key = api_key
        parsed = urlsplit(base_url.rstrip("/"))
        if (
            parsed.scheme != "https"
            or not parsed.netloc
            or parsed.username
            or parsed.password
        ):
            raise ValueError(
                "HARNESS_BASE_URL must be an HTTPS origin without embedded credentials."
            )
        if parsed.query or parsed.fragment:
            raise ValueError("HARNESS_BASE_URL must not include a query or fragment.")
        self._base_url = base_url.rstrip("/")
        self._account_id = account_id.strip() or self._account_from_pat(api_key)

    @staticmethod
    def _account_from_pat(api_key: str) -> str:
        match = re.match(r"^pat\.([^.]+)\.", api_key)
        return match.group(1) if match else ""

    def _scope(
        self, org_id: str, project_id: str, account_id: str = ""
    ) -> dict[str, str]:
        supplied_account = account_id.strip()
        # Harness account identifiers are opaque IDs, not organization names.
        # If a caller repeats the org name in this field, use the account tied
        # to the configured PAT (or HARNESS_ACCOUNT_ID) instead.
        if supplied_account.casefold() == org_id.strip().casefold():
            supplied_account = ""
        account = supplied_account or self._account_id
        if not account:
            raise ValueError(
                "Could not resolve Harness account ID. Configure HARNESS_ACCOUNT_ID in "
                "the app settings or use a Harness PAT."
            )
        if not org_id.strip() or not project_id.strip():
            raise ValueError(
                "org_id and project_id are required for Harness project execution reads."
            )
        return {
            "accountIdentifier": account,
            "orgIdentifier": org_id.strip(),
            "projectIdentifier": project_id.strip(),
        }

    def _request(
        self, method: str, path: str, *, params: dict, body: dict | None = None
    ) -> object:
        headers = {"x-api-key": self._api_key, "Accept": "application/json"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        try:
            response = requests.request(
                method,
                f"{self._base_url}{path}",
                params=params,
                json=body,
                headers=headers,
                timeout=30,
                allow_redirects=False,
                stream=True,
                verify=(
                    os.environ.get("HARNESS_CA_BUNDLE")
                    or setting("HARNESS_CA_BUNDLE")
                    or os.environ.get("REQUESTS_CA_BUNDLE")
                    or setting("REQUESTS_CA_BUNDLE")
                    or True
                ),
            )
        except requests.exceptions.SSLError as error:
            message = (
                "TLS certificate verification failed"
                if "CERTIFICATE_VERIFY_FAILED" in str(error).upper()
                else "TLS handshake failed"
            )
            raise ValueError(
                f"Harness API {message}; check the trusted CA bundle, connectivity, and base URL."
            ) from None
        except requests.RequestException as error:
            raise ValueError(
                f"Harness API connection failed ({type(error).__name__}); "
                "check connectivity and base URL."
            ) from None
        try:
            if response.status_code not in (200, 201):
                detail = {
                    400: (
                        "Check request parameters and exact case-sensitive org_id/project_id "
                        "(use YAML orgIdentifier/projectIdentifier, not Git folder names)."
                    ),
                    401: "Check the Harness PAT.",
                    403: "The Harness PAT may lack Pipeline execution read permissions.",
                    404: "Check the account, organization, project, pipeline, or execution identifier.",
                    429: "Harness rate limit reached; wait before retrying.",
                }.get(response.status_code, "Check the Harness API and request scope.")
                api_detail = _extract_error_detail(response, self._api_key)
                if api_detail:
                    raise ValueError(
                        f"Harness API returned HTTP {response.status_code} ({api_detail}). {detail}"
                    )
                raise ValueError(
                    f"Harness API returned HTTP {response.status_code}. {detail}"
                )
            try:
                return json.loads(_decode_chunks(response))
            except (UnicodeDecodeError, json.JSONDecodeError):
                raise ValueError("Harness returned a non-JSON response.") from None
        finally:
            response.close()

    def list_executions(
        self,
        *,
        org_id: str,
        project_id: str,
        account_id: str = "",
        pipeline_identifier: str = "",
        pipeline_name: str = "",
        search_term: str = "",
        start_time: int | None = None,
        end_time: int | None = None,
        statuses: list[str] | None = None,
        service_identifiers: list[str] | None = None,
        environment_identifiers: list[str] | None = None,
        page: int = 0,
        size: int = 10,
        module: str = "",
    ) -> object:
        if (start_time is None) != (end_time is None):
            raise ValueError(
                "Provide both start_time and end_time in epoch milliseconds, or neither."
            )
        if start_time is not None and end_time is not None and end_time <= start_time:
            raise ValueError("end_time must be later than start_time.")
        params = {
            **self._scope(org_id, project_id, account_id),
            "page": page,
            "size": size,
        }
        for key, value in (
            ("pipelineIdentifier", pipeline_identifier),
            ("searchTerm", search_term),
            ("module", module),
        ):
            if value.strip():
                params[key] = value.strip()
        body: dict[str, object] = {"filterType": "PipelineExecution"}
        if start_time is not None:
            body["timeRange"] = {"startTime": str(start_time), "endTime": str(end_time)}
        if pipeline_name.strip():
            body["pipelineName"] = pipeline_name.strip()
        if statuses:
            body["status"] = statuses
        cd_filters = {
            key: values
            for key, values in (
                ("serviceIdentifiers", service_identifiers),
                ("envIdentifiers", environment_identifiers),
            )
            if values
        }
        if cd_filters:
            body["moduleProperties"] = {"cd": cd_filters}
        return self._request(
            "POST",
            "/pipeline/api/pipelines/execution/summary",
            params=params,
            body=body,
        )

    def _opening_rollouts(self, query: dict, result: dict) -> dict:
        """Expose the start of a long, newest-first history without walking every page."""
        start, end = query["start_time"], query["end_time"]
        window_ms = 48 * 60 * 60 * 1000
        if (
            start is None
            or end - start <= window_ms
            or query["page"]
            or result["pagination"]["complete"]
            or not result["data"]["content"]
            or not (query["pipeline_identifier"] or query["service_identifiers"])
        ):
            return {}
        opening = {**query, "end_time": start + window_ms, "page": 0, "size": 10}
        try:
            meta, records = _pagination_data(self.list_executions(**opening))
        except ValueError:
            return {}
        # Never displace original rows or change their continuation cursor.
        remaining = (
            _MAX_OUTPUT_CHARS - len(json.dumps(result, ensure_ascii=False)) - 1000
        )
        if remaining < 500:
            return {}
        preview = []
        for record in records:
            row = _compact_execution(record, query["environment_identifiers"])
            item = _rollout_view(row, query["service_identifiers"])
            cost = len(json.dumps(item, ensure_ascii=False)) + 2
            if cost > remaining:
                break
            preview.append(item)
            remaining -= cost
        return {
            "openingWindow": {
                "startTs": start,
                "endTs": opening["end_time"],
                "complete": len(preview) == len(records)
                and meta.get("totalPages", 2) <= 1,
                "executions": preview,
            }
        }

    def _discover_service_executions(self, query: dict, page_limit: int) -> dict:
        """Find candidate runs across pipelines without feeding unrelated stage graphs to the model."""
        service_ids = set(query["service_identifiers"])
        scope = {
            key: query[key]
            for key in ("account_id", "org_id", "project_id", "start_time", "end_time")
        }
        candidates = []
        preview_budget = _MAX_OUTPUT_CHARS // 2
        complete = False
        size = 10
        pages_scanned = 0
        for page in range(page_limit):
            pages_scanned = page + 1
            metadata, records = _pagination_data(
                self.list_executions(**scope, page=page, size=size)
            )
            for record in records:
                row = _compact_execution(record)
                services = set(row.get("services", []))
                services.add(row.get("serviceIdentifier"))
                services.update(
                    stage.get("serviceIdentifier")
                    for stage in row.get("deploymentStages", [])
                )
                if services & service_ids:
                    candidate = {
                        key: row[key]
                        for key in ("pipelineIdentifier", "planExecutionId", "status")
                        if key in row
                    }
                    preview = {
                        "matrixStageOutcomes": row.get("matrixStageOutcomes", []),
                        "serviceArtifactTags": sorted(
                            {
                                stage["artifactTag"]
                                for stage in row.get("deploymentStages", [])
                                if stage.get("serviceIdentifier") in service_ids
                                and stage.get("artifactTag")
                            }
                        ),
                    }
                    cost = len(json.dumps(preview, ensure_ascii=False))
                    if cost <= preview_budget:
                        candidate.update(
                            {key: value for key, value in preview.items() if value}
                        )
                        preview_budget -= cost
                    candidates.append(candidate)
            total = metadata.get("totalPages")
            if page + 1 >= total if isinstance(total, int) else len(records) < size:
                complete = True
                break
        return {
            "scope": "Same project and time window, matching recorded service identifiers across pipelines. "
            "Verify the requested targets in execution details.",
            "executions": candidates,
            "pagesScanned": pages_scanned,
            "complete": complete,
            "nextProjectPage": None if complete else pages_scanned,
            "projectPageSize": size,
        }

    def execution_details(
        self,
        *,
        execution_id: str,
        org_id: str,
        project_id: str,
        account_id: str = "",
    ) -> object:
        if not execution_id.strip():
            raise ValueError("execution_id (Harness planExecutionId) is required.")
        params = self._scope(org_id, project_id, account_id)
        return self._request(
            "GET",
            f"/pipeline/api/pipelines/execution/v2/{quote(execution_id.strip(), safe='')}",
            params=params,
        )

    def read(self, **arguments) -> dict:  # noqa: C901 - dispatches bounded read-only Harness operations
        operation = arguments.pop("operation")
        rows: list[dict] = []
        result: dict[str, object] = {}
        if operation == "executions":
            fields = (
                "org_id",
                "project_id",
                "account_id",
                "pipeline_identifier",
                "pipeline_name",
                "search_term",
                "start_time",
                "end_time",
                "statuses",
                "service_identifiers",
                "environment_identifiers",
                "page",
                "size",
                "module",
                "all_pages",
                "max_pages",
            )
            query = {key: arguments[key] for key in fields}
            all_pages = query.pop("all_pages")
            max_pages = query.pop("max_pages")
            warnings = []
            if str(query["module"]).strip().upper() == "CD":
                # Harness's execution-summary endpoint returned an empty result
                # for module=CD despite matching CD pipeline executions. Pipeline
                # and project scope are more reliable; do not send this filter.
                query["module"] = ""
                warnings.append(
                    "Harness module=CD filter was omitted because it can hide matching executions."
                )
            first_page = query["page"]
            page_size = query["size"]
            meta: dict = {}
            pages_fetched = 0
            has_more = True
            next_page: int | None = first_page
            last_page: int | None = None
            response_status = None
            page = first_page
            # Keep broad project/time fallback queries bounded even if a caller
            # supplies an unexpectedly large page count. The returned cursor lets
            # an agent continue deliberately after inspecting the first window.
            page_limit = min(max_pages, _MAX_AUTO_PAGES) if all_pages else 1
            while pages_fetched < page_limit:
                raw = self.list_executions(**{**query, "page": page, "size": page_size})
                page_meta, content = _pagination_data(raw)
                if not pages_fetched:
                    meta = page_meta
                compact_page = [
                    _compact_execution(item, query["environment_identifiers"])
                    for item in content
                ]
                if arguments.get("view") == "rollouts":
                    compact_page = [
                        _rollout_view(row, query["service_identifiers"])
                        for row in compact_page
                    ]
                total_pages = page_meta.get("totalPages")
                if isinstance(total_pages, int):
                    page_has_more = page + 1 < total_pages
                else:
                    page_has_more = len(content) >= page_size

                candidate_rows = [*rows, *compact_page]
                candidate = {
                    "status": raw.get("status") if isinstance(raw, dict) else None,
                    "data": {
                        **{
                            key: meta[key]
                            for key in ("totalElements", "totalPages")
                            if key in meta
                        },
                        "content": candidate_rows,
                        "numberOfElements": len(candidate_rows),
                    },
                    "pagination": {
                        "complete": not page_has_more,
                        "pagesFetched": pages_fetched + 1,
                        "firstPage": first_page,
                        "lastPage": page,
                        "pageSize": page_size,
                        "nextPage": page + 1 if page_has_more else None,
                        "returnedCount": len(candidate_rows),
                        "reportedTotalElements": meta.get("totalElements"),
                        "reportedTotalPages": meta.get("totalPages"),
                    },
                }
                candidate_chars = len(
                    json.dumps(_sanitize(candidate), ensure_ascii=False)
                )
                if candidate_chars > _MAX_OUTPUT_CHARS and not rows:
                    # Changing page size changes the page index. Preserve the
                    # absolute record offset, including on continuation calls.
                    if page_size > 1:
                        offset = page * page_size
                        page_size = gcd(offset, max(1, page_size // 2))
                        first_page = page = offset // page_size
                        continue
                    # One execution cannot be subdivided by Harness pagination.
                    # Deliver its sanitized projection via normal evidence paging.
                # Keep pages whole so callers can resume without losing or duplicating rows.
                if candidate_chars > _MAX_OUTPUT_CHARS and rows:
                    has_more = True
                    next_page = page
                    break
                rows = candidate_rows
                pages_fetched += 1
                last_page = page
                response_status = raw.get("status") if isinstance(raw, dict) else None
                has_more = page_has_more
                next_page = page + 1 if page_has_more else None
                if len(rows) >= _MAX_EXECUTION_ROWS and has_more:
                    next_page = page + 1
                    break
                if not page_has_more:
                    break
                page += 1
            result_data = {
                key: meta[key] for key in ("totalElements", "totalPages") if key in meta
            }
            result_data.update(content=rows, numberOfElements=len(rows))
            result = {
                "status": response_status,
                "data": result_data,
                "pagination": {
                    "complete": not has_more,
                    "pagesFetched": pages_fetched,
                    "firstPage": first_page,
                    "lastPage": last_page,
                    "pageSize": page_size,
                    "nextPage": next_page,
                    "returnedCount": len(rows),
                    "reportedTotalElements": meta.get("totalElements"),
                    "reportedTotalPages": meta.get("totalPages"),
                },
            }
            result = {**self._opening_rollouts(query, result), **result}
            if not rows and (
                query["pipeline_identifier"]
                or query["pipeline_name"]
                or query["service_identifiers"]
                or query["environment_identifiers"]
            ):
                warnings.append(
                    "The scoped query matched no executions. Preserve any pipeline the user explicitly named, "
                    "including when retrying by verified display name. "
                    "If the pipeline was inferred, discover candidates with bounded pages in the same project "
                    "and time window. Verify service, environment and outcome from actual deployment stages."
                )
            if (
                not rows
                and first_page == 0
                and query["service_identifiers"]
                and query["start_time"] is not None
            ):
                try:
                    result["serviceDiscovery"] = self._discover_service_executions(
                        query, page_limit
                    )
                except (ValueError, TypeError) as error:
                    warnings.append(
                        f"Supplemental project history lookup failed: {error}"
                    )
            if warnings:
                result["warnings"] = warnings
        elif operation == "execution_details":
            fields = ("execution_id", "org_id", "project_id", "account_id")
            detail_args = {key: arguments[key] for key in fields}
            details = self.execution_details(**detail_args)
            graph = None
            graph_error = None
            try:
                graph = self.execution_graph(**detail_args)
            except ValueError as error:
                graph_error = str(error)
            compact_execution = _compact_execution(details)
            compact_execution.setdefault("planExecutionId", detail_args["execution_id"])
            result = {
                "execution": compact_execution,
                "stages": _compact_graph(graph),
                **({"execution_graph_error": graph_error} if graph_error else {}),
            }
        elif operation == "execution_details_batch":
            execution_ids = arguments["execution_ids"]
            if not 1 <= len(execution_ids) <= _MAX_DETAIL_BATCH:
                raise ValueError(
                    f"Provide between 1 and {_MAX_DETAIL_BATCH} execution IDs per batch."
                )

            def read_stage_summary(execution_id: str) -> dict:
                try:
                    graph = self.execution_graph(
                        execution_id=execution_id,
                        org_id=arguments["org_id"],
                        project_id=arguments["project_id"],
                        account_id=arguments["account_id"],
                    )
                    return {
                        "planExecutionId": execution_id,
                        "stages": _compact_graph(graph),
                    }
                except ValueError as error:
                    return {"planExecutionId": execution_id, "error": str(error)[:500]}

            # Bulk reconciliation needs stage outcomes, already-listed execution metadata
            # is available to the caller. Avoid fetching the much larger detail/input body.
            # A small fixed worker pool keeps histories practical without flooding Harness.
            stage_results: dict[str, dict] = {}
            with ThreadPoolExecutor(max_workers=4) as executor:
                futures = {
                    executor.submit(read_stage_summary, execution_id): execution_id
                    for execution_id in execution_ids
                }
                for future in as_completed(futures):
                    execution_id = futures[future]
                    try:
                        stage_results[execution_id] = future.result()
                    except ValueError as error:
                        stage_results[execution_id] = {
                            "planExecutionId": execution_id,
                            "error": f"Harness stage read failed ({type(error).__name__}).",
                        }

            executions: list[dict] = []
            result = {"executions": executions}
            for index, execution_id in enumerate(execution_ids):
                item = stage_results[execution_id]
                candidate = {
                    "executions": [*executions, item],
                    "complete": False,
                    "nextExecutionIndex": index + 1,
                }
                if (
                    len(json.dumps(_sanitize(candidate), ensure_ascii=False))
                    > _MAX_OUTPUT_CHARS
                ):
                    result["complete"] = False
                    result["nextExecutionIndex"] = index
                    break
                executions.append(item)
            else:
                result["complete"] = True
        else:
            raise ValueError(
                "operation must be executions, execution_details, or execution_details_batch."
            )
        sanitized = _sanitize(result)
        rendered = json.dumps(sanitized, ensure_ascii=False)
        if self._api_key and self._api_key in rendered:
            rendered = rendered.replace(self._api_key, _REDACTED)
            sanitized = json.loads(rendered)
        single_execution = operation == "executions" and len(rows) == 1
        if len(rendered) > _MAX_OUTPUT_CHARS and not single_execution:
            raise ValueError(
                f"Compact Harness result is still {len(rendered)} characters; reduce page size or batch size."
            )
        if not isinstance(sanitized, dict):
            raise TypeError("Expected sanitized Harness result to be a dict.")
        return sanitized

    def execution_graph(
        self,
        *,
        execution_id: str,
        org_id: str,
        project_id: str,
        account_id: str = "",
    ) -> object:
        params = self._scope(org_id, project_id, account_id)
        return self._request(
            "GET",
            f"/pipeline/api/pipelines/execution/getExecutionGraph/{quote(execution_id.strip(), safe='')}",
            params=params,
        )
