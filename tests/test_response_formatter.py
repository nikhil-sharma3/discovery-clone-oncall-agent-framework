from src.agents.response_formatter import ResponseFormatter


def test_identity_response_rewrites_a_core_oncall_heading():
    response = ResponseFormatter().format_answer(
        "Investigate UMS",
        "**CORE ON-CALL**\n\nUMS is healthy.",
        {"team": "identity"},
    )

    assert response == "**IDENTITY ON-CALL**\n\nUMS is healthy."


def test_core_response_keeps_its_oncall_heading():
    response = ResponseFormatter().format_answer(
        "Investigate Core",
        "**CORE ON-CALL**\n\nCore is healthy.",
        {"team": "core"},
    )

    assert response == "**CORE ON-CALL**\n\nCore is healthy."


def test_identity_response_does_not_rewrite_core_ownership_in_body():
    response = ResponseFormatter().format_answer(
        "Investigate Identity",
        "Passport/proto remains owned by Core.",
        {"team": "identity"},
    )

    assert response == "Passport/proto remains owned by Core."
