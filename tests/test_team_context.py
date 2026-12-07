import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import get_args

import pytest

from src.agents.agent_context import AgentRole
from src.agents.team_context import BUNDLED_CONTEXT_DIR


def test_alternate_profile_is_used_by_planner_agents_and_tools(tmp_path):
    profile = tmp_path / "team"
    shutil.copytree(BUNDLED_CONTEXT_DIR, profile)
    catalog = json.loads((profile / "catalog.json").read_text())
    (profile / "catalog.json").write_text(
        json.dumps({role: f"Example {role}" for role in catalog})
    )
    for role in catalog:
        (profile / f"{role}.md").write_text(f"Example {role} knowledge")
    (profile / "core_role.md").write_text("Coordinator for {{architecture}}")
    (profile / "coralogix/reference.json").write_text(
        json.dumps(
            {
                "intro": "Example references",
                "description": "Example telemetry",
                "topics": {"regional_baseline": "topology.md"},
            }
        )
    )
    (profile / "shared.md").write_text("Example shared context")
    (profile / "coralogix/topology.md").write_text("Example regional map")
    (profile / "deployment.json").write_text(
        json.dumps(
            {
                "harness_repository": "hotstar/example-pipelines",
                "cluster_regions": {"example": "eu-west-3"},
            }
        )
    )
    (profile / "launchdarkly_projects.json").write_text(
        '{"example-flags":"Example team"}'
    )
    (profile / "repositories.json").write_text(
        json.dumps(
            {
                "roles": {role: ["example-service"] for role in catalog},
                "references": [],
                "shared": [],
                "refresh": ["example-service"],
            }
        )
    )
    env = {**os.environ, "AGENT_TEAM_CONTEXT_DIR": str(profile)}
    subprocess.run(
        [
            sys.executable,
            "-c",
            """
import json
from pydantic import ValidationError
from src.agents.agent_routing_config import AGENT_CATALOG, CORE_PLANNING_PROMPT, SERVICE_AGENT_PROMPTS
from src.agents.tools.api_tool_loader import load_api_tools
from src.agents.tools.coralogix_context import create_coralogix_context_tools
from src.agents.tools.launchdarkly_tools import Environments
from src.agents.tools.remote_mcp_tools import SERVICE_REPOSITORIES, _eks_region_for_cluster
from src.integrations.repository_cache import APPROVED_REPOSITORIES

assert AGENT_CATALOG["deployment"] == "Example deployment"
assert "Example core knowledge" in CORE_PLANNING_PROMPT
for role, prompt in SERVICE_AGENT_PROMPTS.items():
    assert f"Example {role} knowledge" in prompt
    assert "Backend Foundations" not in prompt and "hs-core-page-compositor" not in prompt
deployment = SERVICE_AGENT_PROMPTS["deployment"]
assert all(term in deployment for term in ("example-pipelines", "Example regional map", "local_harness_list_executions"))
tool = create_coralogix_context_tools()[0]
assert tool.description == "Example telemetry"
assert (
    tool.invoke({"topics": ["regional_baseline"]})
    == "Example references\\n\\n---\\n\\nTopic: regional_baseline\\nExample regional map"
)
schema = json.dumps(tool.args_schema.model_json_schema())
assert "regional_baseline" in schema and "topology" not in schema
try:
    tool.invoke({"topics": ["topology"]})
except ValidationError:
    pass
else:
    raise AssertionError("BFF topic is still accessible in the example team profile")
assert _eks_region_for_cluster("cluster-example") == "eu-west-3"
assert _eks_region_for_cluster("cluster-apse1") is None
assert SERVICE_REPOSITORIES["deployment"] == APPROVED_REPOSITORIES == ("example-service",)
assert Environments(project="example-flags").project == "example-flags"
try:
    Environments(project="hs-core-page-composi")
except ValidationError:
    pass
else:
    raise AssertionError("default team's project is still accessible")
assert not load_api_tools()
""",
        ],
        cwd=Path(__file__).resolve().parents[1],
        env=env,
        check=True,
    )


def test_missing_advertised_context_topic_fails_validation(tmp_path, monkeypatch):
    from src.agents import team_context

    monkeypatch.setattr(team_context, "TEAM_CONTEXT_DIR", tmp_path)
    with pytest.raises(ValueError, match="advertises missing topics: missing_topic"):
        team_context.validate_context_reference(
            "example",
            {
                "intro": "Example",
                "description": "Example context",
                "topics": {"missing_topic": "missing.md"},
            },
        )
    with pytest.raises(ValueError, match="must resolve inside"):
        team_context.validate_context_reference(
            "example",
            {
                "intro": "Example",
                "description": "Example context",
                "topics": {"escaped_topic": "../outside.md"},
            },
        )


def test_missing_profile_reader_is_disabled_when_not_referenced(tmp_path, monkeypatch):
    from src.agents import team_context
    from src.agents.tools.profile_context_tool import create_profile_context_tool

    monkeypatch.setattr(team_context, "TEAM_CONTEXT_DIR", tmp_path)
    assert (
        create_profile_context_tool(
            area="coralogix",
            tool_name="read_coralogix_context",
            agent_roles=list(get_args(AgentRole)),
        )
        == []
    )


def test_profile_rejects_instructions_for_an_unconfigured_context_reader(
    tmp_path, monkeypatch
):
    from src.agents import team_context

    profile = tmp_path / "team"
    shutil.copytree(BUNDLED_CONTEXT_DIR, profile)
    (profile / "coralogix/reference.json").unlink()
    (profile / "core.md").write_text("Use read_coralogix_context for orientation.")
    monkeypatch.setattr(team_context, "TEAM_CONTEXT_DIR", profile)
    with pytest.raises(ValueError, match="references read_coralogix_context"):
        team_context.validate_team_profile(set(get_args(AgentRole)))


def test_profile_requires_explicit_repository_scope_for_every_role(
    tmp_path, monkeypatch
):
    from src.agents import team_context

    profile = tmp_path / "team"
    shutil.copytree(BUNDLED_CONTEXT_DIR, profile)
    repositories_path = profile / "repositories.json"
    repositories = json.loads(repositories_path.read_text())
    repositories["roles"].pop("deployment")
    repositories_path.write_text(json.dumps(repositories))
    monkeypatch.setattr(team_context, "TEAM_CONTEXT_DIR", profile)
    with pytest.raises(ValueError, match=r"missing=\['deployment'\]"):
        team_context.validate_team_profile(set(get_args(AgentRole)))
