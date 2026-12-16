from src.agents.team_labels import agent_progress_label, coordinator_label


def test_identity_uses_identity_lead_and_qualified_agent_labels():
    state = {"team": "identity"}

    assert coordinator_label(state) == "Identity Lead"
    assert agent_progress_label("core", state) == "Identity Lead"
    assert agent_progress_label("atlassian", state) == "Identity Atlassian"
    assert agent_progress_label("identity_core", state) == "Identity Lead"


def test_core_keeps_its_existing_labels():
    assert coordinator_label({"team": "core"}) == "CORE"
    assert agent_progress_label("core", {"team": "core"}) == "CORE"
    assert agent_progress_label("atlassian", {"team": "core"}) == "Atlassian"
