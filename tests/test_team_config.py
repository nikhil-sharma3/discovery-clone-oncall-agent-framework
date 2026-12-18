from src.agents import team_config
from src.agents.configured_team_profile import (
    team_agent_catalog,
    team_agent_prompt,
    team_planning_prompt,
)


def test_team_launchdarkly_projects_discovers_new_team_configuration(
    tmp_path, monkeypatch
):
    (tmp_path / "payments.yaml").write_text(
        """
version: 1
team: payments
services:
  ledger:
    launchdarkly_projects:
      pp: payments-ledger-np
      prod: payments-ledger-prod
""".strip()
    )
    monkeypatch.setattr(team_config, "_TEAM_CONFIG_DIR", tmp_path)
    team_config.read_team_config.cache_clear()

    projects = team_config.team_launchdarkly_projects()

    assert projects == {
        "payments-ledger-np": "payments ledger (pp)",
        "payments-ledger-prod": "payments ledger (prod)",
    }
    team_config.read_team_config.cache_clear()


def test_generic_team_profile_uses_declared_identity_configuration():
    assert "identity" in team_config.configured_teams()
    assert "um-communication-service" in team_config.team_repositories("identity")
    assert team_agent_catalog("identity")["pcomp"].startswith("Communication")
    assert "Communication API" in team_agent_prompt(
        "identity", "pcomp", "You are CORE."
    )
    assert "Identity Lead" in team_planning_prompt("identity", "You are CORE.")
