import pytest

from src.agents.team_router import TeamRouter


def router() -> TeamRouter:
    return TeamRouter({"core", "identity"})


def test_defaults_to_core_without_a_handoff_marker():
    route = router().route("Investigate the current incident")

    assert route.team == "core"
    assert route.query == "Investigate the current incident"
    assert route.source == "default"


def test_identity_marker_selects_identity_before_planning():
    route = router().route(
        "<@UBOT> please investigate [[oncall-team:identity]] the failing login flow",
        allow_marker=True,
    )

    assert route.team == "identity"
    assert route.query == "<@UBOT> please investigate  the failing login flow"
    assert route.source == "slack_marker"


def test_explicit_team_request_overrides_default():
    route = router().route("Check session tracking", requested_team="identity")

    assert route.team == "identity"
    assert route.source == "request"


@pytest.mark.parametrize(
    "query",
    [
        "[[oncall-team:unknown]] investigate",
        "[[oncall-team:core]] [[oncall-team:identity]] investigate",
    ],
)
def test_rejects_unknown_or_ambiguous_markers(query):
    with pytest.raises(ValueError, match="unknown or ambiguous"):
        router().route(query)


def test_rejects_a_marker_from_an_untrusted_source():
    with pytest.raises(ValueError, match="Untrusted"):
        router().route("[[oncall-team:identity]] investigate")
