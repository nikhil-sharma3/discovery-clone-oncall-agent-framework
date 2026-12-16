import atexit
import hashlib
import json
import logging
import ssl
import threading
import uuid
from collections import OrderedDict
from types import SimpleNamespace

from slack_sdk import WebClient
from slack_sdk.socket_mode import SocketModeClient
from slack_sdk.socket_mode.client import BaseSocketModeClient
from slack_sdk.socket_mode.request import SocketModeRequest
from slack_sdk.socket_mode.response import SocketModeResponse

from src.integrations.slack.agent import SlackAgentMixin
from src.integrations.slack.assistant import SlackAssistantMixin
from src.integrations.slack.audit import SlackAuditMixin
from src.integrations.slack.events import SlackEventsMixin
from src.integrations.slack.feedback import SlackFeedbackMixin
from src.integrations.slack.formatting import SlackFormattingMixin
from src.integrations.slack.messages import SlackMessagesMixin
from src.integrations.slack.thread_context import SlackThreadContextMixin
from src.integrations.slack.users import SlackUsersMixin
from src.llm.async_runner import run_async, submit_async
from src.services.service_container import ServiceContainer
from src.settings import setting

logger = logging.getLogger(__name__)


class SlackClient(
    SlackEventsMixin,
    SlackAssistantMixin,
    SlackAgentMixin,
    SlackUsersMixin,
    SlackAuditMixin,
    SlackFormattingMixin,
    SlackMessagesMixin,
    SlackThreadContextMixin,
    SlackFeedbackMixin,
):
    def __init__(self, services: ServiceContainer):
        slack_config = services.config.slack
        if not slack_config:
            raise ValueError("Slack not configured")

        self.services = services
        self.config = services.config
        self.slack_cfg = slack_config
        self.agent = services.agent
        ca_bundle = setting("SSL_CERT_FILE") or setting("REQUESTS_CA_BUNDLE")
        self._webclient = WebClient(
            token=slack_config.bot_token,
            ssl=ssl.create_default_context(cafile=ca_bundle or None),
        )
        self._bot_user_id: str | None = None
        self._user_info_cache: dict[str, dict] = {}
        self._user_email_cache: dict[str, str | None] = {}
        self._user_display_cache: dict[str, str] = {}
        self._pending_clarifications: dict[str, dict] = {}
        self._seen_messages: OrderedDict[tuple[str, str], float] = OrderedDict()
        self._seen_bot_requests: OrderedDict[tuple[str, str], float] = OrderedDict()
        self._thread_teams: OrderedDict[tuple[str, str], str] = OrderedDict()
        self._job_manager = getattr(services, "async_jobs", None)
        if self._job_manager is not None:
            self._job_manager.register_handler("slack_event", self._run_slack_job)

        self._socket_mode: SocketModeClient | None = None
        self._run_token: object | None = None
        atexit.register(self.stop)

    def start(self) -> None:
        if self._run_token is not None:
            logger.warning("[slack] already running")
            return
        token = object()
        self._run_token = token
        threading.Thread(
            target=self._connect,
            args=(token,),
            name="SlackSocketModeConnect",
            daemon=True,
        ).start()

    def _connect(self, token: object) -> None:
        socket_mode = SocketModeClient(
            app_token=self.slack_cfg.app_token,
            web_client=self._webclient,
        )
        socket_mode.socket_mode_request_listeners.append(self._on_socket_request)
        if self._run_token is not token:
            socket_mode.close()
            return
        self._socket_mode = socket_mode
        try:
            socket_mode.connect()
        except Exception:
            logger.exception("[slack] Socket Mode connect failed")
            if self._socket_mode is socket_mode:
                self._socket_mode = None
                self._run_token = None
            socket_mode.close()
            return

        active = self._run_token is token and self._socket_mode is socket_mode
        if active and socket_mode.is_connected():
            logger.info("[slack] Socket Mode connected")
            return
        if active:
            self._socket_mode = None
            self._run_token = None
            logger.error("[slack] Socket Mode connection was not established")
        socket_mode.close()

    def _on_socket_request(  # noqa: C901
        self, client: BaseSocketModeClient, req: SocketModeRequest
    ) -> None:
        if self._job_manager is not None:
            payload = {
                "type": req.type,
                "envelope_id": req.envelope_id,
                "payload": req.payload or {},
            }
            serialized = json.dumps(payload, sort_keys=True, default=str)
            event_payload = payload["payload"]
            source_id = event_payload.get("event_id")
            if not source_id:
                actions = event_payload.get("actions") or []
                if actions and isinstance(actions[0], dict):
                    source_id = actions[0].get("action_ts")
            source_id = (
                source_id
                or req.envelope_id
                or hashlib.sha256(serialized.encode()).hexdigest()
            )
            job_id = str(
                uuid.uuid5(uuid.NAMESPACE_URL, f"slack:{req.type}:{source_id}")
            )
            fingerprint = hashlib.sha256(serialized.encode()).hexdigest()
            try:
                self._job_manager.start(
                    lambda _job_id, _publish: self._run_slack_job(
                        payload, _job_id, _publish
                    ),
                    job_id,
                    fingerprint,
                    job_type="slack_event",
                    payload=payload,
                )
            except Exception:
                logger.exception(
                    "[slack] failed to persist envelope=%s; leaving it unacknowledged",
                    req.envelope_id,
                )
                return
        try:
            client.send_socket_mode_response(
                SocketModeResponse(envelope_id=req.envelope_id)
            )
        except Exception:
            logger.exception("[slack] failed to ack envelope=%s", req.envelope_id)

        if self._job_manager is not None:
            return
        coro = self._handle(req)
        try:
            submit_async(coro)
        except Exception:
            coro.close()
            logger.exception("[slack] failed to schedule envelope=%s", req.envelope_id)

    def _run_slack_job(self, payload: dict, _job_id: str, _publish) -> dict:
        request = SimpleNamespace(
            type=payload["type"],
            envelope_id=payload.get("envelope_id", ""),
            payload=payload.get("payload") or {},
        )
        run_async(self._handle(request))
        return {"status": "handled"}

    async def _handle(self, req: SocketModeRequest) -> None:
        try:
            if req.type == "events_api":
                await self._handle_event(req)
            elif req.type == "interactive":
                await self._handle_interactive(req)
        except Exception:
            logger.exception(
                "[slack] handler crashed for envelope=%s type=%s",
                req.envelope_id,
                req.type,
            )

    def stop(self) -> None:
        socket_mode = self._socket_mode
        self._run_token = None
        self._socket_mode = None
        if socket_mode:
            socket_mode.close()
