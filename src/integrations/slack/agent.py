# pyright: reportAttributeAccessIssue=false

import asyncio
import logging
import uuid

from slack_sdk.errors import SlackApiError

from src.agents.thread_context import thread_shared_findings
from src.services.llm.token_tracker import create_token_tracker

logger = logging.getLogger(__name__)


def _thread_attachment_context(
    thread_history: list[dict],
    files: list[dict] | None,
    user_id: str,
    bot_id: str | None,
) -> str:
    """Describe user-uploaded files in the current Slack message or thread."""
    file_names: dict[str, str] = {}
    messages = [*thread_history, {"files": files or [], "user": user_id}]
    for message in messages:
        if (
            message.get("bot_id")
            or message.get("bot_profile")
            or (bot_id and message.get("user") == bot_id)
        ):
            continue
        for file in message.get("files", []) or []:
            if not isinstance(file, dict):
                continue
            file_id = str(file.get("id") or file.get("file_id") or "").strip()
            if file_id:
                file_names[file_id] = str(
                    file.get("name") or file.get("title") or file_id
                ).strip()
    if not file_names:
        return ""
    file_list = "; ".join(
        f"{name} (file ID {file_id})" for file_id, name in file_names.items()
    )
    return (
        f"\n\nAttached files in this Slack message or thread: {file_list}. "
        "Inspect these files with slack_read_file when they are relevant to the investigation."
    )


_AGENT_ERROR_TEXT = "Something went wrong while answering. Please try again."
_CLARIFY_PREFIX = "clarify_"


