import json
import re

from src.agents.tools.api_tool_loader import load_api_tools
from src.agents.tools.secret_scratchpad import resolve_secret_refs
from src.llm.run_context import AgentRunContext, current_request_context

_SECRET_REF_RE = re.compile(r"^\{\{secret:[A-Za-z0-9_.-]+\}\}$")


def _assert_secret_ref(value: str) -> None:
    assert isinstance(value, str) and _SECRET_REF_RE.fullmatch(value), (
        f"Expected reversible {{{{secret:...}}}} ref, got {value!r}"
    )


class _Response:
    status_code = 200
    headers = {"Content-Type": "application/json"}

    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self._payload


def test_identity_lookup_tools_allow_only_intended_inputs(monkeypatch):
    tools = {tool.name: tool for tool in load_api_tools("core")}

    ums_schema = tools[
        "identity_ums_get_user_operational_info"
    ].args_schema.model_json_schema()
    ums_info_schema = tools[
        "identity_ums_get_user_info"
    ].args_schema.model_json_schema()
    session_schema = tools[
        "identity_session_tracking_get_session_state"
    ].args_schema.model_json_schema()

    assert set(ums_schema["properties"]) == {"environment", "hid", "country_code"}
    assert set(ums_info_schema["properties"]) == {"environment", "hid", "country_code"}
    assert set(session_schema["properties"]) == {
        "environment",
        "service_entity_id",
        "session_id",
        "country_code",
    }
    for schema in (ums_schema, ums_info_schema):
        assert schema["properties"]["environment"]["default"] == "prod"
        assert schema["properties"]["country_code"]["default"] == "in"
        assert schema["required"] == ["hid"]
    for name in (
        "identity_ums_get_user_operational_info",
        "identity_ums_get_user_info",
    ):
        assert (
            "ask for country and environment details before retrying"
            in tools[name].description
        )
        assert "reconfirm authorization" in tools[name].description


def test_identity_tools_are_available_to_their_service_group_agents(monkeypatch):
    auth_tools = {tool.name for tool in load_api_tools("auth_services")}
    session_tools = {tool.name for tool in load_api_tools("deployment")}
    communication_tools = {tool.name for tool in load_api_tools("pcomp")}
    location_tools = {tool.name for tool in load_api_tools("layout_service")}
    dds_tools = {tool.name for tool in load_api_tools("gql_router")}

    assert "identity_ums_get_user_operational_info" in auth_tools
    assert "identity_ums_get_user_info" in auth_tools
    assert "identity_session_tracking_get_sessions_for_hid" in session_tools
    assert "identity_session_tracking_get_session_state" in session_tools
    assert {
        "identity_communication_api_get_health",
        "identity_communication_consumer_get_health",
    } <= communication_tools
    assert "identity_user_service_get_health" in location_tools
    assert "identity_um_dds_get_health" in dds_tools


def test_identity_session_lookup_posts_fixed_session_filter_and_projects_response(
    monkeypatch,
):
    monkeypatch.setenv("IDENTITY_SESSION_TRACKING_API_TOKEN", "KEY test-token")
    captured = {}

    def request(method, url, **kwargs):
        captured.update(method=method, url=url, **kwargs)
        return _Response(
            {
                "sessions_count": 1,
                "sessions": [
                    {
                        "session_id": "sensitive-session",
                        "service_entity_id": "sensitive-user",
                        "status": "ACTIVE",
                        "app_version": "1.2.3",
                        "platform": "android",
                        "ip_address": "10.1.2.3",
                        "device_id": "device",
                        "meta": {"email": "person@example.com"},
                    }
                ],
            }
        )

    monkeypatch.setattr("src.agents.tools.api_tool_runtime.requests.request", request)
    tools = {tool.name: tool for tool in load_api_tools("core")}
    output = tools["identity_session_tracking_get_session_state"].invoke(
        {
            "environment": "pp",
            "service_entity_id": "identity-user",
            "session_id": "sensitive-session",
            "country_code": "in",
        }
    )

    body = json.loads(output)["body"]
    assert captured["method"] == "POST"
    assert captured["url"] == (
        "https://origin-hs-um-session-tracking-service.preprod.hotstar-labs.com"
        "/sts/v1/sessions/get-session"
    )
    assert captured["headers"]["Authorization"] == "KEY test-token"
    assert captured["headers"]["x-country-code"] == "in"
    assert captured["json"] == {
        "service_entity_id": "identity-user",
        "filters": [{"key": "session_id", "value": "sensitive-session"}],
        "terminated_sessions_needed": False,
    }
    assert body["sessions_count"] == 1
    assert len(body["sessions"]) == 1
    session = body["sessions"][0]
    assert session["status"] == "ACTIVE"
    assert session["app_version"] == "1.2.3"
    assert session["platform"] == "android"
    for field in ("session_id", "service_entity_id", "ip_address", "device_id"):
        _assert_secret_ref(session[field])
        assert session[field] != "[REDACTED]"
    assert isinstance(session["meta"], dict)
    _assert_secret_ref(session["meta"]["email"])


