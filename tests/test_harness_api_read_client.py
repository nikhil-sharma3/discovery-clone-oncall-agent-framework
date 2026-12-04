"""Focused coverage for bounded Harness execution pagination and projection."""

import pytest

import src.integrations.harness_api_read_client as harness_client
from src.integrations.harness_api_read_client import (
    ReadOnlyHarnessApiClient,
    _compact_execution,
)


class PaginatedHarnessClient(ReadOnlyHarnessApiClient):
    def __init__(self, pages):
        super().__init__("pat.account.id.secret", "https://app.harness.io")
        self.pages = pages
        self.requested_pages = []
        self.requested_modules = []

    def list_executions(self, **kwargs):
        page = kwargs["page"]
        self.requested_pages.append(page)
        self.requested_modules.append(kwargs.get("module", ""))
        return self.pages[page]


def _page(number, total_pages, records, *, size=5):
    return {
        "status": "SUCCESS",
        "data": {
            "content": records,
            "number": number,
            "size": size,
            "totalPages": total_pages,
            "totalElements": total_pages * size,
            "last": number + 1 == total_pages,
        },
    }


def _execution(index, *, include_stages=True):
    return {
        "planExecutionId": f"run-{index}",
        "pipelineIdentifier": "BindersCellDeployment",
        "status": "Failed",
        "startTs": index,
        "endTs": index + 1,
        "serviceIdentifiers": ["searchBinders"],
        "environmentIdentifiers": ["prod_sgp"],
        "moduleInfo": {"cd": {"serviceIdentifiers": ["searchBinders"]}},
        "layoutNodeMap": (
            {
                "stage-sgp": {
                    "name": "prod-sgp",
                    "nodeIdentifier": "SGP",
                    "nodeType": "Deployment",
                    "nodeGroup": "STAGE",
                    "status": "Success",
                    "startTs": index + 1,
                    "endTs": index + 2,
                    "moduleInfo": {
                        "cd": {
                            "infraExecutionSummary": {
                                "identifier": "account.prod_sgp",
                                "infrastructureIdentifier": "sgp_cluster",
                                "infrastructureName": "sgp-cluster",
                                "name": "prod-sgp",
                            },
                            "serviceInfo": {
                                "identifier": "searchBinders",
                                "artifacts": {
                                    "primary": {"imagePath": "search", "tag": "v1"}
                                },
                            },
                        }
                    },
                },
                "stage-eu": {
                    "name": "prod-eu",
                    "nodeIdentifier": "EU",
                    "nodeType": "Deployment",
                    "nodeGroup": "STAGE",
                    "status": "Failed",
                    "moduleInfo": {
                        "cd": {
                            "infraExecutionSummary": {
                                "identifier": "account.prod_eu",
                                "infrastructureIdentifier": "eu_cluster",
                                "infrastructureName": "eu-cluster",
                                "name": "prod-eu",
                            }
                        }
                    },
                },
            }
            if include_stages
            else {}
        ),
        "irrelevantLargeField": "x" * 20_000,
    }


def test_org_name_is_not_used_as_harness_account_override():
    client = ReadOnlyHarnessApiClient(
        "pat.derived-account.secret", "https://app.harness.io"
    )

    assert client._scope("Hotstar", "bff", "hotstar") == {
        "accountIdentifier": "derived-account",
        "orgIdentifier": "Hotstar",
        "projectIdentifier": "bff",
    }


def test_exact_account_override_remains_supported():
    client = ReadOnlyHarnessApiClient(
        "pat.derived-account.secret", "https://app.harness.io"
    )

    assert (
        client._scope("hotstar", "bff", "custom-account-id")["accountIdentifier"]
        == "custom-account-id"
    )


def test_requests_ca_bundle_environment_setting_is_used(monkeypatch):
    seen = {}

    class Response:
        status_code = 200

        def __init__(self):
            self.headers = {}

        def iter_content(self, _chunk_size):
            yield b"{}"

        def close(self):
            pass

    def request(_method, _url, **kwargs):
        seen.update(kwargs)
        return Response()

    monkeypatch.setenv("HARNESS_CA_BUNDLE", "/tmp/corporate-ca.pem")
    monkeypatch.setattr(harness_client.requests, "request", request)
    client = ReadOnlyHarnessApiClient("test-key", "https://app.harness.io")

    client._request("GET", "/api/test", params={})

    assert seen["verify"] == "/tmp/corporate-ca.pem"


