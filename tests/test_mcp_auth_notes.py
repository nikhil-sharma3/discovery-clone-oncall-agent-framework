import asyncio
import json
import shutil
import subprocess
import unittest
from html.parser import HTMLParser
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from src.agents.agent_context import AgentContext
from src.agents.orchestrator_agent import OrchestratorAgent
from src.integrations.mcp_auth import (
    append_authentication_note,
    authentication_notes,
    capture_authentication_failure,
)
from src.integrations.slack.formatting import SlackFormattingMixin
from src.llm.run_context import AgentRunContext, current_request_context
from src.services.metrics import call_mcp

LOGIN = "https://origin-bifrost.example/workspace/mcp-sessions/auth?flow=AbC-123&extra=Case#t=Case__Sensitive__A_B%2B%2F(a)#tail"  # noqa: E501


def challenge(url=LOGIN, *, error=True):
    return SimpleNamespace(
        isError=error,
        content=[
            SimpleNamespace(
                text=f"Authentication required for harness. Open this URL: {url} IMPORTANT: include #."
            )
        ],
    )


class AuthenticationNoteTests(unittest.TestCase):
    def test_attachment_bytes_are_cleared_when_query_result_is_built(self):
        attachment_data = {
            "image-ref": {"data": "base64-image", "mime_type": "image/png"}
        }
        ctx = AgentContext(
            query="Inspect screenshot",
            agent_role="core",
            request_state={"_mcp_content_outputs": attachment_data},
        )
        orchestrator = OrchestratorAgent.__new__(OrchestratorAgent)
        orchestrator._config = SimpleNamespace(
            collaboration_max_rounds=3, investigation_max_input_tokens=400000
        )

        result = orchestrator._build_result(
            ctx, "The image shows an error.", agent_info={}
        )

        self.assertNotIn("_mcp_content_outputs", ctx.request_state)
        self.assertEqual(attachment_data, {})
        self.assertNotIn("base64-image", str(result))

    def test_final_response_always_appends_complete_link_even_on_error(self):
        ctx = AgentContext(query="Inspect deployment", agent_role="deployment")
        capture_authentication_failure("harness", challenge(), state=ctx.request_state)
        orchestrator = OrchestratorAgent.__new__(OrchestratorAgent)
        orchestrator._config = SimpleNamespace(
            collaboration_max_rounds=3, investigation_max_input_tokens=400000
        )
        for failed in [False, True]:
            result = orchestrator._build_result(
                ctx, "Partial findings.", agent_info={}, error=failed
            ).to_dict()
            self.assertIn(
                "Special note — MCP authentication required", result["response"]
            )
            self.assertIn(LOGIN, result["response"])
            self.assertTrue(result["response"].startswith("Partial findings."))
            self.assertEqual(
                result["authentication_required"],
                [{"provider": "harness", "urls": [LOGIN]}],
            )

    def test_duplicate_links_are_deduplicated_and_context_does_not_leak(self):
        state = {}
        capture_authentication_failure("harness", challenge(), state=state)
        capture_authentication_failure("harness", challenge(), state=state)
        notes = authentication_notes(state)
        self.assertEqual(notes[0]["urls"], [LOGIN])
        self.assertEqual(append_authentication_note("ok", notes).count(LOGIN), 1)
        self.assertEqual(
            append_authentication_note("other query", authentication_notes({})),
            "other query",
        )

    def test_json_and_structured_auth_challenges_preserve_encoded_urls(self):
        for result in [
            SimpleNamespace(
                isError=True,
                content=[
                    SimpleNamespace(
                        text=json.dumps({"error": "AUTH_REQUIRED", "url": LOGIN})
                    )
                ],
            ),
            SimpleNamespace(
                isError=False,
                content=[],
                structuredContent={
                    "error": {"code": "AUTH_REQUIRED", "auth_url": LOGIN}
                },
            ),
            challenge(error=False),
        ]:
            with self.subTest(result=result):
                state = {}
                self.assertTrue(
                    capture_authentication_failure("github", result, state=state)
                )
                self.assertEqual(authentication_notes(state)[0]["urls"], [LOGIN])

    def test_long_fragment_survives_and_no_link_is_invented_when_missing(self):
        url = LOGIN + "X" * 5000
        state = {}
        capture_authentication_failure("harness", challenge(url), state=state)
        self.assertIn(
            url, append_authentication_note("ok", authentication_notes(state))
        )
        missing = {}
        capture_authentication_failure(
            "github",
            RuntimeError("HTTP 401 Unauthorized for https://proxy.example/mcp"),
            state=missing,
        )
        note = append_authentication_note("ok", authentication_notes(missing))
        self.assertIn("did not return a login URL", note)
        self.assertNotIn("https://proxy.example/mcp", note)

    def test_successful_code_or_document_content_and_non_auth_failures_do_not_trigger_notes(
        self,
    ):
        for result in [
            SimpleNamespace(
                isError=False,
                content=[],
                structuredContent={"body": f"Authentication required: {LOGIN}"},
            ),
            SimpleNamespace(
                isError=False,
                content=[
                    SimpleNamespace(text=f"Readme:\nAuthentication required: {LOGIN}")
                ],
            ),
            SimpleNamespace(
                isError=True,
                content=[SimpleNamespace(text="Tool has been removed from the server")],
            ),
        ]:
            state = {}
            self.assertFalse(
                capture_authentication_failure("github", result, state=state)
            )
            self.assertEqual(authentication_notes(state), [])

    def test_slack_preserves_parentheses_underscores_encoding_and_fragment(self):
        note = append_authentication_note(
            "Partial findings.", [{"provider": "harness", "urls": [LOGIN]}]
        )
        rendered = SlackFormattingMixin._markdown_to_mrkdwn(note)
        self.assertIn(f"<{LOGIN}|Authenticate Harness>", rendered)
        self.assertIn("*Special note", rendered)

    @unittest.skipUnless(
        shutil.which("node"), "Node is only needed for the client-rendering test"
    )
    def test_playground_link_destination_preserves_the_entire_authentication_url(self):
        page = (
            Path(__file__).parents[1] / "src/api/templates/playground.html"
        ).read_text()
        functions = page[
            page.index("      function escapeHtml(") : page.index(
                "      function renderMarkdown("
            )
        ]
        note = append_authentication_note(
            "ok", [{"provider": "harness", "urls": [LOGIN]}]
        )
        script = (
            functions + "\nconsole.log(renderInlineMarkdown(" + json.dumps(note) + "));"
        )
        html = subprocess.check_output(["node", "-e", script], text=True)

        class Links(HTMLParser):
            def handle_starttag(self, tag, attrs):
                if tag == "a":
                    self.href = dict(attrs)["href"]

        parser = Links()
        parser.feed(html)
        self.assertEqual(parser.href, LOGIN)


