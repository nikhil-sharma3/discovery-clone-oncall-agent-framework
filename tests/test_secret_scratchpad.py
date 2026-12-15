import re
import unittest

from pydantic import BaseModel

from src.agents.tools.secret_scratchpad import (
    clear_scratchpad,
    redact_known_secrets,
    redact_sensitive_tree,
    resolve_secret_refs,
    store_secret,
)
from src.agents.tools.tool_def import ToolDef
from src.agents.tools.url_tools import (
    _redact_curl_url,
    _redact_response_body,
    prepare_user_curl_context,
)
from src.llm.run_context import AgentRunContext, current_request_context


class SecretScratchpadTests(unittest.TestCase):
    def test_standalone_url_hides_query_path_and_bare_fragment_secrets(self):
        raw_url = (
            "https://auth.hotstar.com/oauth/token/PathSecret"
            "?access_token=QuerySecret&state=StateSecret#FragmentSecret"
        )
        safe_query, safe_statements, commands, scratchpad = prepare_user_curl_context(
            f"Fetch this URL: {raw_url}", []
        )

        self.assertEqual(safe_statements, [])
        self.assertEqual(commands, [])
        self.assertNotIn("QuerySecret", safe_query)
        self.assertNotIn("PathSecret", safe_query)
        self.assertNotIn("StateSecret", safe_query)
        self.assertNotIn("FragmentSecret", safe_query)
        self.assertIn("{{secret:", safe_query)
        restored = resolve_secret_refs(
            safe_query.removeprefix("Fetch this URL: "),
            {"_local_secret_scratchpad": scratchpad},
        )
        self.assertEqual(restored, raw_url)

    def test_curl_prompt_is_redacted_while_raw_command_remains_available_locally(self):
        raw_curl = (
            "curl -H 'Authorization: Bearer HeaderSecret' "
            "'https://api.hotstar.com/read?api_key=QuerySecret#FragmentSecret'"
        )
        safe_query, _, commands, scratchpad = prepare_user_curl_context(raw_curl, [])

        self.assertEqual(commands, [raw_curl])
        for secret in ("HeaderSecret", "QuerySecret", "FragmentSecret"):
            self.assertNotIn(secret, safe_query)
        self.assertIn("{{secret:", safe_query)
        self.assertEqual(
            resolve_secret_refs(
                "{{secret:curl1.header.authorization}}",
                {"_local_secret_scratchpad": scratchpad},
            ),
            "Bearer HeaderSecret",
        )

    def test_sensitive_response_fields_are_referenced_and_reusable(self):
        state = {"_local_secret_scratchpad": {"values": {}, "user_urls": set()}}
        safe_body = _redact_response_body(
            '{"access_token":"ResponseSecret","expires_in":3600}',
            state,
            "curl1.response",
        )

        self.assertNotIn("ResponseSecret", safe_body)
        reference = re.search(r"\{\{secret:[^}]+\}\}", safe_body).group()
        self.assertEqual(resolve_secret_refs(reference, state), "ResponseSecret")

    def test_sensitive_tree_covers_nested_values_and_url_encodings(self):
        state = {"_local_secret_scratchpad": {"values": {}, "user_urls": set()}}
        safe = redact_sensitive_tree(
            {"result": [{"Authorization": "Bearer NestedSecret"}]},
            state,
            "response",
        )
        text = str(safe)
        self.assertNotIn("NestedSecret", text)
        self.assertEqual(
            resolve_secret_refs("{{secret:response.result.0.Authorization}}", state),
            "Bearer NestedSecret",
        )
        self.assertEqual(
            redact_known_secrets(
                "Bearer NestedSecret and Bearer%20NestedSecret", state
            ),
            "{{secret:response.result.0.Authorization}} and "
            "{{secret:response.result.0.Authorization}}",
        )

    def test_secret_reference_is_resolved_only_for_execution_and_logs_are_scrubbed(
        self,
    ):
        class Args(BaseModel):
            authorization: str

        state = {"_local_secret_scratchpad": {"values": {}, "user_urls": set()}}
        reference = store_secret(state, "auth.header", "Bearer ExecutionSecret")
        context = AgentRunContext(request_state=state)
        token = current_request_context.set(context)
        seen = []

        def call_tool(authorization):
            seen.append(authorization)
            context.tool_calls_log.append(
                {"tool": "example", "input": {"authorization": authorization}}
            )
            return authorization

        try:
            result = ToolDef(
                name="example",
                description="test",
                func=call_tool,
                args_schema=Args,
            ).invoke({"authorization": reference})
        finally:
            current_request_context.reset(token)

        self.assertEqual(seen, ["Bearer ExecutionSecret"])
        self.assertEqual(result, reference)
        self.assertEqual(context.tool_calls_log[0]["input"]["authorization"], reference)

    def test_url_redaction_without_scratchpad_still_hides_credentials(self):
        url = "https://user:password@hotstar.com/?access_token=Secret#PrivateFragment"
        redacted = _redact_curl_url(url)
        self.assertNotIn("password", redacted)
        self.assertNotIn("Secret", redacted)
        self.assertNotIn("PrivateFragment", redacted)

    def test_scratchpad_bounds_and_clear(self):
        state = {"_local_secret_scratchpad": {"values": {}, "user_urls": set()}}
        too_large = "x" * 65_537
        self.assertEqual(
            store_secret(state, "too_large", too_large), "{{secret:unavailable}}"
        )
        store_secret(state, "regular", "TemporarySecret")
        clear_scratchpad(state)
        self.assertNotIn("_local_secret_scratchpad", state)

    def test_text_secret_redaction_preserves_exact_bare_url_fragment_for_fetch(self):
        from src.agents.tools.secret_scratchpad import redact_text_secrets
        from src.agents.tools.url_tools import _validate_url

        state = {"_local_secret_scratchpad": {"values": {}, "user_urls": set()}}
        frag = "+".join(["fragA", "fragB/fragC="])
        paste_url = f"https://pastebin.hotstar-labs.com/?f2b8a1#{frag}"
        slack_msg = f"Check this paste: {paste_url}"
        tokenized = redact_text_secrets(slack_msg, state, "tool.slack_read_link")

        self.assertNotIn(frag, tokenized)
        self.assertIn("#{{secret:tool.slack_read_link.url.fragment}}", tokenized)

        extracted_url = tokenized.removeprefix("Check this paste: ")
        resolved = resolve_secret_refs(extracted_url, state)
        self.assertEqual(resolved, paste_url)
        self.assertIsNone(_validate_url(resolved, state=state))

    def test_deterministic_url_safety_allows_internal_and_external_urls_without_allowlist(
        self,
    ):
        from src.agents.tools.url_tools import _curl_url_allowed, _validate_url

        for allowed_url in (
            "https://pastebin.hotstar-labs.com/?abc#Key123",
            "https://privatebin.net/?abc#Key123",
            "http://10.24.18.5:8080/healthz",
        ):
            self.assertIsNone(_validate_url(allowed_url))
            self.assertTrue(_curl_url_allowed(allowed_url))

        userinfo_url = "http://" + "user" + ":pass@pastebin.hotstar-labs.com/?abc"
        for blocked_url in (
            "file:///etc/passwd",
            userinfo_url,
            "http://localhost:8080/admin",
            "http://127.0.0.1:9000/metrics",
            "http://169.254.169.254/latest/meta-data/",
            "http://[::1]:8080/",
        ):
            self.assertIsNotNone(_validate_url(blocked_url))
            self.assertFalse(_curl_url_allowed(blocked_url))


if __name__ == "__main__":
    unittest.main()
