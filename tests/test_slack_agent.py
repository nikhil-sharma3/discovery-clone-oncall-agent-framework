import asyncio
import os
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from src.integrations.slack.agent import (
    SlackAgentMixin,
    _slack_conversation_id,
    is_unsupported_media_file,
    normalize_slack_message_text,
    parse_slack_mrkdwn,
)


class _FakeResponse:
    def __init__(
        self,
        status_code=200,
        chunks=None,
        content_type="application/octet-stream",
        content_length=None,
    ):
        self.status_code = status_code
        self._chunks = chunks or []
        self.headers = {"content-type": content_type}
        if content_length is not None:
            self.headers["content-length"] = str(content_length)

    def iter_content(self, chunk_size=65536):
        yield from self._chunks

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


class DummySlackBot(SlackAgentMixin):
    def __init__(
        self,
        agent,
        threads=None,
        bot_id="U0BOT123",
        users=None,
        bot_token="test-slack-cred",
    ):
        self.agent = agent
        self._threads = threads or {}
        self._bot_id = bot_id
        self._users = users or {}
        self._investigation_notes = {}
        self._pending_clarifications = {}
        self._webclient = Mock()
        self._webclient.token = bot_token
        self._webclient.users_info = Mock(side_effect=self._lookup_user)
        self.services = SimpleNamespace(
            session_factory=None,
            rate_limiter=SimpleNamespace(
                get_current_usage=lambda: {"is_at_limit": False}
            ),
        )
        self.replies = []
        self.feedback_prompts = []

    def _lookup_user(self, user: str) -> dict:
        name = self._users.get(user)
        if not name:
            raise RuntimeError("user not found")
        return {
            "user": {"id": user, "profile": {"display_name": name, "real_name": name}}
        }

    async def _get_bot_user_id(self) -> str:
        return self._bot_id

    async def _read_thread(self, channel_id: str, thread_ts: str) -> list[dict]:
        key = (channel_id, thread_ts)
        val = self._threads.get(key)
        if isinstance(val, Exception):
            raise val
        return list(val or [])

    def _visible_thread_messages(self, messages, current_ts, bot_id):
        return [m for m in messages if str(m.get("ts") or "") != str(current_ts)]

    def _estimate_thread_context_tokens(self, query, messages, current_ts, bot_id):
        return len(query) // 4

    def _format_token_estimate(self, tokens: int) -> str:
        return f"{tokens} tokens"

    async def _set_assistant_status(
        self, channel_id: str, thread_ts: str, status: str
    ) -> None:
        pass

    async def _resolve_user_email(self, user_id: str) -> str:
        return f"{user_id.lower()}@hotstar.com"

    def _needs_clarification(self, result: dict) -> bool:
        return bool(result.get("needs_clarification"))

    def _format_response(self, result: dict) -> str:
        return str(result.get("response") or "")

    async def _reply_in_thread(
        self, *, channel_id: str, thread_ts: str, text: str, user_id: str
    ) -> str:
        ts = f"176579300{len(self.replies) + 1}.000100"
        self.replies.append(
            {"channel_id": channel_id, "thread_ts": thread_ts, "text": text, "ts": ts}
        )
        return ts

    def _remember_thread_note(
        self, channel_id: str, thread_ts: str, posted_ts: str, result: dict
    ) -> None:
        if result.get("investigation_context") is not None:
            self._investigation_notes[(channel_id, thread_ts, posted_ts)] = result[
                "investigation_context"
            ]

    async def _record_audit_and_tokens(self, **kwargs) -> str:
        return "qid-1"

    async def _record_audit(self, **kwargs) -> None:
        pass

    async def _post_feedback_prompt(
        self, channel_id: str, thread_ts: str, query_id: str
    ) -> None:
        self.feedback_prompts.append((channel_id, thread_ts, query_id))


