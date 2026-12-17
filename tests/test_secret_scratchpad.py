import re
import unittest

from pydantic import BaseModel

from src.agents.tools.secret_scratchpad import (
    clear_scratchpad,
    decrypt_clipboard,
    encrypt_clipboard,
    invalidate_secret,
    reconcile_secret_clipboard,
    redact_known_secrets,
    redact_sensitive_tree,
    resolve_secret_refs,
    secret_tombstone,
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
        redacted = redact_known_secrets(
            "Bearer NestedSecret and Bearer%20NestedSecret", state
        )
        self.assertEqual(
            redacted,
            "{{secret:response.result.0.Authorization}} and "
            "{{secret:response.result.0.Authorization|path}}",
        )
        self.assertEqual(
            resolve_secret_refs(redacted, state),
            "Bearer NestedSecret and Bearer%20NestedSecret",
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

    def test_reconcile_sweeps_unreferenced_secrets_with_tombstones_and_fail_fast(self):
        state = {}
        live_ref = store_secret(state, "curl.live_token", "LiveSecret123")
        orphan_ref = store_secret(state, "curl.orphan_token", "OrphanSecret456")
        evicted_ref = store_secret(state, "curl.evicted_token", "EvictedSecret789")

        state["_evidence_outputs"] = {
            "ev-live": f"token={live_ref}",
            "ev-evicted": f"token={evicted_ref}",
        }
        stats = reconcile_secret_clipboard(
            state,
            live_roots=[{"entries": {"ev-live": {"payload": f"token={live_ref}"}}}],
            include_evidence_outputs=False,
        )
        self.assertEqual(stats, {"swept": 2, "kept": 1})
        self.assertEqual(resolve_secret_refs(live_ref, state), "LiveSecret123")
        self.assertEqual(
            secret_tombstone(state, "curl.orphan_token")["reason"], "swept"
        )
        self.assertEqual(
            secret_tombstone(state, "curl.evicted_token")["reason"], "swept"
        )

        for ref in (orphan_ref, evicted_ref):
            with self.assertRaises(ValueError) as ctx:
                resolve_secret_refs(ref, state)
            self.assertIn("swept", str(ctx.exception))
            self.assertIn("Do not retry", str(ctx.exception))

    def test_encrypt_decrypt_clipboard_preserves_tombstones_and_restore_clears_tombstone(
        self,
    ):
        state = {}
        live_ref = store_secret(state, "auth.live", "LiveTokenABC")
        dead_ref = store_secret(state, "auth.dead", "DeadTokenXYZ")
        self.assertTrue(invalidate_secret(state, "auth.dead", reason="invalidated"))

        blob = encrypt_clipboard(state, key="unit-test-key", aad="conv-42")
        self.assertIsNotNone(blob)

        restored = {}
        self.assertTrue(
            decrypt_clipboard(blob, restored, key="unit-test-key", aad="conv-42")
        )
        self.assertEqual(resolve_secret_refs(live_ref, restored), "LiveTokenABC")
        self.assertEqual(
            secret_tombstone(restored, "auth.dead")["reason"], "invalidated"
        )
        with self.assertRaises(ValueError) as ctx:
            resolve_secret_refs(dead_ref, restored)
        self.assertIn("invalidated", str(ctx.exception))
        self.assertIn("Do not retry", str(ctx.exception))

        # Re-storing a tombstoned key clears its tombstone
        store_secret(restored, "auth.dead", "FreshToken999")
        self.assertIsNone(secret_tombstone(restored, "auth.dead"))
        self.assertEqual(resolve_secret_refs(dead_ref, restored), "FreshToken999")

    def test_bidirectional_redaction_idempotency_and_non_secret_literals(self):
        from src.agents.tools.secret_scratchpad import redact_text_secrets

        state = {}
        self.assertEqual(store_secret(state, "curl1.input.body.token", "null"), "null")
        self.assertEqual(
            redact_known_secrets('{"next_offset": null, "badge": null}', state),
            '{"next_offset": null, "badge": null}',
        )

        # URL double-redaction is idempotent and restores exact original encoding
        url_text = (
            "https://user:pass_12345@example.com/a"
            "?access_token=tok_abc%20def&paginationToken=null#Key12345678901234567890"
        )
        red1 = redact_text_secrets(url_text, state, "t")
        red2 = redact_text_secrets(red1, state, "t")
        self.assertEqual(red1, red2)
        self.assertEqual(resolve_secret_refs(red1, state), url_text)

        # Auth scheme word "Bearer" is not redacted as a secret, and short secrets respect word boundaries
        st2 = {}
        auth_line = "Authorization: Bearer tok_1234567890"
        red_auth = redact_text_secrets(auth_line, st2, "t")
        self.assertIn("Authorization: Bearer {{secret:", red_auth)
        self.assertEqual(resolve_secret_refs(red_auth, st2), auth_line)

        st3 = {}
        short_line = "password=pass and bypass the compass"
        red_short = redact_text_secrets(short_line, st3, "t")
        self.assertEqual(
            red_short, "password={{secret:t.password}} and bypass the compass"
        )
        self.assertEqual(resolve_secret_refs(red_short, st3), short_line)


if __name__ == "__main__":
    unittest.main()