def test_identity_session_lookup_uses_hid_as_service_entity_with_defaults(monkeypatch):
    monkeypatch.setenv("IDENTITY_SESSION_TRACKING_API_TOKEN", "KEY test-token")
    captured = {}

    def request(method, url, **kwargs):
        captured.update(method=method, url=url, **kwargs)
        return _Response({"sessions_count": 0, "sessions": []})

    monkeypatch.setattr("src.agents.tools.api_tool_runtime.requests.request", request)
    tools = {tool.name: tool for tool in load_api_tools("core")}
    output = tools["identity_session_tracking_get_sessions_for_hid"].invoke(
        {"hid": "sensitive-user"}
    )

    assert captured["method"] == "POST"
    assert captured["url"] == (
        "https://origin-hs-um-session-tracking-service.sgp.hotstar-prod.com"
        "/sts/v1/sessions/get-session"
    )
    assert captured["headers"]["x-country-code"] == "in"
    assert captured["json"] == {
        "service_entity_id": "sensitive-user",
        "terminated_sessions_needed": False,
    }
    assert json.loads(output)["body"] == {"sessions_count": 0, "sessions": []}


def test_identity_ums_lookup_uses_secret_header_and_projects_user_response(monkeypatch):
    monkeypatch.setenv("IDENTITY_UMS_SECRET", "ums-secret")
    captured = {}

    def request(method, url, **kwargs):
        captured.update(method=method, url=url, **kwargs)
        return _Response(
            {
                "user": [
                    {
                        "hId": "sensitive-user",
                        "email": "person@example.com",
                        "phone": "+91 98765 43210",
                        "firstName": "Person",
                        "lastName": "Example",
                        "extAuthId": "external-id",
                        "isEmailVerified": True,
                        "isPhoneVerified": False,
                        "userType": "REGISTERED",
                        "joinedOn": "2026-01-01",
                    }
                ]
            }
        )

    monkeypatch.setattr("src.agents.tools.api_tool_runtime.requests.request", request)
    tools = {tool.name: tool for tool in load_api_tools("core")}
    output = tools["identity_ums_get_user_operational_info"].invoke(
        {"hid": "sensitive-user"}
    )

    body = json.loads(output)["body"]
    assert captured["method"] == "GET"
    assert captured["url"] == (
        "https://origin-hs-um-service.sgp.hotstar-prod.com"
        "/v3/users/internal/woup/user-info"
    )
    assert captured["headers"]["secret"] == "ums-secret"
    assert captured["headers"]["Content-Type"] == "application/json"
    assert captured["headers"]["X-Country-Code"] == "in"
    assert captured["params"] == {
        "userId": "sensitive-user",
        "filterBy": "hid",
    }
    assert len(body["user"]) == 1
    user = body["user"][0]
    assert user["isEmailVerified"] is True
    assert user["isPhoneVerified"] is False
    assert user["userType"] == "REGISTERED"
    assert user["joinedOn"] == "2026-01-01"
    for field in ("hId", "email", "phone", "firstName", "lastName", "extAuthId"):
        _assert_secret_ref(user[field])