class AuthenticationCaptureTests(unittest.IsolatedAsyncioTestCase):
    async def test_collaborating_agents_capture_all_providers_in_the_same_request(self):
        state = {}

        async def invoke(provider, url):
            token = current_request_context.set(AgentRunContext(request_state=state))
            try:
                session = SimpleNamespace(
                    call_tool=AsyncMock(return_value=challenge(url))
                )
                await asyncio.to_thread(
                    asyncio.run, call_mcp(session, "read", {}, provider=provider)
                )
            finally:
                current_request_context.reset(token)

        other = LOGIN.replace("AbC-123", "github-flow")
        await asyncio.gather(invoke("harness", LOGIN), invoke("github", other))
        notes = {item["provider"]: item["urls"] for item in authentication_notes(state)}
        self.assertEqual(notes, {"harness": [LOGIN], "github": [other]})
        self.assertEqual(authentication_notes({}), [])

    async def test_transport_auth_error_is_captured_before_the_client_wraps_it(self):
        state = {}
        token = current_request_context.set(AgentRunContext(request_state=state))
        try:
            session = SimpleNamespace(
                call_tool=AsyncMock(
                    side_effect=RuntimeError(f"Authentication required. Login: {LOGIN}")
                )
            )
            with self.assertRaises(RuntimeError):
                await call_mcp(session, "read", {}, provider="harness")
        finally:
            current_request_context.reset(token)
        self.assertEqual(authentication_notes(state)[0]["urls"], [LOGIN])