def test_certificate_verification_error_names_ca_configuration(monkeypatch):
    def request(*_args, **_kwargs):
        raise harness_client.requests.exceptions.SSLError(
            "CERTIFICATE_VERIFY_FAILED: unable to get local issuer certificate"
        )

    monkeypatch.setattr(harness_client.requests, "request", request)
    client = ReadOnlyHarnessApiClient("test-key", "https://app.harness.io")

    with pytest.raises(
        ValueError, match="TLS certificate verification failed.*CA bundle"
    ):
        client._request("GET", "/api/test", params={})


def test_execution_list_auto_paginates_and_returns_compact_complete_history():
    client = PaginatedHarnessClient(
        {
            0: _page(0, 2, [_execution(index) for index in range(5)]),
            1: _page(1, 2, [_execution(index) for index in range(5, 10)]),
        }
    )

    result = client.read(
        operation="executions",
        org_id="hotstar",
        project_id="bff",
        account_id="",
        pipeline_identifier="BindersCellDeployment",
        pipeline_name="",
        search_term="",
        start_time=None,
        end_time=None,
        statuses=[],
        service_identifiers=[],
        environment_identifiers=[],
        page=0,
        size=5,
        module="",
        all_pages=True,
        max_pages=10,
    )

    assert client.requested_pages == [0, 1]
    assert len(result["data"]["content"]) == 10
    assert result["data"]["numberOfElements"] == len(result["data"]["content"])
    assert "size" not in result["data"]
    assert result["pagination"]["firstPage"] == 0
    assert result["pagination"]["lastPage"] == 1
    assert result["pagination"]["pageSize"] == 5
    assert result["pagination"]["complete"] is True
    assert result["pagination"]["nextPage"] is None
    assert result["data"]["content"][0]["planExecutionId"] == "run-0"
    assert result["data"]["content"][0]["services"] == ["searchBinders"]
    assert result["data"]["content"][0]["environments"] == [
        "account.prod_eu",
        "account.prod_sgp",
    ]
    assert "irrelevantLargeField" not in result["data"]["content"][0]


def test_rollouts_view_preserves_matches_and_missing_stage_data_across_pages():
    client = PaginatedHarnessClient(
        {
            0: _page(0, 2, [_execution(1)]),
            1: _page(1, 2, [_execution(2), _execution(3, include_stages=False)]),
        }
    )
    result = client.read(
        operation="executions",
        view="rollouts",
        org_id="org",
        project_id="project",
        account_id="",
        pipeline_identifier="",
        pipeline_name="",
        search_term="",
        start_time=None,
        end_time=None,
        statuses=[],
        service_identifiers=["searchBinders"],
        environment_identifiers=[],
        page=0,
        size=5,
        module="",
        all_pages=True,
        max_pages=2,
    )
    first, second, missing = result["data"]["content"]
    assert first["planExecutionId"] == "run-1"
    assert second["planExecutionId"] == "run-2"
    for row, end in [(first, 3), (second, 4)]:
        (rollout,) = row["rollouts"]
        assert rollout["artifactTag"] == "v1"
        assert rollout["environmentIdentifier"] == "account.prod_sgp"
        (stage,) = rollout["stages"]
        assert stage["endUTC"] == f"1970-01-01T00:00:00.00{end}+00:00"
        assert stage["status"] == "Success"
    assert missing["rollouts"] == []
    assert result["pagination"]["complete"]


def test_long_history_also_exposes_first_window_with_original_cursor():
    window = 48 * 60 * 60 * 1000

    class History(PaginatedHarnessClient):
        def list_executions(self, **query):
            if query["end_time"] == 1 + window:
                assert query["service_identifiers"] == ["searchBinders"]
                return _page(0, 1, [_execution(1), _execution(2)])
            return _page(0, 5, [_execution(20)])

    client = History({})
    result = client.read(
        operation="executions",
        org_id="org",
        project_id="project",
        account_id="",
        pipeline_identifier="",
        pipeline_name="",
        search_term="",
        start_time=1,
        end_time=1 + 4 * window,
        statuses=[],
        service_identifiers=["searchBinders"],
        environment_identifiers=[],
        page=0,
        size=1,
        module="",
        all_pages=False,
        max_pages=1,
    )
    assert result["pagination"]["nextPage"] == 1
    assert result["data"]["content"][0]["planExecutionId"] == "run-20"
    preview = result["openingWindow"]
    assert preview["complete"] is True
    assert [r["planExecutionId"] for r in preview["executions"]] == ["run-1", "run-2"]
    assert preview["executions"][1]["rollouts"][0]["artifactTag"] == "v1"


