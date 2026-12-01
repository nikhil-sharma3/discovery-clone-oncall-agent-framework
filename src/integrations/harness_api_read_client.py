"""Read-only Harness NG pipeline execution API client."""

from __future__ import annotations

import json
import os
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.parse import quote, urlsplit

import requests

from src.settings import setting

# Execution graphs can include large internal Harness node payloads. Read them
# only into the bounded local projector; tool responses remain capped at 28k.
_MAX_RESPONSE_BYTES = 16 * 1024 * 1024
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
    compact = {
        output: value
        for output, aliases in _EXECUTION_FIELDS.items()
        if (value := _first_value(item, aliases)) is not None
    }
    trigger = item.get("executionTriggerInfo")
    if isinstance(trigger, dict):
        trigger_type = _first_value(trigger, ("triggerType",))
        if trigger_type is not None:
            compact["triggerType"] = trigger_type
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
    total_pages = meta.get("totalPages")
    if not isinstance(total_pages, int):
        try:
            total_pages = int(total_pages)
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
        account = account_id.strip() or self._account_id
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
                    401: "Check the Harness PAT.",
                    403: "The Harness PAT may lack Pipeline execution read permissions.",
                    404: "Check the account, organization, project, pipeline, or execution identifier.",
                    429: "Harness rate limit reached; wait before retrying.",
                }.get(response.status_code, "Check the Harness API and request scope.")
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
        if start_time is not None and end_time <= start_time:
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
            rows: list[dict] = []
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
                    # A large initial request may exceed the tool-output limit
                    # after projection. Retry page 0 with smaller slices.
                    # Preserve page size for later cursors because changing it
                    # would change their offset semantics.
                    if first_page == 0 and page_size > 1:
                        page_size = max(1, page_size // 2)
                        continue
                    raise ValueError(
                        "A single Harness execution page exceeds the local output limit; "
                        "restart from page 0 with a smaller size."
                    )
                # Keep pages whole so callers can resume without losing or duplicating rows.
                if candidate_chars > _MAX_OUTPUT_CHARS:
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
            if not rows and (
                query["pipeline_identifier"]
                or query["pipeline_name"]
                or query["service_identifiers"]
                or query["environment_identifiers"]
            ):
                warnings.append(
                    "The scoped query matched no executions. If a pipeline identifier was supplied, retry once "
                    "with the exact display name from the repository mapping while keeping the time scope. "
                    "Do not automatically remove pipeline filters; use a bounded project/time scan only when "
                    "the requested scope explicitly includes unknown or all pipelines."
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

            result = {"executions": []}
            for index, execution_id in enumerate(execution_ids):
                item = stage_results[execution_id]
                candidate = {
                    "executions": [*result["executions"], item],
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
                result["executions"].append(item)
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
        if len(rendered) > _MAX_OUTPUT_CHARS:
            raise ValueError(
                f"Compact Harness result is still {len(rendered)} characters; reduce page size or batch size."
            )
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
