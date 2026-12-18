from src.agents.identity_profile import (
    EXTERNAL_DEPENDENCIES,
    IDENTITY_AGENT_CATALOG,
    IDENTITY_HARNESS_PROJECT,
    IDENTITY_PLANNER_CONTEXT,
    IDENTITY_REPOSITORIES,
    IDENTITY_SERVICES,
    identity_agent_prompt,
    identity_planning_prompt,
)
from src.agents.launchdarkly_projects import SERVICE_PROJECTS, projects_for_team
from src.agents.team_config import team_launchdarkly_projects


def test_identity_profile_owns_current_identity_services_only():
    owned = {
        repository
        for repositories in IDENTITY_REPOSITORIES.values()
        for repository in repositories
    }

    assert "hs-um-dds" in owned
    assert "um-token-service" not in owned
    assert "seceng-device-fingerprint-service" not in owned
    assert "passport-go" not in owned


def test_cross_team_dependencies_are_explicit():
    assert "seceng-device-fingerprint-service" in EXTERNAL_DEPENDENCIES["trust"]
    assert "passport-proto" in EXTERNAL_DEPENDENCIES["core_contracts"]


def test_owner_provided_deployment_and_flag_mappings_are_preserved():
    assert IDENTITY_HARNESS_PROJECT == "identity"
    assert IDENTITY_SERVICES["user_management"]["harness_services"] == ("hs-um",)
    assert IDENTITY_SERVICES["um_dds"]["launchdarkly_projects"]["prod"] == "um-dds-prod"
    assert team_launchdarkly_projects()["um-comms-np"] == "identity communication (pp)"
    assert team_launchdarkly_projects()["um-comms-prod"] == "identity communication (prod)"
    assert SERVICE_PROJECTS["um-comms-prod"] == "identity communication (prod)"
    assert projects_for_team("identity")["um-comms-prod"] == "identity communication (prod)"
    assert "um-comms-prod" in SERVICE_PROJECTS


def test_planner_context_contains_a_versioned_non_runtime_architecture_map():
    assert "Confluence page 4381345675, version 15" in IDENTITY_PLANNER_CONTEXT
    assert "flowchart LR" in IDENTITY_PLANNER_CONTEXT
    assert "not live evidence" in IDENTITY_PLANNER_CONTEXT


def test_identity_agent_catalog_covers_each_service_group_and_operations():
    catalog = " ".join(IDENTITY_AGENT_CATALOG.values()).casefold()

    assert "ums agent" in catalog
    assert "communication agent" in catalog
    assert "location agent" in catalog
    assert "um-dds agent" in catalog
    assert "session agent" in catalog
    assert "identity configuration agent" in catalog
    assert "identity telemetry agent" in catalog


def test_identity_agent_prompt_binds_a_framework_role_to_identity_scope():
    prompt = identity_agent_prompt(
        "auth_services", "You are CORE. Use evidence before conclusions."
    )

    assert "UMS agent" in prompt
    assert "um-user-management-service" in prompt
    assert "Use evidence before conclusions." in prompt
    assert "You are Identity Lead." in prompt
    assert "never CORE or CORE ON-CALL" in prompt


def test_identity_planner_never_inherits_core_as_its_team_identity():
    prompt = identity_planning_prompt("You are CORE. CORE collates the answer.")

    assert "You are Identity Lead." in prompt
    assert "Identity Lead collates the answer." in prompt
    assert "never CORE or CORE ON-CALL" in prompt