class SlackAgentMixin:
    async def _run_agent_query(
        self,
        query: str,
        *,
        user_statements: list[str] | None = None,
        prior_findings: list[dict] | None = None,
    ) -> dict:
        loop = asyncio.get_running_loop()
        logger.debug("[slack] agent query starting len=%d", len(query))
        started = loop.time()

        def run_query() -> dict:
            kwargs = {}
            if user_statements:
                kwargs["user_statements"] = user_statements
            if prior_findings:
                kwargs["prior_findings"] = prior_findings
            return self.agent.process_query(query, **kwargs).to_dict()

        result = await asyncio.to_thread(run_query)
        logger.debug(
            "[slack] agent query completed in %dms tool_calls=%d status=%s",
            int((loop.time() - started) * 1000),
            len(result.get("tool_calls", [])),
            result.get("status"),
        )
        return result

    async def _load_query_context(
        self,
        channel_id: str,
        thread_ts: str,
        is_thread_reply: bool,
    ) -> list[dict]:
        if not is_thread_reply:
            return []
        messages = await self._read_thread(channel_id, thread_ts)
        notes = getattr(self, "_investigation_notes", None)
        if notes is None:
            return messages
        return [
            {
                **message,
                "_investigation_context": notes.get(
                    (channel_id, thread_ts, message.get("ts"))
                ),
            }
            for message in messages
        ]

    async def _rate_limited_response(self) -> tuple[str, dict] | None:
        usage = await asyncio.to_thread(self.services.rate_limiter.get_current_usage)
        if usage["is_at_limit"]:
            return (
                "Rate limit reached. Please try again later.",
                {"response": "rate_limited", "tool_calls": [], "trace": []},
            )
        return None

    async def _prepare_agent_query(
        self,
        query: str,
        thread_history: list[dict],
        current_ts: str,
    ) -> str:
        if thread_history:
            query = await self._build_thread_query(query, thread_history, current_ts)
        query = self._prepend_current_time(query, current_ts)
        return self._prepend_slack_response_format(query)

    async def _process_user_query(
        self,
        *,
        channel_id: str,
        current_ts: str,
        thread_ts: str,
        user_id: str,
        query: str,
        is_thread_reply: bool,
        show_context_status: bool = False,
        files: list[dict] | None = None,
    ) -> None:
        create_token_tracker()
        thread_history = await self._load_query_context(
            channel_id, thread_ts, is_thread_reply
        )
        bot_id = await self._get_bot_user_id() if thread_history else None
        user_statements = [
            message["text"].strip()
            for message in self._visible_thread_messages(
                thread_history, current_ts, bot_id
            )
            if not message.get("bot_id")
            and not (bot_id and message.get("user") == bot_id)
        ]
        user_statements.append(query)

        query += _thread_attachment_context(thread_history, files, user_id, bot_id)

        if show_context_status:
            context_tokens = self._estimate_thread_context_tokens(
                query, thread_history, current_ts, bot_id
            )
            await self._set_assistant_status(
                channel_id,
                thread_ts,
                f"Working... context {self._format_token_estimate(context_tokens)}",
            )

        blocked = await self._rate_limited_response()
        if blocked:
            text, result = blocked
            await self._reply_failure(
                channel_id=channel_id,
                thread_ts=thread_ts,
                user_id=user_id,
                query=query,
                text=text,
                result=result,
            )
            return

        user_email = await self._resolve_user_email(user_id)
        query = await self._prepare_agent_query(query, thread_history, current_ts)

        try:
            result = await self._run_agent_query(
                query,
                user_statements=user_statements,
                prior_findings=thread_shared_findings(thread_history),
            )
        except Exception:
            logger.exception(
                "[slack] agent query failed channel=%s thread=%s",
                channel_id,
                thread_ts,
            )
            await self._reply_failure(
                channel_id=channel_id,
                thread_ts=thread_ts,
                user_id=user_id,
                query=query,
                text=_AGENT_ERROR_TEXT,
                result={"response": "agent_exception", "tool_calls": [], "trace": []},
                user_email=user_email,
            )
            return

        if result.get("error"):
            await self._reply_failure(
                channel_id=channel_id,
                thread_ts=thread_ts,
                user_id=user_id,
                query=query,
                text=_AGENT_ERROR_TEXT,
                result=result,
                user_email=user_email,
            )
            return

        if result.get("status") == "needs_clarification":
            await self._post_clarification_prompt(
                channel_id=channel_id,
                thread_ts=thread_ts,
                user_id=user_id,
                query=query,
                result=result,
                user_email=user_email,
            )
            return

        await self._post_agent_success(
            channel_id=channel_id,
            thread_ts=thread_ts,
            user_id=user_id,
            query=query,
            result=result,
            user_email=user_email,
        )

    async def _post_clarification_prompt(
        self,
        *,
        channel_id: str,
        thread_ts: str,
        user_id: str,
        query: str,
        result: dict,
        user_email: str | None,
    ) -> None:
        clarification_id = str(uuid.uuid4())
        self._pending_clarifications[clarification_id] = {
            "query": query,
            "channel_id": channel_id,
            "thread_ts": thread_ts,
            "user_id": user_id,
            "user_email": user_email,
        }
        text = self._format_response(result)
        blocks = self._clarification_blocks(result, clarification_id)
        posted_ts = await self._reply_in_thread(
            channel_id=channel_id,
            thread_ts=thread_ts,
            text=text,
            user_id=user_id,
            blocks=blocks,
        )
        self._remember_thread_note(channel_id, thread_ts, posted_ts, result)
        await self._record_audit_and_tokens(
            query=query,
            result=result,
            user_email=user_email,
        )
        logger.debug(
            "[slack] clarification buttons posted channel=%s thread=%s id=%s",
            channel_id,
            thread_ts,
            clarification_id,
        )

    async def _handle_clarification_action(
        self,
        *,
        action_id: str,
        clarification_id: str,
        channel_id: str,
        message_ts: str,
        user_id: str,
    ) -> None:
        agent_role = action_id.removeprefix(_CLARIFY_PREFIX)
        if agent_role != "core":
            logger.warning("[slack] unknown clarification agent_role=%s", agent_role)
            return

        pending = self._pending_clarifications.pop(clarification_id, None)
        if not pending:
            logger.warning(
                "[slack] clarification expired or unknown id=%s", clarification_id
            )
            await self._replace_clarification_message(
                channel_id,
                message_ts,
                "Selection already handled (or expired).",
            )
            return

        label = "CORE"
        await self._replace_clarification_message(
            channel_id,
            message_ts,
            f"Got it — routing to *{label}*.",
        )

        query = pending["query"]
        thread_ts = pending["thread_ts"]
        reply_user_id = pending["user_id"] or user_id
        user_email = pending.get("user_email") or await self._resolve_user_email(
            reply_user_id
        )

        create_token_tracker()
        try:
            result = await self._run_agent_query(query)
        except Exception:
            logger.exception(
                "[slack] clarification follow-up failed id=%s agent_role=%s",
                clarification_id,
                agent_role,
            )
            await self._reply_failure(
                channel_id=channel_id or pending["channel_id"],
                thread_ts=thread_ts,
                user_id=reply_user_id,
                query=query,
                text=_AGENT_ERROR_TEXT,
                result={"response": "agent_exception", "tool_calls": [], "trace": []},
                user_email=user_email,
            )
            return

        if result.get("error"):
            await self._reply_failure(
                channel_id=channel_id or pending["channel_id"],
                thread_ts=thread_ts,
                user_id=reply_user_id,
                query=query,
                text=_AGENT_ERROR_TEXT,
                result=result,
                user_email=user_email,
            )
            return

        await self._post_agent_success(
            channel_id=channel_id or pending["channel_id"],
            thread_ts=thread_ts,
            user_id=reply_user_id,
            query=query,
            result=result,
            user_email=user_email,
        )

    async def _replace_clarification_message(
        self, channel_id: str, message_ts: str, text: str
    ) -> None:
        if not channel_id or not message_ts:
            return
        try:
            await asyncio.to_thread(
                self._webclient.chat_update,
                channel=channel_id,
                ts=message_ts,
                text=text,
                blocks=[
                    {
                        "type": "section",
                        "text": {"type": "mrkdwn", "text": text},
                    }
                ],
            )
        except SlackApiError as exc:
            logger.warning("[slack] clarification update failed: %s", exc)

    async def _post_agent_success(
        self,
        *,
        channel_id: str,
        thread_ts: str,
        user_id: str,
        query: str,
        result: dict,
        user_email: str | None,
    ) -> None:
        query_id = await self._record_audit_and_tokens(
            query=query,
            result=result,
            user_email=user_email,
        )
        response_text = self._format_response(result)
        posted_ts = await self._reply_in_thread(
            channel_id=channel_id,
            thread_ts=thread_ts,
            text=response_text,
            user_id=user_id,
        )
        self._remember_thread_note(channel_id, thread_ts, posted_ts, result)
        logger.debug(
            "[slack] reply posted channel=%s thread=%s len=%d",
            channel_id,
            thread_ts,
            len(response_text),
        )
        await self._post_feedback_prompt(channel_id, thread_ts, query_id)

    async def _reply_failure(
        self,
        *,
        channel_id: str,
        thread_ts: str,
        user_id: str,
        query: str,
        text: str,
        result: dict,
        user_email: str | None = None,
    ) -> None:
        await self._reply_in_thread(
            channel_id=channel_id,
            thread_ts=thread_ts,
            text=text,
            user_id=user_id,
        )
        await self._record_audit(
            query=query,
            result=result,
            user_email=user_email or await self._resolve_user_email(user_id),
        )
