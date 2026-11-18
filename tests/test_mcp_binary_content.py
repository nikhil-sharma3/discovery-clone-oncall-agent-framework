import asyncio
import base64
import io
import json
import re
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from PIL import Image
from agents import RunContextWrapper, ToolOutputFileContent, ToolOutputImage, ToolOutputText
from pydantic import BaseModel

from src.agents.tools.tool_def import ToolDef
from src.llm.evidence_compaction import evidence_slice
from src.integrations.read_only_mcp_client import (
    _render_result,
    _resolve_charles_proto_type,
    _resolve_linked_resources,
    _store_mcp_content,
)
from src.llm.run_context import AgentRunContext
from src.llm.run_context import current_request_context
from src.llm.tool_to_function import to_function_tool
from src.services.llm.token_tracker import capture_debug_value


class McpBinaryContentTests(unittest.TestCase):
    def test_charles_proto_type_resolution_uses_explicit_metadata_first(self):
        names = ("v2.request.FetchWidgetRequest", "v2.response.WidgetResponse", "v3.request.FetchPageRequest")
        message_name, candidates = _resolve_charles_proto_type(
            "/v2/pages/12345678", "GET", "request", "x-proto-message: v3.request.FetchPageRequest", names
        )
        self.assertEqual(message_name, "v3.request.FetchPageRequest")
        self.assertEqual(candidates, (message_name,))

    def test_charles_proto_type_resolution_prefers_matching_api_schema_version(self):
        names = ("v2.response.AccountProfileResponse", "v3.response.AccountProfileResponse")
        message_name, candidates = _resolve_charles_proto_type(
            "/v3/account-profiles/12345678", "GET", "response", "application/x-protobuf", names
        )
        self.assertEqual(message_name, "v3.response.AccountProfileResponse")
        self.assertEqual(candidates, (message_name,))

    def test_charles_proto_type_resolution_matches_new_schema_types_from_route(self):
        names = ("v2.request.FetchWidgetRequest", "v3.request.FetchAccountProfileRequest")
        message_name, candidates = _resolve_charles_proto_type(
            "/v3/account-profiles/12345678", "GET", "request", "application/x-protobuf", names
        )
        self.assertEqual(message_name, "v3.request.FetchAccountProfileRequest")
        self.assertEqual(candidates, (message_name,))

    def test_charles_proto_type_resolution_supports_feature_package_schemas(self):
        names = ("feature.login.VerifyPhoneRequest", "feature.login.InitiatePhoneLoginRequest")
        message_name, candidates = _resolve_charles_proto_type(
            "/v1/login/verify-phone", "POST", "request", "application/x-protobuf", names
        )
        self.assertEqual(message_name, "feature.login.VerifyPhoneRequest")
        self.assertEqual(candidates, (message_name,))

    def test_charles_proto_type_resolution_reports_ambiguous_types(self):
        names = ("v2.response.AccountProfileResponse", "v3.response.AccountProfileResponse")
        message_name, candidates = _resolve_charles_proto_type(
            "/account-profiles/12345678", "GET", "response", "application/x-protobuf", names
        )
        self.assertIsNone(message_name)
        self.assertEqual(set(candidates), set(names))

    def test_image_and_pdf_blocks_become_small_refs_and_request_local_content(self):
        image_bytes = io.BytesIO()
        Image.new("RGB", (2, 2), color="blue").save(image_bytes, format="PNG")
        image_data = base64.b64encode(image_bytes.getvalue()).decode()
        pdf_data = base64.b64encode(b"%PDF-1.4\nexample document").decode()
        store = {}
        response = SimpleNamespace(
            structuredContent={"attachment_count": 2},
            content=[
                SimpleNamespace(type="image", data=image_data, mimeType="image/png"),
                SimpleNamespace(type="resource", resource=SimpleNamespace(
                    text=None, blob=pdf_data, mimeType="application/pdf", uri="file:///runbook.pdf",
                )),
            ],
            isError=False,
        )

        rendered = _render_result(response, content_store=store)
        self.assertEqual(len(re.findall(r"\[mcp-content-for-model:[a-f0-9]{24}\]", rendered)), 2)
        self.assertNotIn(image_data, rendered)
        self.assertNotIn(pdf_data, rendered)
        self.assertEqual({item["kind"] for item in store.values()}, {"image", "file"})
        self.assertEqual({item["mime_type"] for item in store.values()}, {"image/png", "application/pdf"})

    def test_invalid_image_bytes_are_rejected_instead_of_sent_as_broken_image(self):
        store = {}
        rendered = _store_mcp_content(
            store,
            base64.b64encode(b"this is not actually a PNG").decode(),
            "image/png",
            True,
            "broken.png",
        )
        self.assertIn("image that could not be decoded", rendered)
        self.assertEqual(store, {})

    def test_mime_mismatch_is_corrected_from_decoded_image_format(self):
        source = io.BytesIO()
        Image.new("RGB", (2, 2), color="green").save(source, format="JPEG")
        store = {}
        rendered = _store_mcp_content(
            store,
            base64.b64encode(source.getvalue()).decode(),
            "image/png",
            True,
            "attachment.png",
        )
        self.assertIn("[mcp-content-for-model:", rendered)
        content = next(iter(store.values()))
        self.assertEqual(content["mime_type"], "image/jpeg")
        self.assertEqual(content["filename"], "attachment.jpg")

    def test_resource_link_is_read_from_the_same_mcp_session(self):
        document = SimpleNamespace(uri="mcp://files/1", mimeType="application/pdf", blob=base64.b64encode(b"%PDF").decode())
        session = SimpleNamespace(read_resource=AsyncMock(return_value=SimpleNamespace(contents=[document])))
        result = SimpleNamespace(
            structuredContent=None,
            content=[SimpleNamespace(type="resource_link", uri="mcp://files/1", name="runbook.pdf")],
            isError=False,
        )

        resolved = asyncio.run(_resolve_linked_resources(session, result))
        self.assertEqual(resolved.content[0].type, "resource")
        session.read_resource.assert_awaited_once()
        store = {}
        rendered = _render_result(resolved, content_store=store)
        self.assertIn("[mcp-content-for-model:", rendered)
        self.assertEqual(next(iter(store.values()))["mime_type"], "application/pdf")

    def test_any_agent_tool_can_return_binary_content_to_model_without_logging_bytes(self):
        class Args(BaseModel):
            query: str

        image_data = base64.b64encode(b"private image bytes").decode()
        pdf_data = base64.b64encode(b"private pdf bytes").decode()
        store = {
            "a" * 24: {"kind": "image", "mime_type": "image/png", "data": image_data, "filename": "screen.png"},
            "b" * 24: {"kind": "file", "mime_type": "application/pdf", "data": pdf_data, "filename": "runbook.pdf"},
        }
        rendered = (
            "Issue summary\n[mcp-content-for-model:" + "a" * 24 + "]"
            "\n[mcp-content-for-model:" + "b" * 24 + "]"
        )
        context = AgentRunContext(request_state={"_mcp_content_outputs": store})
        tool = to_function_tool(ToolDef(
            name="rovo_jira_get_issue",
            description="read-only issue lookup",
            args_schema=Args,
            func=Mock(return_value=rendered),
        ))

        output = asyncio.run(tool.on_invoke_tool(RunContextWrapper(context), '{"query":"CORE-34128"}'))
        self.assertIsInstance(output, list)
        self.assertIsInstance(output[0], ToolOutputText)
        self.assertIsInstance(output[1], ToolOutputImage)
        self.assertIsInstance(output[2], ToolOutputFileContent)
        log_text = str(context.tool_calls_log)
        self.assertNotIn(image_data, log_text)
        self.assertNotIn(pdf_data, log_text)

    def test_har_is_indexed_and_read_as_staged_evidence_instead_of_attached_whole(self):
        archive = {
            "log": {"entries": [{
                "startedDateTime": "2026-11-17T12:00:00Z",
                "time": 12,
                "request": {
                    "method": "GET",
                    "url": "https://api.example.test/v2/pages/home",
                    "headers": [{"name": "x-request-id", "value": "req-123"}],
                },
                "response": {
                    "status": 200,
                    "statusText": "OK",
                    "content": {"mimeType": "application/json", "text": "{\"widgets\":[]}"},
                },
            }]}
        }
        context = AgentRunContext()
        token = current_request_context.set(context)
        try:
            store = {}
            rendered = _store_mcp_content(
                store,
                base64.b64encode(json.dumps(archive).encode()).decode(),
                "application/octet-stream",
                False,
                "capture.har",
            )
            content_id = rendered.split(":", 1)[1].rstrip("]")
            content = store[content_id]
            self.assertEqual(content["analysis_format"], "har")
            self.assertIn("HAR index: 1 transactions", content["analysis_index"])
            evidence = context.request_state["_evidence_outputs"][content["analysis_evidence_id"]]
            self.assertIn("api.example.test/v2/pages/home", evidence)
            self.assertIn('"status":200', evidence)
            self.assertNotIn(base64.b64encode(json.dumps(archive).encode()).decode(), evidence)
            sliced = json.loads(evidence_slice(
                context.request_state,
                content["analysis_evidence_id"],
                pattern="api.example.test/v2/pages/home",
            ))
            self.assertIn('"status":200', sliced["content"])

            class Args(BaseModel):
                query: str

            tool = to_function_tool(ToolDef(
                name="slack_read_file",
                description="read-only attachment lookup",
                args_schema=Args,
                func=Mock(return_value=rendered),
            ))
            output = asyncio.run(tool.on_invoke_tool(
                RunContextWrapper(AgentRunContext(request_state={
                    "_mcp_content_outputs": store,
                    "_evidence_outputs": context.request_state["_evidence_outputs"],
                })),
                '{"query":"F123"}',
            ))
            self.assertIsInstance(output, list)
            self.assertIsInstance(output[0], ToolOutputText)
            self.assertIn(content["analysis_evidence_id"], output[0].text)
            self.assertFalse(any(isinstance(item, ToolOutputFileContent) for item in output))
        finally:
            current_request_context.reset(token)

    def test_audit_capture_redacts_image_and_file_data_urls(self):
        encoded = base64.b64encode(b"sensitive attachment").decode()
        captured = capture_debug_value({
            "image_url": f"data:image/png;base64,{encoded}",
            "file_data": f"data:application/pdf;base64,{encoded}",
        })
        self.assertNotIn(encoded, str(captured))
        self.assertIn("binary data omitted", str(captured))

    def test_metadata_only_attachment_is_not_falsely_marked_as_read(self):
        response = SimpleNamespace(
            structuredContent={"attachments": [{
                "filename": "screen.png", "mimeType": "image/png", "size": 372223,
                "content": "https://example.invalid/file",
            }]},
            content=[SimpleNamespace(type="text", text="attachment metadata only")],
            isError=False,
        )
        store = {}
        rendered = _render_result(response, content_store=store)
        self.assertIn("attachment metadata only", rendered)
        self.assertIn("screen.png", rendered)
        self.assertIn("attachment contents were not inspected", rendered)
        self.assertEqual(store, {})

    def test_office_file_with_generic_mime_is_inferred_from_filename(self):
        store = {}
        rendered = _store_mcp_content(
            store,
            base64.b64encode(b"office document bytes").decode(),
            "application/octet-stream",
            False,
            "incident.docx",
        )
        self.assertIn("[mcp-content-for-model:", rendered)
        content = next(iter(store.values()))
        self.assertEqual(content["mime_type"], "application/vnd.openxmlformats-officedocument.wordprocessingml.document")
        self.assertEqual(content["filename"], "incident.docx")

    def test_har_attachment_is_sent_as_json_file(self):
        store = {}
        rendered = _store_mcp_content(
            store,
            base64.b64encode(b'{"log":{"entries":[]}}').decode(),
            "application/octet-stream",
            False,
            "network.har",
        )
        self.assertIn("[mcp-content-for-model:", rendered)
        content = next(iter(store.values()))
        self.assertEqual(content["mime_type"], "application/json")
        self.assertEqual(content["filename"], "network.har")

    def test_tiff_attachment_is_converted_to_model_supported_png(self):
        source = io.BytesIO()
        Image.new("RGB", (3, 2), color="red").save(source, format="TIFF")
        store = {}
        rendered = _store_mcp_content(
            store,
            base64.b64encode(source.getvalue()).decode(),
            "image/tiff",
            True,
            "screenshot.tiff",
        )
        self.assertIn("[mcp-content-for-model:", rendered)
        content = next(iter(store.values()))
        self.assertEqual(content["mime_type"], "image/png")
        self.assertEqual(content["kind"], "image")
        self.assertEqual(content["filename"], "screenshot.png")
        converted = Image.open(io.BytesIO(base64.b64decode(content["data"])))
        self.assertEqual(converted.format, "PNG")

    def test_linked_resource_preserves_attachment_filename(self):
        document = SimpleNamespace(
            uri="mcp://files/incident.docx", mimeType="application/octet-stream",
            blob=base64.b64encode(b"document").decode(),
        )
        session = SimpleNamespace(read_resource=AsyncMock(return_value=SimpleNamespace(contents=[document])))
        result = SimpleNamespace(
            structuredContent=None,
            content=[SimpleNamespace(type="resource_link", uri="mcp://files/incident.docx", name="incident.docx")],
            isError=False,
        )
        resolved = asyncio.run(_resolve_linked_resources(session, result))
        store = {}
        _render_result(resolved, content_store=store)
        content = next(iter(store.values()))
        self.assertEqual(content["filename"], "incident.docx")
        self.assertEqual(content["mime_type"], "application/vnd.openxmlformats-officedocument.wordprocessingml.document")


if __name__ == "__main__":
    unittest.main()