class SlackMrkdwnAndParityTests(unittest.TestCase):
    def setUp(self):
        from src.integrations.slack import agent as slack_agent_mod

        slack_agent_mod._SLACK_CLIPBOARD_FALLBACK.clear()
        slack_agent_mod._SLACK_EVIDENCE_FALLBACK.clear()

    def test_parse_slack_mrkdwn_preserves_privatebin_fragments_dates_and_code_spans(
        self,
    ):
        frag1 = "_".join(["frag", "alpha", "beta", "gamma"])
        url1 = f"https://pastebin.hotstar.com/?a61a31d3f85f6e74#{frag1}"
        truncated_label = f"https://pastebin.hotstar.com/?a61a31d3f85f6e74#{frag1[:8]}…"
        raw = (
            f"<@U0BOT123> check <{url1}|{truncated_label}> in <#C0123ABC|hs-oncall> "
            "cc <@U999> <!subteam^S123|@auth-team> at <!date^1765792672^{date_num} {time}|Dec 15, 2025 09:57> "
            "&amp; `if (a < b && c > d)`"
        )
        cleaned = parse_slack_mrkdwn(
            raw, bot_user_id="U0BOT123", user_names={"U999": "Vishvajeet Patil"}
        )
        self.assertEqual(
            cleaned,
            f"check {url1} in #hs-oncall cc @Vishvajeet Patil @auth-team "
            "at Dec 15, 2025 09:57 (2025-12-15 09:57:52 UTC) & `if (a < b && c > d)`",
        )

    def test_normalize_slack_message_extracts_blocks_and_bot_attachments_as_seen_by_humans(
        self,
    ):
        frag = "_".join(["paste", "secret", "fragment"])
        paste_url = f"https://pastebin.hotstar.com/?7d1e1ecd261cec99#{frag}"
        alert_msg = {
            "bot_id": "B0ALERT",
            "text": "Alert triggered",
            "blocks": [
                {
                    "type": "header",
                    "text": {"type": "plain_text", "text": "UM Logout Spike"},
                },
                {
                    "type": "section",
                    "fields": [
                        {"type": "mrkdwn", "text": "*Env:* nonprod"},
                        {"type": "mrkdwn", "text": "*Error:* ERR_GW_005"},
                    ],
                },
            ],
            "attachments": [
                {
                    "is_share": True,
                    "author_name": "Vishvajeet Patil",
                    "channel_name": "hs-auth-oncall",
                    "text": f"Repro paste: <{paste_url}|{paste_url}>",
                    "fields": [
                        {"title": "Cluster", "value": "hs-eks-nonprod-api-aps1"}
                    ],
                }
            ],
        }
        rendered = normalize_slack_message_text(alert_msg)
        self.assertIn("Alert triggered", rendered)
        self.assertIn("UM Logout Spike", rendered)
        self.assertIn("*Env:* nonprod", rendered)
        self.assertIn("*Error:* ERR_GW_005", rendered)
        self.assertIn(
            "[Shared Slack message (Vishvajeet Patil — #hs-auth-oncall)]:", rendered
        )
        self.assertIn(f"Repro paste: {paste_url}", rendered)
        self.assertIn("Cluster: hs-eks-nonprod-api-aps1", rendered)

    def test_nested_threads_are_followed_strictly_one_level_deep(self):
        level2_url = "https://hotstar.slack.com/archives/C999999/p1765790000000100"
        level1_url = "https://hotstar.slack.com/archives/C222222/p1765791000000200?thread_ts=1765791000.000100"

        threads = {
            ("C222222", "1765791000.000100"): [
                {
                    "user": "U111",
                    "ts": "1765791000.000100",
                    "text": "Root nested message",
                },
                {
                    "user": "U222",
                    "ts": "1765791000.000200",
                    "text": f"Linked reply with <{level2_url}|{level2_url}>",
                    "files": [{"id": "F777", "name": "trace.har"}],
                },
            ],
            ("C999999", "1765790000.000100"): [
                {
                    "user": "U333",
                    "ts": "1765790000.000100",
                    "text": "LEVEL_2_SHOULD_NOT_BE_FETCHED",
                },
            ],
        }

        bot = DummySlackBot(
            agent=Mock(),
            threads=threads,
            users={"U111": "Alice", "U222": "Bob"},
        )
        nested_ctx, nested_stmts, nested_msgs = asyncio.run(
            bot._resolve_nested_threads(
                texts=[
                    f"See <{level1_url}|{level1_url}> and duplicate <{level1_url}|{level1_url}>"
                ],
                root_channel_id="C111111",
                root_thread_ts="1765792000.000100",
                bot_id="U0BOT123",
            )
        )
        self.assertIn("[user (Alice)]: Root nested message", nested_ctx)
        self.assertIn("[user (Bob) [linked message]]: Linked reply", nested_ctx)
        self.assertNotIn("LEVEL_2_SHOULD_NOT_BE_FETCHED", nested_ctx)
        self.assertEqual(len(nested_msgs), 2)
        self.assertEqual(len(nested_stmts), 2)

    def _make_valid_png(self) -> bytes:
        import io
        from PIL import Image

        buf = io.BytesIO()
        Image.new("RGB", (2, 2), color=(255, 0, 0)).save(buf, format="PNG")
        return buf.getvalue()

    def test_file_byte_inspection_blocks_blind_octet_stream_and_ignores_audio(self):
        from src.agents.file_inspection import classify_file_bytes

        valid_png = self._make_valid_png()
        # Real PNG mislabeled as application/octet-stream is positively identified as image/png
        png_info = classify_file_bytes(
            valid_png, filename="upload.bin", declared_mime="application/octet-stream"
        )
        self.assertEqual(png_info["kind"], "image")
        self.assertEqual(png_info["mime_type"], "image/png")

        # Disguised audio (ID3 MP3, RIFF WAVE, M4A) is identified as audio regardless of extension
        mp3_info = classify_file_bytes(
            b"ID3\x03\x00\x00\x00\x00\x00\x21fake-mp3",
            filename="voice.bin",
            declared_mime="application/octet-stream",
        )
        self.assertEqual(mp3_info["kind"], "audio")

        wav_info = classify_file_bytes(
            b"RIFF\x24\x00\x00\x00WAVEfmt ",
            filename="clip.dat",
            declared_mime="application/octet-stream",
        )
        self.assertEqual(wav_info["kind"], "audio")

        # Disguised MP4 video is identified as video
        mp4_info = classify_file_bytes(
            b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2",
            filename="capture.bin",
            declared_mime="application/octet-stream",
        )
        self.assertEqual(mp4_info["kind"], "video")
        self.assertEqual(mp4_info["mime_type"], "video/mp4")

        # Opaque binary (ZIP / ELF / random NUL bytes) is classified as binary and never sent as octet-stream
        zip_info = classify_file_bytes(
            b"PK\x03\x04\x14\x00\x00\x00\x08\x00opaque",
            filename="mystery.txt",
            declared_mime="text/plain",
        )
        self.assertEqual(zip_info["kind"], "binary")

        # Corrupt PNG bytes are rejected as binary, not sent as image/png
        corrupt_png = classify_file_bytes(
            b"\x89PNG\r\n\x1a\ncorrupt-bytes",
            filename="broken.png",
            declared_mime="image/png",
        )
        self.assertEqual(corrupt_png["kind"], "binary")

        # Valid UTF-8 JSON mislabeled as octet-stream is identified as application/json
        json_info = classify_file_bytes(
            b'{"error":"ERR_GW_005"}',
            filename="resp.bin",
            declared_mime="application/octet-stream",
        )
        self.assertEqual(json_info["kind"], "text")
        self.assertEqual(json_info["mime_type"], "application/json")

    def test_video_and_audio_attachments_are_safely_handled_without_blind_octet_stream(
        self,
    ):
        self.assertTrue(is_unsupported_media_file(filename="repro.mp4"))
        self.assertTrue(is_unsupported_media_file(mime_type="video/quicktime"))
        self.assertTrue(is_unsupported_media_file(filetype="mov"))
        self.assertTrue(is_unsupported_media_file(mime_type="audio/mpeg"))
        self.assertFalse(
            is_unsupported_media_file(filename="screenshot.png", mime_type="image/png")
        )
        self.assertFalse(
            is_unsupported_media_file(
                filename="network.har", mime_type="application/json"
            )
        )

        valid_png = self._make_valid_png()
        captured_calls = []
        observed_har_paths = []

        def fake_process_query(query, **kwargs):
            captured_calls.append((query, kwargs))
            for item in kwargs.get("user_attachment_paths") or []:
                self.assertTrue(os.path.isfile(item["path"]))
                observed_har_paths.append(item["path"])
            return SimpleNamespace(
                to_dict=lambda: {
                    "response": "Investigated screenshot and HAR.",
                    "tool_calls": [],
                    "trace": [],
                }
            )

        def fake_requests_get(url, **kwargs):
            if "voice.mp3" in url:
                raise AssertionError("Known audio URL must never be downloaded!")
            if "video.mp4" in url:
                raise AssertionError(
                    "Video URL should not download when ffmpeg is unavailable!"
                )
            if "screenshot.bin" in url:
                return _FakeResponse(
                    200, [valid_png], "application/octet-stream", len(valid_png)
                )
            if "disguised-audio.bin" in url:
                return _FakeResponse(
                    200,
                    [b"ID3\x03\x00\x00\x00\x00\x00\x21voice-note"],
                    "application/octet-stream",
                    20,
                )
            if "opaque-dump.bin" in url:
                return _FakeResponse(
                    200,
                    [b"PK\x03\x04\x14\x00\x00\x00\x08\x00binary"],
                    "application/octet-stream",
                    16,
                )
            if "capture.har" in url:
                return _FakeResponse(
                    200, [b'{"log":{"entries":[]}}'], "application/json", 22
                )
            if "broken.log" in url:
                return _FakeResponse(500, [], "text/plain", 0)
            return _FakeResponse(404)

        agent = SimpleNamespace(process_query=Mock(side_effect=fake_process_query))
        bot = DummySlackBot(agent=agent)

        files = [
            {
                "id": "F_AUD",
                "name": "voice.mp3",
                "mimetype": "audio/mpeg",
                "filetype": "mp3",
                "size": 120_000,
                "url_private_download": "https://files.slack.com/files-pri/T1-F_AUD/download/voice.mp3",
            },
            {
                "id": "F_VID",
                "name": "screen-recording.mp4",
                "mimetype": "video/mp4",
                "filetype": "mp4",
                "size": 18_500_000,
                "url_private_download": "https://files.slack.com/files-pri/T1-F_VID/download/video.mp4",
            },
            {
                "id": "F_IMG",
                "name": "screenshot.bin",
                "mimetype": "application/octet-stream",
                "size": len(valid_png),
                "url_private_download": "https://files.slack.com/files-pri/T1-F_IMG/download/screenshot.bin",
            },
            {
                "id": "F_DISG_AUD",
                "name": "disguised-audio.bin",
                "mimetype": "application/octet-stream",
                "size": 20,
                "url_private_download": "https://files.slack.com/files-pri/T1-F_DISG_AUD/download/disguised-audio.bin",
            },
            {
                "id": "F_BIN",
                "name": "opaque-dump.bin",
                "mimetype": "application/octet-stream",
                "size": 16,
                "url_private_download": "https://files.slack.com/files-pri/T1-F_BIN/download/opaque-dump.bin",
            },
            {
                "id": "F_HAR",
                "name": "capture.har",
                "mimetype": "application/json",
                "size": 22,
                "url_private_download": "https://files.slack.com/files-pri/T1-F_HAR/download/capture.har",
            },
            {
                "id": "F_FAIL",
                "name": "broken.log",
                "mimetype": "text/plain",
                "size": 500,
                "url_private_download": "https://files.slack.com/files-pri/T1-F_FAIL/download/broken.log",
            },
        ]

        with (
            patch(
                "src.integrations.slack.agent.requests.get",
                side_effect=fake_requests_get,
            ),
            patch("src.integrations.slack.agent.shutil.which", return_value=None),
            patch("src.agents.file_inspection.shutil.which", return_value=None),
        ):
            asyncio.run(
                bot._process_user_query(
                    channel_id="C111111",
                    current_ts="1765792000.000100",
                    thread_ts="1765792000.000100",
                    user_id="U111",
                    query="<@U0BOT123> debug logout from attached files",
                    is_thread_reply=False,
                    files=files,
                    user_attachments=[
                        {
                            "filename": "caller-clip.mov",
                            "mime_type": "video/quicktime",
                            "data": b"\x00\x00\x00\x14ftypqt  \x00\x00\x00\x00qt  ",
                        },
                        {
                            "filename": "caller-voice.wav",
                            "mime_type": "audio/wav",
                            "data": b"RIFF\x24\x00\x00\x00WAVEfmt ",
                        },
                    ],
                )
            )

        self.assertEqual(len(captured_calls), 1)
        q, kw = captured_calls[0]
        # Only verified PNG reached user_attachments, with its sniffed image/png MIME (never octet-stream!)
        self.assertEqual(
            [(a["filename"], a["mime_type"]) for a in kw["user_attachments"]],
            [("screenshot.bin", "image/png")],
        )
        # HAR streamed to temp file in user_attachment_paths and cleaned up after run
        self.assertEqual(
            [p["filename"] for p in kw["user_attachment_paths"]], ["capture.har"]
        )
        self.assertEqual(len(observed_har_paths), 1)
        self.assertFalse(os.path.exists(observed_har_paths[0]))
        # Failed non-media download falls back to slack_read_file hint
        self.assertIn("broken.log (file ID F_FAIL)", q)
        # Audio files are completely ignored (not downloaded, not in fallback, not in skipped notes)
        self.assertNotIn("voice.mp3", q)
        self.assertNotIn("disguised-audio.bin", q)
        self.assertNotIn("caller-voice.wav", q)
        # Opaque binary and unextractable videos are safely skipped and never sent as octet-stream
        self.assertNotIn("file ID F_VID", q)
        self.assertNotIn("file ID F_BIN", q)
        self.assertIn("screen-recording.mp4", q)
        self.assertIn("caller-clip.mov", q)
        self.assertIn("opaque-dump.bin", q)

    def test_slack_flow_matches_playground_prompt_and_persists_thread_state(self):
        captured_calls = []

        def fake_process_query(query, **kwargs):
            captured_calls.append((query, kwargs))
            if kwargs.get("on_secret_clipboard"):
                kwargs["on_secret_clipboard"]("v1:encrypted-turn-1")
            if kwargs.get("on_evidence_store"):
                kwargs["on_evidence_store"]('{"page:1":"cached"}')
            return SimpleNamespace(
                to_dict=lambda: {
                    "response": "Decoded JWT and checked logs.",
                    "tool_calls": [],
                    "trace": [],
                    "investigation_context": {
                        "observed_at": "2026-12-15T09:57:53+00:00",
                        "agent": "core",
                        "status": "complete",
                        "checks": [],
                        "source_revisions": [],
                        "source_files": [],
                    },
                }
            )

        agent = SimpleNamespace(process_query=Mock(side_effect=fake_process_query))
        threads = {("C111111", "1765792000.000100"): []}
        bot = DummySlackBot(agent=agent, threads=threads, users={"U111": "Vishvajeet"})

        frag = "_".join(["frag", "alpha", "beta", "gamma"])
        paste_url = f"https://pastebin.hotstar.com/?a61a31d3f85f6e74#{frag}"
        asyncio.run(
            bot._process_user_query(
                channel_id="C111111",
                current_ts="1765792000.000100",
                thread_ts="1765792000.000100",
                user_id="U111",
                query=f"<@U0BOT123> read <{paste_url}|{paste_url}>",
                is_thread_reply=False,
            )
        )

        q1, kw1 = captured_calls[0]
        self.assertTrue(q1.startswith("Current time: "))
        self.assertIn(f"read {paste_url}", q1)
        self.assertNotIn(f"{paste_url}|{paste_url}", q1)
        self.assertEqual(
            kw1["conversation_id"],
            _slack_conversation_id("C111111", "1765792000.000100"),
        )
        self.assertIsNone(kw1.get("prior_secret_clipboard"))

        # Turn 2 in the same Slack thread hydrates prior secret clipboard & evidence store!
        threads[("C111111", "1765792000.000100")] = [
            {
                "user": "U111",
                "ts": "1765792000.000100",
                "text": f"<@U0BOT123> read <{paste_url}|{paste_url}>",
            },
            {
                "user": "U0BOT123",
                "bot_id": "B0BOT123",
                "ts": bot.replies[0]["ts"],
                "text": "Decoded JWT and checked logs.",
                "_investigation_context": {
                    "observed_at": "2026-12-15T09:57:53+00:00",
                    "agent": "core",
                    "status": "complete",
                    "checks": [],
                    "source_revisions": [],
                    "source_files": [],
                },
            },
        ]
        asyncio.run(
            bot._process_user_query(
                channel_id="C111111",
                current_ts="1765792005.000100",
                thread_ts="1765792000.000100",
                user_id="U111",
                query="<@U0BOT123> check error rate too",
                is_thread_reply=True,
            )
        )

        q2, kw2 = captured_calls[1]
        self.assertEqual(kw2["prior_secret_clipboard"], "v1:encrypted-turn-1")
        self.assertEqual(kw2["prior_evidence_store"], '{"page:1":"cached"}')
        self.assertIn("check error rate too", q2)

        # Verify both Slack turns are saved in PlaygroundConversations and viewable/searchable in Playground
        conv_id = _slack_conversation_id("C111111", "1765792000.000100")
        saved_messages = bot._playground_conversations().load(conv_id) or []
        self.assertEqual(len(saved_messages), 4)
        self.assertEqual(saved_messages[0]["role"], "user")
        self.assertIn(paste_url, saved_messages[0]["content"])
        self.assertEqual(saved_messages[1]["role"], "assistant")
        self.assertEqual(saved_messages[1]["query_id"], "qid-1")
        self.assertEqual(saved_messages[2]["role"], "user")
        self.assertEqual(saved_messages[2]["content"], "check error rate too")
        self.assertEqual(saved_messages[3]["role"], "assistant")

        listed = bot._playground_conversations().list_conversations(query="error rate")
        self.assertEqual(listed["total"], 1)
        self.assertEqual(listed["items"][0]["conversation_id"], conv_id)
        self.assertEqual(listed["items"][0]["message_count"], 4)
        self.assertEqual(bot.feedback_prompts, [])

    def test_all_supported_formats_classify_identically_for_playground_and_slack(self):
        import gzip
        from src.agents.file_inspection import classify_file_bytes

        valid_png = self._make_valid_png()
        valid_pb = bytes([0x0A, 0x05]) + b"hello" + bytes([0x10, 0x96, 0x01])
        java_chls = b"\xac\xed\x00\x05sr\x00\x04Test"
        gzip_chls = gzip.compress(java_chls)

        cases = [
            (
                "pyproject.toml",
                b'[project]\nname = "core"\n',
                "application/octet-stream",
                "text",
                "text/plain",
            ),
            (
                "report.pdf",
                b"%PDF-1.7\n1 0 obj\n<<>>\nendobj\n",
                "application/octet-stream",
                "pdf",
                "application/pdf",
            ),
            (
                "notes.txt",
                b"logout happened at 09:57 UTC\n",
                "application/octet-stream",
                "text",
                "text/plain",
            ),
            (
                "config.xml",
                b'<?xml version="1.0"?><root><ok>true</ok></root>',
                "application/octet-stream",
                "text",
                "text/xml",
            ),
            (
                "payload.json",
                b'{"status":"ACTIVE"}',
                "application/octet-stream",
                "text",
                "application/json",
            ),
            (
                "schema.proto",
                b'syntax = "proto3";\nmessage Login { string hid = 1; }\n',
                "application/octet-stream",
                "text",
                "text/plain",
            ),
            (
                "response.pb",
                valid_pb,
                "application/octet-stream",
                "protobuf",
                "application/x-protobuf",
            ),
            (
                "session.chls",
                java_chls,
                "application/octet-stream",
                "charles",
                "application/vnd.charles-session",
            ),
            (
                "session_gz.chls",
                gzip_chls,
                "application/octet-stream",
                "charles",
                "application/vnd.charles-session",
            ),
            (
                "session.chlsj",
                b'[{"host":"api.hotstar.com"}]',
                "application/octet-stream",
                "text",
                "application/json",
            ),
            (
                "session.chlsx",
                b'<?xml version="1.0"?><charles-session/>',
                "application/octet-stream",
                "text",
                "text/xml",
            ),
            (
                "network.har",
                b'{"log":{"version":"1.2","entries":[]}}',
                "application/octet-stream",
                "text",
                "application/json",
            ),
            (
                "app.py",
                b"def check():\n    return True\n",
                "application/octet-stream",
                "text",
                "text/plain",
            ),
            ("shot.png", valid_png, "application/octet-stream", "image", "image/png"),
            (
                "repro.mp4",
                b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2",
                "application/octet-stream",
                "video",
                "video/mp4",
            ),
            (
                "voice.mp3",
                b"ID3\x03\x00\x00\x00\x00\x00\x21voice",
                "application/octet-stream",
                "audio",
                "audio/mpeg",
            ),
        ]

        for filename, data, declared, expected_kind, expected_mime in cases:
            info = classify_file_bytes(data, filename=filename, declared_mime=declared)
            self.assertEqual(
                info["kind"], expected_kind, f"kind mismatch for {filename}: {info}"
            )
            self.assertEqual(
                info["mime_type"],
                expected_mime,
                f"mime mismatch for {filename}: {info}",
            )


if __name__ == "__main__":
    unittest.main()