def test_execution_list_reduces_oversized_initial_page_and_returns_resumable_cursor(
    monkeypatch,
):
    monkeypatch.setattr(harness_client, "_MAX_OUTPUT_CHARS", 1_300)

    class AdaptivePageClient(PaginatedHarnessClient):
        def __init__(self):
            super().__init__({})
            self.requested_sizes = []

        def list_executions(self, **kwargs):
            page = kwargs["page"]
            size = kwargs["size"]
            self.requested_pages.append(page)
            self.requested_sizes.append(size)
            start = page * size
            records = []
            for index in range(start, min(start + size, 4)):
                item = _execution(index, include_stages=False)
                item["pipelineName"] = "x" * 300
                records.append(item)
            total_pages = (4 + size - 1) // size
            return _page(page, total_pages, records, size=size)

    client = AdaptivePageClient()
    result = client.read(
        operation="executions",
        org_id="hotstar",
        project_id="bff",
        account_id="",
        pipeline_identifier="BindersCellDeployment",
        pipeline_name="",
        search_term="",
        start_time=None,
        end_time=None,
        statuses=[],
        service_identifiers=[],
        environment_identifiers=[],
        page=0,
        size=4,
        module="",
        all_pages=True,
        max_pages=10,
    )

    assert client.requested_sizes[:2] == [4, 2]
    assert result["pagination"]["pageSize"] == 2
    assert result["pagination"]["complete"] is False
    assert result["pagination"]["nextPage"] == 1
    assert result["data"]["numberOfElements"] == len(result["data"]["content"])
    assert "size" not in result["data"]