def test_identity_ums_user_info_lookup_projects_source_derived_response_shape(
    monkeypatch,
):
    monkeypatch.setenv("IDENTITY_UMS_SECRET", "ums-secret")
    captured = {}

    def request(method, url, **kwargs):
        captured.update(method=method, url=url, **kwargs)
        return _Response(
            {
                "description": {
                    "user": {
                        "hId": "sensitive-user",
                        "pId": ["sensitive-profile"],
                        "email": "person@example.com",
                        "phone": "+91 98765 43210",
                        "extAuthId": "external-id",
                        "fname": "Person",
                        "lname": "Example",
                        "joinedOn": "2026-01-01",
                        "userType": "ACN",
                        "subscriptions": {"premium": "ACTIVE"},
                        "unlisted": "must-not-return",
                    }
                },
                "message": "User Found",
                "appCode": "OK",
                "cookie": ["must-not-return"],
            }
        )

    monkeypatch.setattr("src.agents.tools.api_tool_runtime.requests.request", request)
    tools = {tool.name: tool for tool in load_api_tools("core")}
    output = tools["identity_ums_get_user_info"].invoke(
        {"environment": "pp", "hid": "sensitive-user", "country_code": "in"}
    )

    body = json.loads(output)["body"]
    assert captured["method"] == "GET"
    assert captured["url"] == (
        "https://origin-hs-um-service.preprod.hotstar-labs.com"
        "/v1/web/in/user/sensitive-user/info"
    )
    assert captured["headers"]["secret"] == "ums-secret"
    assert captured["params"] == {}
    assert body["message"] == "User Found"
    assert body["appCode"] == "OK"
    user = body["description"]["user"]
    assert set(user) == {
        "hId",
        "pId",
        "email",
        "phone",
        "extAuthId",
        "fname",
        "lname",
        "joinedOn",
        "userType",
        "subscriptions",
    }
    assert user["joinedOn"] == "2026-01-01"
    assert user["userType"] == "ACN"
    assert user["subscriptions"] == {"premium": "ACTIVE"}
    for field in ("hId", "email", "phone", "extAuthId", "fname", "lname"):
        _assert_secret_ref(user[field])
    assert isinstance(user["pId"], list) and len(user["pId"]) == 1
    _assert_secret_ref(user["pId"][0])


def test_tokenized_identity_pii_can_be_reused_across_tools(monkeypatch):
    monkeypatch.setenv("IDENTITY_UMS_SECRET", "ums-secret")
    monkeypatch.setenv("IDENTITY_SESSION_TRACKING_API_TOKEN", "KEY test-token")
    captured_calls = []

    def request(method, url, **kwargs):
        captured_calls.append({"method": method, "url": url, **kwargs})
        if "user-info" in url:
            return _Response(
                {"user": [{"hId": "hid-4242", "email": "alice@example.com"}]}
            )
        return _Response({"sessions_count": 0, "sessions": []})

    monkeypatch.setattr("src.agents.tools.api_tool_runtime.requests.request", request)
    tools = {tool.name: tool for tool in load_api_tools("core")}
    state = {}
    token = current_request_context.set(
        AgentRunContext(request_state=state, tool_calls_log=[], dedup_cache={})
    )
    try:
        ums_out = json.loads(
            tools["identity_ums_get_user_operational_info"].invoke({"hid": "hid-4242"})
        )["body"]
        hid_ref = ums_out["user"][0]["hId"]
        _assert_secret_ref(hid_ref)
        assert resolve_secret_refs(hid_ref, state) == "hid-4242"

        # Pass the opaque {{secret:...}} ref directly into another tool
        tools["identity_session_tracking_get_sessions_for_hid"].invoke({"hid": hid_ref})
        assert captured_calls[-1]["json"]["service_entity_id"] == "hid-4242"
    finally:
        current_request_context.reset(token)