def test_oversized_continuation_keeps_offset_and_returns_indivisible_record(
    monkeypatch,
):
    monkeypatch.setattr(harness_client, "_MAX_OUTPUT_CHARS", 800)

    class DensePageClient(PaginatedHarnessClient):
        def list_executions(self, **kwargs):
            page, size = kwargs["page"], kwargs["size"]
            self.requested_pages.append((page, size))
            start = page * size
            rows = [_execution(i) for i in range(start, min(start + size, 12))]
            for row in rows:
                row["pipelineName"] = "x" * 900
            return _page(page, (12 + size - 1) // size, rows, size=size)

    client = DensePageClient({})
    args = dict(
        org_id="org",
        project_id="project",
        account_id="",
        pipeline_identifier="",
        pipeline_name="",
        search_term="",
        start_time=None,
        end_time=None,
        statuses=[],
        service_identifiers=[],
        environment_identifiers=[],
        module="",
        all_pages=False,
        max_pages=1,
    )
    result = client.read(operation="executions", page=2, size=5, **args)
    assert all(page * size == 10 for page, size in client.requested_pages)
    assert result["data"]["content"][0]["planExecutionId"] == "run-10"
    cursor = result["pagination"]
    next_result = client.read(
        operation="executions", page=cursor["nextPage"], size=cursor["pageSize"], **args
    )
    assert next_result["data"]["content"][0]["planExecutionId"] == "run-11"
    assert next_result["pagination"]["complete"]


def test_execution_detail_envelope_preserves_trigger_identity_and_type():
    summary = {
        "planExecutionId": "run-123",
        "executionTriggerInfo": {
            "triggerType": "WEBHOOK",
            "triggeredBy": {
                "identifier": "system",
                "triggerName": "image-build",
                "extraInfo": {"input": "private"},
            },
        },
    }
    result = _compact_execution({"data": {"pipelineExecutionSummary": summary}})
    assert result["planExecutionId"] == "run-123"
    assert result["triggerType"] == "WEBHOOK"
    assert result["triggeredBy"] == {
        "identifier": "system",
        "triggerName": "image-build",
    }


def test_compact_execution_keeps_actual_target_stage_not_pipeline_environment_options():
    execution = _execution(1)
    execution["layoutNodeMap"]["skipped"] = {
        "nodeType": "Deployment",
        "name": "second cell",
        "status": "Skipped",
    }
    compact = _compact_execution(execution, ["account.prod_sgp"])
    assert compact["executionStageNamesByStatus"]["Skipped"] == ["second cell"]
    assert compact["executionStageNamesByStatus"]["Success"] == ["prod-sgp"]

    assert compact["environments"] == ["account.prod_sgp"]
    assert compact["infrastructures"] == ["sgp_cluster"]
    assert compact["deploymentStages"] == [
        {
            "stage": "prod-sgp",
            "status": "Success",
            "environmentIdentifier": "account.prod_sgp",
            "environment": "prod-sgp",
            "infrastructureIdentifier": "sgp_cluster",
            "infrastructure": "sgp-cluster",
            "startTs": 2,
            "endTs": 3,
            "serviceIdentifier": "searchBinders",
            "image": "search",
            "artifactTag": "v1",
        }
    ]


def test_execution_list_stops_at_row_limit_with_resumable_next_page():
    client = PaginatedHarnessClient(
        {
            page: _page(
                page,
                10,
                [
                    _execution(page * 20 + offset, include_stages=False)
                    for offset in range(20)
                ],
                size=20,
            )
            for page in range(10)
        }
    )

    result = client.read(
        operation="executions",
        org_id="hotstar",
        project_id="bff",
        account_id="",
        pipeline_identifier="BindersCellDeployment",
        pipeline_name="",
        search_term="",
        start_time=None,
        end_time=None,
        statuses=[],
        service_identifiers=[],
        environment_identifiers=[],
        page=0,
        size=20,
        module="",
        all_pages=True,
        max_pages=10,
    )

    assert client.requested_pages == [0, 1, 2, 3, 4]
    assert len(result["data"]["content"]) == 100
    assert result["pagination"]["complete"] is False
    assert result["pagination"]["nextPage"] == 5


def test_execution_list_honors_explicit_page_and_does_not_repeat_prior_pages():
    client = PaginatedHarnessClient(
        {
            4: _page(4, 6, [_execution(80 + offset) for offset in range(5)]),
            5: _page(5, 6, [_execution(100 + offset) for offset in range(5)]),
        }
    )

    result = client.read(
        operation="executions",
        org_id="hotstar",
        project_id="bff",
        account_id="",
        pipeline_identifier="BindersCellDeployment",
        pipeline_name="",
        search_term="",
        start_time=None,
        end_time=None,
        statuses=[],
        service_identifiers=[],
        environment_identifiers=[],
        page=4,
        size=5,
        module="",
        all_pages=True,
        max_pages=10,
    )

    assert client.requested_pages == [4, 5]
    assert result["pagination"]["complete"] is True
    assert result["data"]["content"][0]["planExecutionId"] == "run-80"


def test_execution_list_omits_unreliable_cd_module_filter():
    client = PaginatedHarnessClient(
        {0: _page(0, 1, [_execution(1, include_stages=False)])}
    )

    result = client.read(
        operation="executions",
        org_id="hotstar",
        project_id="core",
        account_id="",
        pipeline_identifier="service_deployment",
        pipeline_name="",
        search_term="",
        start_time=None,
        end_time=None,
        statuses=[],
        service_identifiers=[],
        environment_identifiers=[],
        page=0,
        size=5,
        module="CD",
        all_pages=True,
        max_pages=2,
    )

    assert client.requested_modules == [""]
    assert result["warnings"] == [
        "Harness module=CD filter was omitted because it can hide matching executions."
    ]


def test_zero_pipeline_matches_warns_to_try_name_without_broadening_scope():
    client = PaginatedHarnessClient({0: _page(0, 0, [], size=5)})

    result = client.read(
        operation="executions",
        org_id="hotstar",
        project_id="bff",
        account_id="",
        pipeline_identifier="BindersDeployment",
        pipeline_name="",
        search_term="",
        start_time=None,
        end_time=None,
        statuses=[],
        service_identifiers=[],
        environment_identifiers=[],
        page=0,
        size=5,
        module="",
        all_pages=True,
        max_pages=10,
    )

    assert result["pagination"]["complete"] is True
    assert result["data"]["numberOfElements"] == 0
    assert "display name" in result["warnings"][0]
    assert "Preserve any pipeline the user explicitly named" in result["warnings"][0]


def test_execution_list_caps_automatic_pages_and_returns_cursor():
    client = PaginatedHarnessClient(
        {
            page: _page(
                page,
                10,
                [_execution(page, include_stages=False)],
                size=1,
            )
            for page in range(10)
        }
    )

    result = client.read(
        operation="executions",
        org_id="hotstar",
        project_id="bff",
        account_id="",
        pipeline_identifier="",
        pipeline_name="",
        search_term="",
        start_time=1,
        end_time=10,
        statuses=[],
        service_identifiers=[],
        environment_identifiers=[],
        page=0,
        size=1,
        module="",
        all_pages=True,
        max_pages=20,
    )

    assert client.requested_pages == [0, 1, 2, 3, 4]
    assert result["pagination"]["complete"] is False
    assert result["pagination"]["nextPage"] == 5


def test_batch_details_reads_compact_stage_graphs_without_full_execution_bodies():
    class GraphOnlyClient(ReadOnlyHarnessApiClient):
        def __init__(self):
            super().__init__("pat.account.id.secret", "https://app.harness.io")
            self.read_ids = []

        def execution_graph(self, *, execution_id, **_kwargs):
            self.read_ids.append(execution_id)
            return {
                "data": {
                    "nodes": [
                        {"nodeType": "Stage", "name": "Deploy", "status": "Success"},
                    ]
                }
            }

        def execution_details(self, **_kwargs):
            raise AssertionError(
                "bulk stage summary must not fetch the full execution payload"
            )

    client = GraphOnlyClient()
    result = client.read(
        operation="execution_details_batch",
        org_id="hotstar",
        project_id="bff",
        account_id="",
        execution_ids=["run-a", "run-b"],
    )

    assert result["complete"] is True
    assert [item["planExecutionId"] for item in result["executions"]] == [
        "run-a",
        "run-b",
    ]
    assert all(
        item["stages"][0]["status"] == "Success" for item in result["executions"]
    )
    assert sorted(client.read_ids) == ["run-a", "run-b"]


def test_executed_matrix_takes_precedence_over_its_unstarted_template():
    nodes = {
        "template": {
            "nodeIdentifier": "cell",
            "name": "default",
            "nodeType": "Deployment",
            "status": "NotStarted",
        },
        "matrix": {
            "nodeIdentifier": "cell",
            "name": "default",
            "nodeType": "MATRIX",
            "nodeGroup": "STRATEGY",
            "status": "Success",
            "endTs": 1793601899952,
        },
        "other": {
            "nodeIdentifier": "other",
            "name": "different cell",
            "nodeType": "Deployment",
            "status": "NotStarted",
        },
    }
    result = _compact_execution({"layoutNodeMap": nodes})
    assert result["executionStageNamesByStatus"] == {
        "Success": ["default"],
        "NotStarted": ["different cell"],
    }
    assert result["matrixStageOutcomes"] == [
        {"stage": "default", "status": "Success", "endUTC": "2026-11-02T06:44:59+00:00"}
    ]


def test_service_discovery_preserves_empty_exact_result_and_only_returns_matching_runs():
    class History(PaginatedHarnessClient):
        def list_executions(self, **query):
            assert (
                query["org_id"],
                query["project_id"],
                query["start_time"],
                query["end_time"],
            ) == ("org", "project", 100, 200)
            if query.get("pipeline_identifier"):
                return _page(0, 0, [])
            target = _execution(3)
            target["pipelineIdentifier"] = "unrelated-filename"
            other = {"pipelineIdentifier": "other", "planExecutionId": "excluded"}
            return _page(0, 1, [other, target])

    result = History({}).read(
        operation="executions",
        org_id="org",
        project_id="project",
        account_id="",
        pipeline_identifier="first-candidate",
        pipeline_name="",
        search_term="",
        start_time=100,
        end_time=200,
        service_identifiers=["searchBinders"],
        environment_identifiers=[],
        statuses=[],
        page=0,
        size=5,
        all_pages=True,
        max_pages=2,
        module="",
    )
    assert result["data"]["content"] == []
    assert result["serviceDiscovery"]["complete"]
    assert result["serviceDiscovery"]["executions"] == [
        {
            "planExecutionId": "run-3",
            "pipelineIdentifier": "unrelated-filename",
            "serviceArtifactTags": ["v1"],
            "status": "Failed",
        }
    ]
