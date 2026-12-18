# pyright: reportAttributeAccessIssue=false

import asyncio
import html
import logging
import mimetypes
import os
import re
import shutil
import tempfile
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import requests
from slack_sdk.errors import SlackApiError
from slack_sdk.models.blocks import Block, RichTextBlock

from src.agents.team_router import TeamRouter
from src.agents.team_config import configured_teams
from src.agents.file_inspection import (
    classify_file_bytes,
    extract_video_keyframes,
    is_audio_metadata,
    is_video_metadata,
)
from src.agents.thread_context import (
    build_playground_thread_query,
    compact_thread_history,
    thread_shared_findings,
    validated_note,
)
from src.agents.tools.slack_links import parse_slack_permalink
from src.api.playground_conversations import PlaygroundConversations
from src.api.query_routes import (
    MAX_PLAYGROUND_FILE_COUNT,
    MAX_THREAD_CHARACTERS,
    MAX_THREAD_MESSAGES,
    _ensure_secret_clipboard_column,
    _load_evidence_store,
    _load_secret_clipboard,
    _save_evidence_store,
    _save_secret_clipboard,
)
from src.services.llm.token_tracker import create_token_tracker

logger = logging.getLogger(__name__)

_AGENT_ERROR_TEXT = "Something went wrong while answering. Please try again."
_CLARIFY_PREFIX = "clarify_"
_MAX_NESTED_THREADS = 5
_SLACK_CONVERSATION_TTL_SECONDS = 30 * 24 * 60 * 60
_MAX_SLACK_MEMORY_FILE_BYTES = 20 * 1024 * 1024
_MAX_SLACK_TOTAL_MEMORY_BYTES = 50 * 1024 * 1024
_MAX_SLACK_HAR_FILE_BYTES = 100 * 1024 * 1024
_MAX_SLACK_VIDEO_FILE_BYTES = 50 * 1024 * 1024
_SLACK_DOWNLOAD_TIMEOUT = (5, 20)
_SLACK_DOWNLOAD_CHUNK_BYTES = 64 * 1024

_CODE_SPAN_RE = re.compile(r"```[\s\S]*?```|`[^`\n]+`")
_SLACK_TOKEN_RE = re.compile(r"<([^<>]+)>")
_SLACK_PERMALINK_RE = re.compile(
    r"https://[A-Za-z0-9-]+\.slack\.com/archives/[CGD][A-Z0-9]+/p\d{16}(?:\?[^\s<>|\"'`)]*)?",
    re.IGNORECASE,
)
_USER_MENTION_ID_RE = re.compile(r"<@([UW][A-Z0-9]+)(?:\|[^<>]*)?>")

_SLACK_CLIPBOARD_FALLBACK: dict[str, str] = {}
_SLACK_CLIPBOARD_LOCK = threading.Lock()
_SLACK_EVIDENCE_FALLBACK: dict[str, str] = {}
_SLACK_EVIDENCE_LOCK = threading.Lock()
_MIGRATED_FACTORIES: set[int] = set()


def _slack_conversation_id(channel_id: str, thread_ts: str) -> str:
    """Deterministic UUID per Slack thread so secret clipboard and KV evidence persist like Playground."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"slack:{channel_id}:{thread_ts}"))


def _sanitize_filename(name: str | None, fallback: str = "slack-attachment") -> str:
    raw = str(name or "").replace("\\", "/")
    cleaned = re.sub(r"[\x00-\x1f\x7f]", "", Path(raw).name).strip()[:160]
    return cleaned or fallback


def _format_byte_size(num_bytes: int | None) -> str:
    if not num_bytes or num_bytes <= 0:
        return ""
    if num_bytes >= 1024 * 1024:
        return f"{num_bytes / (1024 * 1024):.1f} MB"
    if num_bytes >= 1024:
        return f"{num_bytes / 1024:.1f} KB"
    return f"{num_bytes} B"


def is_unsupported_media_file(
    *,
    filename: str | None = None,
    mime_type: str | None = None,
    filetype: str | None = None,
) -> bool:
    """Identify audio or video attachments from metadata before downloading."""
    return is_audio_metadata(
        filename=filename, mime_type=mime_type, filetype=filetype
    ) or is_video_metadata(filename=filename, mime_type=mime_type, filetype=filetype)


def _extract_frames_from_video_bytes(
    filename: str, raw_bytes: bytes
) -> list[dict[str, Any]]:
    temp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(prefix="slack-video-", delete=False) as tmp:
            temp_path = tmp.name
            tmp.write(raw_bytes)
        return extract_video_keyframes(temp_path, source_name=filename)
    finally:
        if temp_path:
            try:
                os.unlink(temp_path)
            except OSError:
                pass


def _sanitize_caller_attachments(
    user_attachments: list[dict[str, Any]] | None,
    user_attachment_paths: list[dict[str, Any]] | None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str]]:
    """Inspect actual bytes of caller attachments: ignore audio, never pass octet-stream blindly."""
    safe_attachments: list[dict[str, Any]] = []
    safe_paths: list[dict[str, Any]] = []
    skipped_notes: list[str] = []

    for item in user_attachments or []:
        if not isinstance(item, dict):
            continue
        filename = _sanitize_filename(item.get("filename"))
        declared_mime = str(item.get("mime_type") or "").strip()
        data = item.get("data")
        if not isinstance(data, (bytes, bytearray)) or not data:
            continue
        raw_bytes = bytes(data)
        info = classify_file_bytes(
            raw_bytes, filename=filename, declared_mime=declared_mime
        )
        kind = info["kind"]
        verified_mime = info["mime_type"]
        if kind == "audio":
            continue
        if kind == "video":
            frames = _extract_frames_from_video_bytes(filename, raw_bytes)
            if frames:
                safe_attachments.extend(frames)
            else:
                size_label = _format_byte_size(len(raw_bytes))
                detail = (
                    f"{verified_mime}, {size_label}" if size_label else verified_mime
                )
                skipped_notes.append(f"{filename} ({detail})")
            continue
        if kind == "binary" or verified_mime in {
            "application/octet-stream",
            "binary/octet-stream",
        }:
            skipped_notes.append(f"{filename} ({info['reason']})")
            continue
        if len(raw_bytes) > _MAX_SLACK_MEMORY_FILE_BYTES:
            skipped_notes.append(
                f"{filename} (exceeds {_format_byte_size(_MAX_SLACK_MEMORY_FILE_BYTES)} limit)"
            )
            continue
        safe_attachments.append(
            {"filename": filename, "mime_type": verified_mime, "data": raw_bytes}
        )

    for item in user_attachment_paths or []:
        if not isinstance(item, dict):
            continue
        filename = _sanitize_filename(item.get("filename"), "slack-attachment.har")
        mime_type = str(
            item.get("mime_type")
            or mimetypes.guess_type(filename)[0]
            or "application/json"
        ).strip()
        if is_audio_metadata(filename=filename, mime_type=mime_type):
            continue
        if is_video_metadata(filename=filename, mime_type=mime_type):
            skipped_notes.append(f"{filename} ({mime_type})")
            continue
        path_str = str(item.get("path") or "").strip()
        if not path_str or not os.path.isfile(path_str):
            continue
        safe_paths.append(
            {
                "filename": filename,
                "path": path_str,
                "mime_type": mime_type,
                "size": int(item.get("size") or os.path.getsize(path_str)),
            }
        )

    return safe_attachments, safe_paths, skipped_notes


def _is_auto_truncated_url_label(target: str, label: str) -> bool:
    """Detect Slack auto-generated URL labels (exact match or truncated prefix with ellipsis)."""
    if not label:
        return True
    if label == target:
        return True
    stripped_label = label.rstrip("….")
    if stripped_label and len(stripped_label) >= 12:
        if target.startswith(stripped_label):
            return True
        no_scheme_target = re.sub(r"^https?://", "", target, flags=re.IGNORECASE)
        no_scheme_label = re.sub(r"^https?://", "", stripped_label, flags=re.IGNORECASE)
        if no_scheme_label and no_scheme_target.startswith(no_scheme_label):
            return True
    return False


def _format_slack_date_token(target: str, label: str) -> str:
    """Render <!date^timestamp^format|fallback> with both human fallback and exact UTC time."""
    parts = target.split("^")
    utc_str = ""
    if len(parts) >= 2:
        try:
            ts_int = int(parts[1])
            utc_str = datetime.fromtimestamp(ts_int, tz=timezone.utc).strftime(
                "%Y-%m-%d %H:%M:%S UTC"
            )
        except (ValueError, OSError, OverflowError):
            utc_str = ""
    if label and utc_str and utc_str not in label:
        return f"{label} ({utc_str})"
    if label:
        return label
    if utc_str:
        return utc_str
    return target


def restore_slack_user_mentions(
    text: str,
    user_names: dict[str, str] | None = None,
) -> str:
    """Convert plain-text @DisplayName mentions back into Slack <@U...> tokens outside code spans."""
    if not text or "@" not in text:
        return text

    code_spans: list[str] = []

    def _stash_code(match: re.Match[str]) -> str:
        code_spans.append(match.group(0))
        return f"\x00CODE{len(code_spans) - 1}\x00"

    protected = _CODE_SPAN_RE.sub(_stash_code, text)

    # Protect existing valid Slack tokens like <@U12345> or <mailto:a@b.com>
    slack_tokens: list[str] = []

    def _stash_token(match: re.Match[str]) -> str:
        slack_tokens.append(match.group(0))
        return f"\x00SLKT{len(slack_tokens) - 1}\x00"

    protected = _SLACK_TOKEN_RE.sub(_stash_token, protected)

    # Build unambiguous lowercase-name -> uid map from resolved Slack users
    name_to_uids: dict[str, set[str]] = {}
    for uid, display in (user_names or {}).items():
        clean_uid = str(uid or "").strip()
        clean_name = str(display or "").strip().lstrip("@")
        if clean_uid and clean_name and re.fullmatch(r"[UW][A-Z0-9]+", clean_uid):
            name_to_uids.setdefault(clean_name.casefold(), set()).add(clean_uid)

    unambiguous = {
        name: next(iter(uids)) for name, uids in name_to_uids.items() if len(uids) == 1
    }
    if unambiguous:
        ordered_names = sorted(unambiguous, key=len, reverse=True)
        mention_re = re.compile(
            r"(?<![A-Za-z0-9_./])@("
            + "|".join(re.escape(name) for name in ordered_names)
            + r")(?![A-Za-z0-9_])",
            re.IGNORECASE,
        )
        protected = mention_re.sub(
            lambda m: f"<@{unambiguous[m.group(1).casefold()]}>",
            protected,
        )

    # Also wrap bare @U... / @W... Slack user IDs if the model emitted them without angle brackets
    protected = re.sub(
        r"(?<![A-Za-z0-9_./<])@([UW][A-Z0-9]{8,})(?![A-Za-z0-9_>])",
        r"<@\1>",
        protected,
    )

    for idx, tok in enumerate(slack_tokens):
        protected = protected.replace(f"\x00SLKT{idx}\x00", tok)
    for idx, span in enumerate(code_spans):
        protected = protected.replace(f"\x00CODE{idx}\x00", span)
    return protected


def parse_slack_mrkdwn(
    text: str,
    *,
    bot_user_id: str | None = None,
    user_names: dict[str, str] | None = None,
) -> str:
    """Convert inbound Slack mrkdwn into clean human-readable text while preserving exact URLs and code spans."""
    if not text:
        return ""

    code_spans: list[str] = []

    def _stash_code(match: re.Match[str]) -> str:
        code_spans.append(match.group(0))
        return f"\x00CODE{len(code_spans) - 1}\x00"

    protected = _CODE_SPAN_RE.sub(_stash_code, text)

    def _replace_token(match: re.Match[str]) -> str:
        body = match.group(1)
        target, has_label, label = body.partition("|")
        target = html.unescape(target.strip())
        label = html.unescape(label.strip())

        if target.startswith(("@U", "@W")):
            uid = target[1:]
            if bot_user_id and uid == bot_user_id:
                return ""
            if has_label and label:
                return f"@{label.lstrip('@')}"
            if user_names and user_names.get(uid):
                return f"@{user_names[uid]}"
            return target
        if target.startswith("#C"):
            return f"#{label.lstrip('#')}" if has_label and label else target
        if target.startswith("!subteam^"):
            return f"@{label.lstrip('@')}" if has_label and label else "@group"
        if target.startswith("!date^"):
            return _format_slack_date_token(target, label if has_label else "")
        if target.startswith("!"):
            return label if has_label and label else f"@{target[1:]}"
        if target.startswith("mailto:"):
            addr = target.removeprefix("mailto:")
            if has_label and label and label != addr:
                return f"{label} ({addr})"
            return addr
        if has_label and not _is_auto_truncated_url_label(target, label):
            return f"{label} ({target})"
        return target

    unwrapped = _SLACK_TOKEN_RE.sub(_replace_token, protected)
    unescaped = html.unescape(unwrapped)

    for idx, span in enumerate(code_spans):
        unescaped = unescaped.replace(f"\x00CODE{idx}\x00", html.unescape(span))

    cleaned_lines = [
        re.sub(r"[ \t]{2,}", " ", line).strip() for line in unescaped.splitlines()
    ]
    return "\n".join(cleaned_lines).strip()


def _render_block_text_obj(
    obj: Any,
    *,
    bot_user_id: str | None = None,
    user_names: dict[str, str] | None = None,
) -> str:
    if not isinstance(obj, dict):
        return ""
    raw = str(obj.get("text") or "").strip()
    if not raw:
        return ""
    if obj.get("type") == "plain_text":
        return html.unescape(raw)
    return parse_slack_mrkdwn(raw, bot_user_id=bot_user_id, user_names=user_names)


def _extract_rich_text_blocks(
    blocks: list[dict[str, Any]] | None,
    *,
    bot_user_id: str | None = None,
    user_names: dict[str, str] | None = None,
) -> str | None:
    """Parse Slack Block Kit rich_text blocks via slack-sdk when available."""
    if not blocks or not isinstance(blocks, list):
        return None
    try:
        parsed_blocks = Block.parse_all(blocks)
    except Exception:
        return None

    rich_blocks = [b for b in parsed_blocks if isinstance(b, RichTextBlock)]
    if not rich_blocks:
        return None

    def _render_element(el: Any) -> str:
        if not isinstance(el, dict):
            el = el.to_dict() if hasattr(el, "to_dict") else {}
        el_type = el.get("type")
        if el_type == "text":
            return str(el.get("text") or "")
        if el_type == "link":
            url = str(el.get("url") or "").strip()
            label = str(el.get("text") or "").strip()
            if label and not _is_auto_truncated_url_label(url, label):
                return f"{label} ({url})"
            return url
        if el_type == "user":
            uid = str(el.get("user_id") or "").strip()
            if bot_user_id and uid == bot_user_id:
                return ""
            if user_names and user_names.get(uid):
                return f"@{user_names[uid]}"
            return f"@{uid}" if uid else ""
        if el_type == "channel":
            cid = str(el.get("channel_id") or "").strip()
            return f"#{cid}" if cid else ""
        if el_type == "usergroup":
            ugid = str(el.get("usergroup_id") or "").strip()
            return f"@subteam:{ugid}" if ugid else "@group"
        if el_type == "broadcast":
            rng = str(el.get("range") or "").strip()
            return f"@{rng}" if rng else ""
        if el_type == "emoji":
            name = str(el.get("name") or "").strip()
            return f":{name}:" if name else ""
        if el_type == "date":
            ts = el.get("timestamp")
            fallback = str(el.get("fallback") or "").strip()
            if ts is not None:
                return _format_slack_date_token(f"!date^{ts}^", fallback)
            return fallback
        if el_type in {"rich_text_section", "rich_text_quote"}:
            inner = "".join(
                _render_element(child) for child in el.get("elements") or []
            )
            if el_type == "rich_text_quote":
                return "\n".join(f"> {line}" for line in inner.splitlines())
            return inner
        if el_type == "rich_text_preformatted":
            inner = "".join(
                _render_element(child) for child in el.get("elements") or []
            )
            return f"```\n{inner}\n```"
        if el_type == "rich_text_list":
            style = el.get("style")
            items = []
            for idx, child in enumerate(el.get("elements") or [], 1):
                prefix = f"{idx}. " if style == "ordered" else "- "
                items.append(prefix + _render_element(child).strip())
            return "\n".join(items)
        return ""

    rendered_parts = [_render_element(block.to_dict()).strip() for block in rich_blocks]
    combined = "\n\n".join(part for part in rendered_parts if part)
    if not combined:
        return None
    cleaned_lines = [
        re.sub(r"[ \t]{2,}", " ", line).strip() for line in combined.splitlines()
    ]
    return "\n".join(cleaned_lines).strip() or None


def _extract_structured_blocks_text(
    blocks: list[dict[str, Any]] | None,
    *,
    bot_user_id: str | None = None,
    user_names: dict[str, str] | None = None,
) -> str:
    """Extract human-visible text from header, section, fields, context, and rich_text blocks."""
    if not blocks or not isinstance(blocks, list):
        return ""
    sections: list[str] = []
    for block in blocks:
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        if btype == "rich_text":
            rt = _extract_rich_text_blocks(
                [block], bot_user_id=bot_user_id, user_names=user_names
            )
            if rt:
                sections.append(rt)
        elif btype == "header":
            hdr = _render_block_text_obj(
                block.get("text"), bot_user_id=bot_user_id, user_names=user_names
            )
            if hdr:
                sections.append(hdr)
        elif btype == "section":
            sec_parts: list[str] = []
            main_txt = _render_block_text_obj(
                block.get("text"), bot_user_id=bot_user_id, user_names=user_names
            )
            if main_txt:
                sec_parts.append(main_txt)
            for fld in block.get("fields") or []:
                fld_txt = _render_block_text_obj(
                    fld, bot_user_id=bot_user_id, user_names=user_names
                )
                if fld_txt:
                    sec_parts.append(fld_txt)
            if sec_parts:
                sections.append("\n".join(sec_parts))
        elif btype == "context":
            ctx_parts: list[str] = []
            for el in block.get("elements") or []:
                el_txt = _render_block_text_obj(
                    el, bot_user_id=bot_user_id, user_names=user_names
                )
                if el_txt:
                    ctx_parts.append(el_txt)
            if ctx_parts:
                sections.append(" | ".join(ctx_parts))
    return "\n".join(sections).strip()


def _extract_attachments_text(
    attachments: list[dict[str, Any]] | None,
    *,
    bot_user_id: str | None = None,
    user_names: dict[str, str] | None = None,
) -> str:
    """Extract human-visible text from legacy/bot attachments and forwarded Slack messages."""
    if not attachments or not isinstance(attachments, list):
        return ""
    rendered_attachments: list[str] = []
    for att in attachments:
        if not isinstance(att, dict):
            continue
        parts: list[str] = []
        author = str(att.get("author_name") or "").strip()
        channel = str(att.get("channel_name") or "").strip()
        from_url = str(att.get("from_url") or "").strip()
        if att.get("is_share") or att.get("is_msg_unfurl"):
            header_bits = [
                bit
                for bit in (author, f"#{channel}" if channel else "", from_url)
                if bit
            ]
            if header_bits:
                parts.append(f"[Shared Slack message ({' — '.join(header_bits)})]:")
        elif author:
            parts.append(author)

        pretext = parse_slack_mrkdwn(
            str(att.get("pretext") or ""),
            bot_user_id=bot_user_id,
            user_names=user_names,
        )
        if pretext:
            parts.append(pretext)

        title = parse_slack_mrkdwn(
            str(att.get("title") or ""),
            bot_user_id=bot_user_id,
            user_names=user_names,
        )
        title_link = str(att.get("title_link") or "").strip()
        if title and title_link and title != title_link:
            parts.append(f"{title} ({title_link})")
        elif title:
            parts.append(title)
        elif title_link:
            parts.append(title_link)

        att_text = parse_slack_mrkdwn(
            str(att.get("text") or ""),
            bot_user_id=bot_user_id,
            user_names=user_names,
        )
        if att_text:
            parts.append(att_text)

        att_blocks = _extract_structured_blocks_text(
            att.get("blocks"),
            bot_user_id=bot_user_id,
            user_names=user_names,
        )
        if att_blocks and att_blocks not in "\n".join(parts):
            parts.append(att_blocks)

        for fld in att.get("fields") or []:
            if not isinstance(fld, dict):
                continue
            ftitle = parse_slack_mrkdwn(
                str(fld.get("title") or ""),
                bot_user_id=bot_user_id,
                user_names=user_names,
            )
            fval = parse_slack_mrkdwn(
                str(fld.get("value") or ""),
                bot_user_id=bot_user_id,
                user_names=user_names,
            )
            if ftitle and fval:
                parts.append(f"{ftitle}: {fval}")
            elif ftitle or fval:
                parts.append(ftitle or fval)

        footer = parse_slack_mrkdwn(
            str(att.get("footer") or ""),
            bot_user_id=bot_user_id,
            user_names=user_names,
        )
        if footer:
            parts.append(footer)

        if not parts:
            fallback = parse_slack_mrkdwn(
                str(att.get("fallback") or ""),
                bot_user_id=bot_user_id,
                user_names=user_names,
            )
            if fallback:
                parts.append(fallback)

        if parts:
            rendered_attachments.append("\n".join(parts))

    return "\n\n".join(rendered_attachments).strip()


def normalize_slack_message_text(
    message: dict[str, Any],
    *,
    bot_user_id: str | None = None,
    user_names: dict[str, str] | None = None,
) -> str:
    """Normalize a Slack message payload (text, blocks, and attachments) into everything a human sees."""
    raw_text = str(message.get("text") or "")
    parsed_text = parse_slack_mrkdwn(
        raw_text, bot_user_id=bot_user_id, user_names=user_names
    )
    if parsed_text == "This content can't be displayed.":
        parsed_text = ""

    blocks = message.get("blocks")
    blocks_text = _extract_structured_blocks_text(
        blocks, bot_user_id=bot_user_id, user_names=user_names
    )
    attachments_text = _extract_attachments_text(
        message.get("attachments"), bot_user_id=bot_user_id, user_names=user_names
    )

    sections: list[str] = []
    if parsed_text:
        sections.append(parsed_text)
    if blocks_text:
        if not parsed_text:
            sections.append(blocks_text)
        elif blocks_text not in parsed_text and parsed_text not in blocks_text:
            # Bot/workflow alerts often keep a short summary in `text` while putting
            # the full structured fields/sections in `blocks`. Include both.
            sections.append(blocks_text)
    if attachments_text:
        if not sections or attachments_text not in "\n".join(sections):
            sections.append(attachments_text)

    return "\n\n".join(sections).strip()


def _collect_slack_files(
    thread_history: list[dict[str, Any]],
    files: list[dict[str, Any]] | None,
    user_id: str,
    bot_id: str | None,
) -> list[dict[str, Any]]:
    """Collect unique user-uploaded Slack file descriptors across the message, thread, and 1-level nested threads."""
    seen_keys: set[str] = set()
    collected: list[dict[str, Any]] = []
    messages = [*thread_history, {"files": files or [], "user": user_id}]
    for message in messages:
        if not isinstance(message, dict):
            continue
        if (
            message.get("bot_id")
            or message.get("bot_profile")
            or (bot_id and message.get("user") == bot_id)
        ):
            continue
        for file_obj in message.get("files", []) or []:
            if not isinstance(file_obj, dict):
                continue
            file_id = str(file_obj.get("id") or file_obj.get("file_id") or "").strip()
            raw_name = str(
                file_obj.get("name") or file_obj.get("title") or file_id or ""
            ).strip()
            dedup_key = file_id or raw_name
            if not dedup_key or dedup_key in seen_keys:
                continue
            seen_keys.add(dedup_key)
            collected.append(file_obj)
    return collected


def _download_slack_file_bytes(
    url: str,
    token: str,
    *,
    max_bytes: int,
    expected_mime: str,
) -> bytes | None:
    """Stream-download a Slack private file into memory with strict size and auth-redirect guards."""
    if not url or not token:
        return None
    try:
        with requests.get(
            url,
            headers={"Authorization": f"Bearer {token}"},
            timeout=_SLACK_DOWNLOAD_TIMEOUT,
            stream=True,
            allow_redirects=True,
        ) as resp:
            if resp.status_code != 200:
                logger.warning(
                    "[slack] file download returned HTTP %s", resp.status_code
                )
                return None
            resp_ct = (
                str(resp.headers.get("content-type") or "")
                .split(";", 1)[0]
                .strip()
                .lower()
            )
            if resp_ct.startswith("audio/"):
                return None
            if resp_ct == "text/html" and not expected_mime.startswith("text/html"):
                logger.warning(
                    "[slack] file download returned HTML login page instead of file bytes"
                )
                return None
            content_length = resp.headers.get("content-length")
            if content_length:
                try:
                    if int(content_length) > max_bytes:
                        return None
                except ValueError:
                    pass
            buf = bytearray()
            for chunk in resp.iter_content(chunk_size=_SLACK_DOWNLOAD_CHUNK_BYTES):
                if not chunk:
                    continue
                buf.extend(chunk)
                if len(buf) > max_bytes:
                    return None
            return bytes(buf) if buf else None
    except Exception as exc:
        logger.warning("[slack] file download failed: %s", exc)
        return None


def _download_slack_file_to_tempfile(
    url: str,
    token: str,
    *,
    suffix: str = ".tmp",
    max_bytes: int = _MAX_SLACK_VIDEO_FILE_BYTES,
) -> tuple[str, int] | None:
    """Stream-download a Slack file (such as a video) to a temp file without buffering in RAM."""
    if not url or not token:
        return None
    temp_path: str | None = None
    try:
        with requests.get(
            url,
            headers={"Authorization": f"Bearer {token}"},
            timeout=_SLACK_DOWNLOAD_TIMEOUT,
            stream=True,
            allow_redirects=True,
        ) as resp:
            if resp.status_code != 200:
                return None
            resp_ct = (
                str(resp.headers.get("content-type") or "")
                .split(";", 1)[0]
                .strip()
                .lower()
            )
            if resp_ct.startswith("audio/") or resp_ct == "text/html":
                return None
            content_length = resp.headers.get("content-length")
            if content_length:
                try:
                    if int(content_length) > max_bytes:
                        return None
                except ValueError:
                    pass
            total = 0
            with tempfile.NamedTemporaryFile(
                prefix="slack-file-", suffix=suffix, delete=False
            ) as tmp:
                temp_path = tmp.name
                for chunk in resp.iter_content(chunk_size=_SLACK_DOWNLOAD_CHUNK_BYTES):
                    if not chunk:
                        continue
                    total += len(chunk)
                    if total > max_bytes:
                        raise ValueError("File exceeds size limit")
                    tmp.write(chunk)
            if total <= 0:
                raise ValueError("Empty file")
            return temp_path, total
    except Exception as exc:
        logger.warning("[slack] temp file download failed: %s", exc)
        if temp_path:
            try:
                os.unlink(temp_path)
            except OSError:
                pass
        return None


def _thread_attachment_context(
    thread_history: list[dict],
    files: list[dict] | None,
    user_id: str,
    bot_id: str | None,
    *,
    handled_file_ids: set[str] | None = None,
    extra_skipped_notes: list[str] | None = None,
) -> str:
    """Describe remaining readable Slack files; silently ignore audio and note skipped videos/binaries."""
    handled = handled_file_ids or set()
    fallback_files: dict[str, str] = {}
    skipped_notes: list[str] = list(extra_skipped_notes or [])

    for file_obj in _collect_slack_files(thread_history, files, user_id, bot_id):
        file_id = str(file_obj.get("id") or file_obj.get("file_id") or "").strip()
        name = _sanitize_filename(
            file_obj.get("name") or file_obj.get("title") or file_id
        )
        mime_type = str(
            file_obj.get("mimetype") or mimetypes.guess_type(name)[0] or ""
        ).strip()
        filetype = str(file_obj.get("filetype") or "").strip()
        size_val = file_obj.get("size")
        size_int = (
            int(size_val)
            if isinstance(size_val, (int, float)) and size_val > 0
            else None
        )

        # Audio files are ignored completely.
        if is_audio_metadata(filename=name, mime_type=mime_type, filetype=filetype):
            continue

        if file_id and file_id in handled:
            continue

        if is_video_metadata(filename=name, mime_type=mime_type, filetype=filetype):
            size_label = _format_byte_size(size_int)
            detail = (
                f"{mime_type or 'video'}, {size_label}"
                if size_label
                else (mime_type or "video")
            )
            note = f"{name} ({detail})"
            if note not in skipped_notes:
                skipped_notes.append(note)
            continue

        if file_id:
            fallback_files[file_id] = name

    parts: list[str] = []
    if fallback_files:
        file_list = "; ".join(
            f"{name} (file ID {file_id})" for file_id, name in fallback_files.items()
        )
        parts.append(
            f"Attached files in this Slack message or thread: {file_list}. "
            "Inspect these files with slack_read_file when they are relevant to the investigation."
        )
    if skipped_notes:
        skipped_list = "; ".join(skipped_notes)
        parts.append(
            f"Skipped unsupported video/binary attachments in this Slack thread (do not attempt to download or inspect): {skipped_list}."
        )
    if not parts:
        return ""
    return "\n\n" + "\n\n".join(parts)


class SlackAgentMixin:
    def _playground_conversations(self) -> PlaygroundConversations:
        session_factory = getattr(self.services, "session_factory", None)
        existing = getattr(self, "_slack_playground_conversations", None)
        existing_sf = getattr(self, "_slack_playground_conversations_sf", None)
        if (
            isinstance(existing, PlaygroundConversations)
            and existing_sf is session_factory
        ):
            return existing
        conversations = PlaygroundConversations(
            session_factory=session_factory,
            ttl_seconds=_SLACK_CONVERSATION_TTL_SECONDS,
        )
        self._slack_playground_conversations = conversations
        self._slack_playground_conversations_sf = session_factory
        return conversations

    @staticmethod
    def _compact_token_usage(usage: Any) -> dict[str, Any] | None:
        if not isinstance(usage, dict):
            return None
        total_in = int(usage.get("total_input_tokens") or 0)
        total_out = int(usage.get("total_output_tokens") or 0)
        cache_write = int(usage.get("total_cache_creation_input_tokens") or 0)
        cache_read = int(usage.get("total_cache_read_input_tokens") or 0)
        if not (total_in or total_out or cache_write or cache_read):
            return None
        pct = usage.get("effective_cache_hit_pct")
        effective_pct = (
            float(pct)
            if pct is not None
            else (round((cache_read / total_in) * 100.0, 1) if total_in > 0 else 0.0)
        )
        return {
            "total_input_tokens": total_in,
            "total_output_tokens": total_out,
            "total_cache_creation_input_tokens": cache_write,
            "total_cache_read_input_tokens": cache_read,
            "effective_cache_hit_pct": effective_pct,
            "estimated_cost_usd": float(usage.get("estimated_cost_usd") or 0.0),
        }

    async def _save_playground_conversation(
        self,
        *,
        conversation_id: str | None,
        user_question: str,
        result: dict[str, Any],
        query_id: str | None = None,
        attachment_names: list[str] | None = None,
        visible_messages: list[dict[str, Any]] | None = None,
        bot_id: str | None = None,
        user_names: dict[str, str] | None = None,
        team: str = "core",
    ) -> bool:
        """Persist Slack thread turns into PlaygroundConversations so Slack runs appear in Playground."""
        if not conversation_id or not isinstance(result.get("response"), str):
            return False
        conversations = self._playground_conversations()
        try:
            existing = await asyncio.to_thread(conversations.load, conversation_id)
        except Exception:
            logger.debug(
                "[slack] could not load existing playground conversation_id=%s",
                conversation_id,
                exc_info=True,
            )
            existing = None

        messages: list[dict[str, Any]] = (
            list(existing) if isinstance(existing, list) else []
        )
        if not messages and visible_messages:
            human_speakers = {
                str(m.get("user") or "")
                for m in visible_messages
                if isinstance(m, dict)
                and not m.get("bot_id")
                and not m.get("bot_profile")
                and not (bot_id and m.get("user") == bot_id)
                and m.get("user")
            }
            multi_human = len(human_speakers) > 1
            for msg in visible_messages[-MAX_THREAD_MESSAGES:]:
                content = str(msg.get("text") or "").strip()
                if not content:
                    continue
                is_bot = bool(
                    msg.get("bot_id")
                    or msg.get("bot_profile")
                    or (bot_id and msg.get("user") == bot_id)
                )
                if not is_bot and multi_human:
                    uid = str(msg.get("user") or "").strip()
                    speaker = (user_names or {}).get(uid) or str(
                        msg.get("username") or uid
                    )
                    if speaker:
                        content = f"{speaker}: {content}"
                entry: dict[str, Any] = {
                    "role": "assistant" if is_bot else "user",
                    "content": content,
                }
                if is_bot and msg.get("_investigation_context") is not None:
                    entry["investigation_context"] = msg["_investigation_context"]
                messages.append(entry)

        user_content = user_question.strip()
        if attachment_names:
            user_content += "\n\nAttached files: " + ", ".join(attachment_names)
        assistant_entry: dict[str, Any] = {
            "role": "assistant",
            "content": result["response"],
            "investigation_context": result.get("investigation_context"),
            "team": team,
        }
        if query_id:
            assistant_entry["query_id"] = str(query_id)
        compact_usage = self._compact_token_usage(result.get("token_usage"))
        if compact_usage is not None:
            assistant_entry["token_usage"] = compact_usage
        messages.extend(
            [
                {"role": "user", "content": user_content, "team": team},
                assistant_entry,
            ]
        )
        messages = compact_thread_history(messages)
        try:
            await asyncio.to_thread(conversations.save, conversation_id, messages)
            return True
        except Exception:
            logger.exception(
                "[slack] failed to save playground conversation_id=%s",
                conversation_id,
            )
            return False

    def _slack_bot_token(self) -> str:
        webclient = getattr(self, "_webclient", None)
        token = getattr(webclient, "token", None) if webclient is not None else None
        return str(token or "").strip()

    async def _prepare_slack_attachments(
        self,
        *,
        context_messages: list[dict[str, Any]],
        files: list[dict[str, Any]] | None,
        user_id: str,
        bot_id: str | None,
        caller_attachments: list[dict[str, Any]] | None = None,
        caller_attachment_paths: list[dict[str, Any]] | None = None,
    ) -> tuple[
        list[dict[str, Any]], list[dict[str, Any]], set[str], list[str], list[str]
    ]:
        """Download non-video Slack files into Playground-compatible user_attachments / user_attachment_paths."""
        attachments, attachment_paths, skipped_notes = _sanitize_caller_attachments(
            caller_attachments, caller_attachment_paths
        )
        downloaded_ids: set[str] = set()
        temp_har_paths: list[str] = []
        token = self._slack_bot_token()
        if not token:
            return (
                attachments,
                attachment_paths,
                downloaded_ids,
                temp_har_paths,
                skipped_notes,
            )

        existing_names = {
            *(item["filename"] for item in attachments),
            *(item["filename"] for item in attachment_paths),
        }
        total_memory_bytes = sum(len(item["data"]) for item in attachments)
        downloaded_count = len(attachments) + len(attachment_paths)

        for file_obj in _collect_slack_files(context_messages, files, user_id, bot_id):
            if downloaded_count >= MAX_PLAYGROUND_FILE_COUNT:
                break
            file_id = str(file_obj.get("id") or file_obj.get("file_id") or "").strip()
            filename = _sanitize_filename(
                file_obj.get("name") or file_obj.get("title") or file_id
            )
            if filename in existing_names:
                if file_id:
                    downloaded_ids.add(file_id)
                continue
            declared_mime = str(
                file_obj.get("mimetype") or mimetypes.guess_type(filename)[0] or ""
            ).strip()
            filetype = str(file_obj.get("filetype") or "").strip()

            # Audio files are ignored completely without downloading.
            if is_audio_metadata(
                filename=filename, mime_type=declared_mime, filetype=filetype
            ):
                if file_id:
                    downloaded_ids.add(file_id)
                continue

            download_url = str(
                file_obj.get("url_private_download")
                or file_obj.get("url_private")
                or ""
            ).strip()
            if not download_url:
                continue

            size_val = file_obj.get("size")
            size_int = (
                int(size_val)
                if isinstance(size_val, (int, float)) and size_val > 0
                else None
            )

            # Video files: cheaply extract JPEG keyframes locally via ffmpeg if available; never send raw video.
            if is_video_metadata(
                filename=filename, mime_type=declared_mime, filetype=filetype
            ):
                if file_id:
                    downloaded_ids.add(file_id)
                if shutil.which("ffmpeg") and (
                    not size_int or size_int <= _MAX_SLACK_VIDEO_FILE_BYTES
                ):
                    vid_dl = await asyncio.to_thread(
                        _download_slack_file_to_tempfile,
                        download_url,
                        token,
                        suffix=Path(filename).suffix or ".mp4",
                        max_bytes=_MAX_SLACK_VIDEO_FILE_BYTES,
                    )
                    if vid_dl is not None:
                        vid_path, _ = vid_dl
                        try:
                            frames = await asyncio.to_thread(
                                extract_video_keyframes,
                                vid_path,
                                source_name=filename,
                            )
                        finally:
                            try:
                                os.unlink(vid_path)
                            except OSError:
                                pass
                        if frames:
                            for frame in frames:
                                if downloaded_count >= MAX_PLAYGROUND_FILE_COUNT:
                                    break
                                if (
                                    total_memory_bytes + len(frame["data"])
                                    > _MAX_SLACK_TOTAL_MEMORY_BYTES
                                ):
                                    break
                                attachments.append(frame)
                                existing_names.add(frame["filename"])
                                total_memory_bytes += len(frame["data"])
                                downloaded_count += 1
                            continue
                size_label = _format_byte_size(size_int)
                detail = (
                    f"{declared_mime or 'video'}, {size_label}"
                    if size_label
                    else (declared_mime or "video")
                )
                skipped_notes.append(f"{filename} ({detail})")
                continue

            if filename.lower().endswith((".har", ".chls")):
                if size_int and size_int > _MAX_SLACK_HAR_FILE_BYTES:
                    continue
                suffix = ".chls" if filename.lower().endswith(".chls") else ".har"
                capture_result = await asyncio.to_thread(
                    _download_slack_file_to_tempfile,
                    download_url,
                    token,
                    suffix=suffix,
                    max_bytes=_MAX_SLACK_HAR_FILE_BYTES,
                )
                if capture_result is not None:
                    temp_path, actual_size = capture_result
                    temp_har_paths.append(temp_path)
                    attachment_paths.append(
                        {
                            "filename": filename,
                            "path": temp_path,
                            "mime_type": (
                                "application/vnd.charles-session"
                                if suffix == ".chls"
                                else "application/json"
                            ),
                            "size": actual_size,
                        }
                    )
                    existing_names.add(filename)
                    if file_id:
                        downloaded_ids.add(file_id)
                    downloaded_count += 1
                continue

            remaining_budget = min(
                _MAX_SLACK_MEMORY_FILE_BYTES,
                _MAX_SLACK_TOTAL_MEMORY_BYTES - total_memory_bytes,
            )
            if remaining_budget <= 0:
                continue
            if size_int and size_int > remaining_budget:
                continue

            data = await asyncio.to_thread(
                _download_slack_file_bytes,
                download_url,
                token,
                max_bytes=remaining_budget,
                expected_mime=declared_mime,
            )
            if data is None:
                continue

            # Always sniff actual bytes before forwarding — never trust octet-stream or extension blindly.
            info = classify_file_bytes(
                data, filename=filename, declared_mime=declared_mime
            )
            kind = info["kind"]
            verified_mime = info["mime_type"]
            if file_id:
                downloaded_ids.add(file_id)
            if kind == "audio":
                continue
            if kind == "video":
                frames = await asyncio.to_thread(
                    _extract_frames_from_video_bytes, filename, data
                )
                if frames:
                    for frame in frames:
                        if downloaded_count >= MAX_PLAYGROUND_FILE_COUNT:
                            break
                        if (
                            total_memory_bytes + len(frame["data"])
                            > _MAX_SLACK_TOTAL_MEMORY_BYTES
                        ):
                            break
                        attachments.append(frame)
                        existing_names.add(frame["filename"])
                        total_memory_bytes += len(frame["data"])
                        downloaded_count += 1
                else:
                    size_label = _format_byte_size(len(data))
                    detail = (
                        f"{verified_mime}, {size_label}"
                        if size_label
                        else verified_mime
                    )
                    skipped_notes.append(f"{filename} ({detail})")
                continue
            if kind == "binary" or verified_mime in {
                "application/octet-stream",
                "binary/octet-stream",
            }:
                skipped_notes.append(f"{filename} ({info['reason']})")
                continue

            attachments.append(
                {"filename": filename, "mime_type": verified_mime, "data": data}
            )
            existing_names.add(filename)
            total_memory_bytes += len(data)
            downloaded_count += 1

        return (
            attachments,
            attachment_paths,
            downloaded_ids,
            temp_har_paths,
            skipped_notes,
        )

    async def _resolve_user_display_names(
        self,
        user_ids: set[str],
        bot_id: str | None,
    ) -> dict[str, str]:
        """Resolve Slack user IDs to human display names so <@U...> mentions read like Slack UI."""
        raw_cache = getattr(self, "_user_display_names_cache", None)
        cache: dict[str, str] = raw_cache if isinstance(raw_cache, dict) else {}
        if not isinstance(raw_cache, dict):
            self._user_display_names_cache = cache

        webclient = getattr(self, "_webclient", None)
        for uid in sorted(user_ids):
            if not uid or (bot_id and uid == bot_id) or uid in cache:
                continue
            if webclient is None or not hasattr(webclient, "users_info"):
                continue
            try:
                resp = await asyncio.to_thread(webclient.users_info, user=uid)
                user_obj = (
                    resp.get("user")
                    if isinstance(resp, dict)
                    else getattr(resp, "data", {}).get("user")
                )
                if isinstance(user_obj, dict):
                    profile = user_obj.get("profile") or {}
                    display = (
                        str(profile.get("display_name") or "").strip()
                        or str(profile.get("real_name") or "").strip()
                        or str(user_obj.get("real_name") or "").strip()
                        or str(user_obj.get("name") or "").strip()
                    )
                    if display:
                        cache[uid] = display
            except Exception:
                logger.debug("[slack] could not resolve user display name uid=%s", uid)
        return dict(cache)

    def _collect_mentioned_user_ids(self, texts: list[str]) -> set[str]:
        ids: set[str] = set()
        for text in texts:
            if not text:
                continue
            for match in _USER_MENTION_ID_RE.finditer(text):
                ids.add(match.group(1))
        return ids

    def _normalize_thread_messages(
        self,
        messages: list[dict[str, Any]],
        bot_id: str | None,
        user_names: dict[str, str] | None = None,
    ) -> list[dict[str, Any]]:
        normalized: list[dict[str, Any]] = []
        for msg in messages:
            if not isinstance(msg, dict):
                continue
            is_bot = bool(
                msg.get("bot_id")
                or msg.get("bot_profile")
                or (bot_id and msg.get("user") == bot_id)
            )
            cleaned = normalize_slack_message_text(
                msg,
                bot_user_id=None if is_bot else bot_id,
                user_names=user_names,
            )
            normalized.append({**msg, "text": cleaned})
        return normalized

    async def _resolve_nested_threads(
        self,
        *,
        texts: list[str],
        root_channel_id: str,
        root_thread_ts: str,
        bot_id: str | None,
    ) -> tuple[str, list[str], list[dict[str, Any]]]:
        """Follow Slack message/thread permalinks strictly one level deep."""
        targets: list[dict[str, str]] = []
        seen_threads: set[tuple[str, str]] = {(root_channel_id, root_thread_ts)}

        for text in texts:
            if not text:
                continue
            for match in _SLACK_PERMALINK_RE.finditer(text):
                raw_url = match.group(0).rstrip(".,;:)]}")
                try:
                    target = parse_slack_permalink(raw_url)
                except ValueError:
                    continue
                key = (target["channel_id"], target["thread_ts"])
                if key in seen_threads:
                    continue
                seen_threads.add(key)
                targets.append({**target, "url": raw_url})
                if len(targets) >= _MAX_NESTED_THREADS:
                    break
            if len(targets) >= _MAX_NESTED_THREADS:
                break

        if not targets:
            return "", [], []

        sections: list[str] = []
        nested_user_statements: list[str] = []
        nested_messages_all: list[dict[str, Any]] = []

        for target in targets:
            target_channel = target["channel_id"]
            target_thread_ts = target["thread_ts"]
            linked_msg_ts = target["linked_message_ts"]
            try:
                raw_nested = await self._read_thread(target_channel, target_thread_ts)
            except Exception as exc:
                logger.warning(
                    "[slack] could not read referenced thread channel=%s thread=%s: %s",
                    target_channel,
                    target_thread_ts,
                    exc,
                )
                sections.append(
                    f"[Referenced Slack thread {target['url']} could not be read: {exc}]"
                )
                continue

            nested_raw_texts = [
                str(m.get("text") or "")
                for m in (raw_nested or [])
                if isinstance(m, dict)
            ]
            nested_user_ids = self._collect_mentioned_user_ids(nested_raw_texts)
            for m in raw_nested or []:
                if isinstance(m, dict) and m.get("user"):
                    nested_user_ids.add(str(m["user"]))
            user_names = await self._resolve_user_display_names(nested_user_ids, bot_id)

            # One level deep only: normalize messages without recursing into further links.
            normalized_nested = self._normalize_thread_messages(
                raw_nested or [], bot_id, user_names=user_names
            )
            if not normalized_nested:
                continue

            nested_messages_all.extend(normalized_nested)
            lines: list[str] = [
                f"[Referenced Slack thread ({target['url']}) — channel {target_channel}, thread {target_thread_ts}]:"
            ]
            for msg in normalized_nested:
                text_val = str(msg.get("text") or "").strip()
                if not text_val:
                    continue
                is_bot = bool(
                    msg.get("bot_id")
                    or msg.get("bot_profile")
                    or (bot_id and msg.get("user") == bot_id)
                )
                role = "assistant" if is_bot else "user"
                uid = str(msg.get("user") or "").strip()
                author_name = (
                    "assistant"
                    if is_bot
                    else (
                        user_names.get(uid)
                        or str(msg.get("username") or uid or "unknown")
                    )
                )
                marker = (
                    " [linked message]"
                    if str(msg.get("ts") or "") == linked_msg_ts
                    and linked_msg_ts != target_thread_ts
                    else ""
                )
                lines.append(f"[{role} ({author_name}){marker}]: {text_val}")
                if not is_bot:
                    nested_user_statements.append(text_val)

            if len(lines) > 1:
                sections.append("\n".join(lines))

        return "\n\n".join(sections), nested_user_statements, nested_messages_all

    async def _run_agent_query(
        self,
        query: str,
        *,
        user_statements: list[str] | None = None,
        prior_findings: list[dict] | None = None,
        team: str = "core",
        conversation_id: str | None = None,
        prior_secret_clipboard: str | None = None,
        on_secret_clipboard: Any = None,
        prior_evidence_store: str | None = None,
        on_evidence_store: Any = None,
        user_attachments: list[dict[str, Any]] | None = None,
        user_attachment_paths: list[dict[str, Any]] | None = None,
    ) -> dict:
        router = getattr(self.services, "team_router", TeamRouter(set(configured_teams())))
        route = router.route(query, requested_team=team)
        loop = asyncio.get_running_loop()
        logger.debug(
            "[slack] agent query starting team=%s len=%d", route.team, len(route.query)
        )
        started = loop.time()

        def run_query() -> dict:
            kwargs: dict[str, Any] = {}
            if user_statements:
                kwargs["user_statements"] = user_statements
            if prior_findings:
                kwargs["prior_findings"] = prior_findings
            if conversation_id:
                kwargs["conversation_id"] = conversation_id
            if prior_secret_clipboard:
                kwargs["prior_secret_clipboard"] = prior_secret_clipboard
            if on_secret_clipboard is not None:
                kwargs["on_secret_clipboard"] = on_secret_clipboard
            if prior_evidence_store:
                kwargs["prior_evidence_store"] = prior_evidence_store
            if on_evidence_store is not None:
                kwargs["on_evidence_store"] = on_evidence_store
            if user_attachments:
                kwargs["user_attachments"] = user_attachments
            if user_attachment_paths:
                kwargs["user_attachment_paths"] = user_attachment_paths
            return self.agent.process_query(
                route.query, team=route.team, **kwargs
            ).to_dict()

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

    def _build_playground_style_query(
        self,
        question: str,
        visible_messages: list[dict[str, Any]],
        bot_id: str | None,
        nested_context: str = "",
        user_names: dict[str, str] | None = None,
        invoker_user_id: str | None = None,
    ) -> str:
        """Build the exact Playground prompt format (compacted thread history + UTC Current time)."""
        history = visible_messages[-MAX_THREAD_MESSAGES:]
        transcript: list[str] = []
        notes: dict[int, dict[str, Any]] = {}
        characters = len(question)
        prior_human_uids: list[str] = []
        for m in history:
            if (
                isinstance(m, dict)
                and not m.get("bot_id")
                and not m.get("bot_profile")
                and not (bot_id and m.get("user") == bot_id)
                and m.get("user")
            ):
                uid = str(m.get("user") or "").strip()
                if uid and uid not in prior_human_uids:
                    prior_human_uids.append(uid)

        all_human_uids = set(prior_human_uids)
        clean_invoker = str(invoker_user_id or "").strip()
        if clean_invoker and not (bot_id and clean_invoker == bot_id):
            all_human_uids.add(clean_invoker)
        multi_human = len(all_human_uids) > 1

        def _display_handle(uid: str, fallback_username: str = "") -> str:
            name = (user_names or {}).get(uid) or fallback_username or uid
            return f"@{name.lstrip('@')}" if name else ""

        for message in history:
            content = str(message.get("text") or "").strip()
            if not content:
                continue
            is_bot = bool(
                message.get("bot_id")
                or message.get("bot_profile")
                or (bot_id and message.get("user") == bot_id)
            )
            role = "assistant" if is_bot else "user"
            if not is_bot and multi_human:
                uid = str(message.get("user") or "").strip()
                speaker = _display_handle(uid, str(message.get("username") or ""))
                if speaker:
                    content = f"{speaker}: {content}"
            if characters + len(content) > MAX_THREAD_CHARACTERS:
                break
            idx = len(transcript)
            characters += len(content)
            transcript.append(f"[{role}]: {content}")
            if is_bot and message.get("_investigation_context") is not None:
                try:
                    notes[idx] = validated_note(message["_investigation_context"])
                except Exception:
                    logger.debug(
                        "[slack] skipping invalid investigation_context note at index=%d",
                        idx,
                        exc_info=True,
                    )

        effective_question = question
        if nested_context:
            effective_question = f"{question}\n\n{nested_context}"

        if multi_human and prior_human_uids and clean_invoker:
            starter_uid = prior_human_uids[0]
            if starter_uid != clean_invoker:
                starter_handle = _display_handle(starter_uid)
                invoker_handle = _display_handle(clean_invoker)
                other_requesters = [
                    _display_handle(uid)
                    for uid in prior_human_uids
                    if uid != clean_invoker
                ]
                requesters_label = (
                    ", ".join(h for h in other_requesters if h) or starter_handle
                )
                participant_note = (
                    f"[Slack thread participants: started by {starter_handle}; "
                    f"prior thread requester(s): {requesters_label}; "
                    f"bot invoked by {invoker_handle}. "
                    f"Address or tag the relevant requester(s) who raised the issue rather than thanking {invoker_handle}, "
                    f"unless {invoker_handle} is the one who needs to take action.]"
                )
                effective_question = f"{participant_note}\n\n{effective_question}"

        if transcript:
            effective_question = build_playground_thread_query(
                effective_question, transcript, notes
            )

        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        return (
            f"Current time: {now}. Use this as the reference for relative time calculations, not as a historical cutoff. "
            f"Live reads made during this investigation are current evidence.\n\n{effective_question}"
        )

    async def _prepare_agent_query(
        self,
        query: str,
        thread_history: list[dict],
        current_ts: str,
        *,
        bot_id: str | None = None,
        nested_context: str = "",
        user_names: dict[str, str] | None = None,
        invoker_user_id: str | None = None,
    ) -> str:
        visible = (
            self._visible_thread_messages(thread_history, current_ts, bot_id)
            if thread_history
            else []
        )
        return self._build_playground_style_query(
            query,
            visible,
            bot_id,
            nested_context=nested_context,
            user_names=user_names,
            invoker_user_id=invoker_user_id,
        )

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
        team: str = "core",
        user_attachments: list[dict[str, Any]] | None = None,
        user_attachment_paths: list[dict[str, Any]] | None = None,
        blocks: list[dict[str, Any]] | None = None,
        attachments: list[dict[str, Any]] | None = None,
    ) -> None:
        create_token_tracker()
        bot_id = await self._get_bot_user_id()
        raw_thread_history = await self._load_query_context(
            channel_id, thread_ts, is_thread_reply
        )

        raw_texts = [
            query,
            *(
                str(m.get("text") or "")
                for m in raw_thread_history
                if isinstance(m, dict)
            ),
        ]
        mentioned_ids = self._collect_mentioned_user_ids(raw_texts)
        if user_id:
            mentioned_ids.add(user_id)
        for m in raw_thread_history:
            if isinstance(m, dict) and m.get("user"):
                mentioned_ids.add(str(m["user"]))
        user_names = await self._resolve_user_display_names(mentioned_ids, bot_id)

        current_msg_payload: dict[str, Any] = {
            "text": query,
            "blocks": blocks,
            "attachments": attachments,
        }
        clean_question = normalize_slack_message_text(
            current_msg_payload, bot_user_id=bot_id, user_names=user_names
        )
        if not clean_question:
            clean_question = query.strip()

        thread_history = self._normalize_thread_messages(
            raw_thread_history, bot_id, user_names=user_names
        )
        visible_messages = (
            self._visible_thread_messages(thread_history, current_ts, bot_id)
            if thread_history
            else []
        )

        # Follow Slack message/thread permalinks strictly one level deep.
        (
            nested_context,
            nested_user_statements,
            nested_messages,
        ) = await self._resolve_nested_threads(
            texts=[
                clean_question,
                *(str(m.get("text") or "") for m in visible_messages),
            ],
            root_channel_id=channel_id,
            root_thread_ts=thread_ts,
            bot_id=bot_id,
        )

        # Match Playground's learning_user_statements anchors + nested thread user inputs.
        prior_user_texts = [
            str(m.get("text") or "").strip()
            for m in visible_messages
            if not m.get("bot_id")
            and not m.get("bot_profile")
            and not (bot_id and m.get("user") == bot_id)
            and str(m.get("text") or "").strip()
        ]
        user_statements: list[str] = prior_user_texts[:1]
        if len(prior_user_texts) > 1 and prior_user_texts[-1] != prior_user_texts[0]:
            user_statements.append(prior_user_texts[-1])
        for stmt in nested_user_statements:
            if stmt and stmt not in user_statements:
                user_statements.append(stmt)
        user_statements.append(clean_question)

        all_context_messages = [*visible_messages, *nested_messages]
        (
            resolved_attachments,
            resolved_attachment_paths,
            downloaded_file_ids,
            temp_har_paths,
            skipped_media_notes,
        ) = await self._prepare_slack_attachments(
            context_messages=all_context_messages,
            files=files,
            user_id=user_id,
            bot_id=bot_id,
            caller_attachments=user_attachments,
            caller_attachment_paths=user_attachment_paths,
        )

        try:
            question_with_attachments = clean_question + _thread_attachment_context(
                all_context_messages,
                files,
                user_id,
                bot_id,
                handled_file_ids=downloaded_file_ids,
                extra_skipped_notes=skipped_media_notes,
            )

            if show_context_status:
                context_tokens = self._estimate_thread_context_tokens(
                    question_with_attachments, all_context_messages, current_ts, bot_id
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
                    query=question_with_attachments,
                    text=text,
                    result=result,
                )
                return

            user_email = await self._resolve_user_email(user_id)
            prepared_query = await self._prepare_agent_query(
                question_with_attachments,
                thread_history,
                current_ts,
                bot_id=bot_id,
                nested_context=nested_context,
                user_names=user_names,
                invoker_user_id=user_id,
            )

            # Persist secret clipboard & KV evidence across Slack thread turns just like Playground.
            conversation_id = _slack_conversation_id(channel_id, thread_ts)
            session_factory = getattr(self.services, "session_factory", None)
            if (
                session_factory is not None
                and id(session_factory) not in _MIGRATED_FACTORIES
            ):
                _ensure_secret_clipboard_column(session_factory)
                _MIGRATED_FACTORIES.add(id(session_factory))

            prior_clipboard = await asyncio.to_thread(
                _load_secret_clipboard,
                session_factory,
                conversation_id,
                _SLACK_CLIPBOARD_FALLBACK,
                _SLACK_CLIPBOARD_LOCK,
            )
            prior_evidence = await asyncio.to_thread(
                _load_evidence_store,
                session_factory,
                conversation_id,
                _SLACK_EVIDENCE_FALLBACK,
                _SLACK_EVIDENCE_LOCK,
            )
            updated_clipboard: dict[str, str | None] = {"blob": None}
            updated_evidence: dict[str, str | None] = {"blob": None}

            try:
                prior_findings = thread_shared_findings(all_context_messages)
                if not prior_findings and is_thread_reply:
                    try:
                        saved_msgs = await asyncio.to_thread(
                            self._playground_conversations().load, conversation_id
                        )
                        if isinstance(saved_msgs, list) and saved_msgs:
                            prior_findings = thread_shared_findings(saved_msgs)
                    except Exception:
                        logger.debug(
                            "[slack] could not hydrate prior_findings from saved conversation_id=%s",
                            conversation_id,
                            exc_info=True,
                        )
                result = await self._run_agent_query(
                    prepared_query,
                    user_statements=user_statements,
                    prior_findings=prior_findings,
                    team=team,
                    conversation_id=conversation_id,
                    prior_secret_clipboard=prior_clipboard,
                    on_secret_clipboard=lambda blob: updated_clipboard.__setitem__(
                        "blob", blob
                    ),
                    prior_evidence_store=prior_evidence,
                    on_evidence_store=lambda blob: updated_evidence.__setitem__(
                        "blob", blob
                    ),
                    user_attachments=resolved_attachments,
                    user_attachment_paths=resolved_attachment_paths,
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
                    query=prepared_query,
                    text=_AGENT_ERROR_TEXT,
                    result={
                        "response": "agent_exception",
                        "tool_calls": [],
                        "trace": [],
                    },
                    user_email=user_email,
                )
                return

            if updated_clipboard["blob"]:
                await asyncio.to_thread(
                    _save_secret_clipboard,
                    session_factory,
                    conversation_id,
                    updated_clipboard["blob"],
                    _SLACK_CLIPBOARD_FALLBACK,
                    _SLACK_CLIPBOARD_LOCK,
                    _SLACK_CONVERSATION_TTL_SECONDS,
                )
            if updated_evidence["blob"]:
                await asyncio.to_thread(
                    _save_evidence_store,
                    session_factory,
                    conversation_id,
                    updated_evidence["blob"],
                    _SLACK_EVIDENCE_FALLBACK,
                    _SLACK_EVIDENCE_LOCK,
                    _SLACK_CONVERSATION_TTL_SECONDS,
                )

            if result.get("error"):
                await self._reply_failure(
                    channel_id=channel_id,
                    thread_ts=thread_ts,
                    user_id=user_id,
                    query=prepared_query,
                    text=_AGENT_ERROR_TEXT,
                    result=result,
                    user_email=user_email,
                )
                return

            attachment_names = [
                *(item["filename"] for item in resolved_attachments),
                *(item["filename"] for item in resolved_attachment_paths),
            ]
            if self._needs_clarification(result):
                await self._post_clarification_prompt(
                    channel_id=channel_id,
                    thread_ts=thread_ts,
                    user_id=user_id,
                    query=prepared_query,
                    result=result,
                    user_email=user_email,
                    conversation_id=conversation_id,
                    user_question=clean_question,
                    attachment_names=attachment_names,
                    visible_messages=visible_messages,
                    bot_id=bot_id,
                    user_names=user_names,
                    team=team,
                )
                return

            await self._post_agent_success(
                channel_id=channel_id,
                thread_ts=thread_ts,
                user_id=user_id,
                query=prepared_query,
                result=result,
                user_email=user_email,
                conversation_id=conversation_id,
                user_question=clean_question,
                attachment_names=attachment_names,
                visible_messages=visible_messages,
                bot_id=bot_id,
                user_names=user_names,
                team=team,
            )
        finally:
            for temp_path in temp_har_paths:
                try:
                    os.unlink(temp_path)
                except OSError:
                    pass

    async def _post_clarification_prompt(
        self,
        *,
        channel_id: str,
        thread_ts: str,
        user_id: str,
        query: str,
        result: dict,
        user_email: str | None,
        conversation_id: str | None = None,
        user_question: str | None = None,
        attachment_names: list[str] | None = None,
        visible_messages: list[dict[str, Any]] | None = None,
        bot_id: str | None = None,
        user_names: dict[str, str] | None = None,
        team: str = "core",
    ) -> None:
        merged_user_names = {
            **(getattr(self, "_user_display_names_cache", None) or {}),
            **(user_names or {}),
        }
        text = restore_slack_user_mentions(
            self._format_response(result).strip(), merged_user_names
        )
        resolved_bot_id = bot_id or await self._get_bot_user_id()
        mention = (
            f"<@{resolved_bot_id}>" if resolved_bot_id else "the on-call framework"
        )
        text = (
            f"{text}\n\nReply in this thread with those details and tag {mention} "
            "so I can continue."
        )
        posted_ts = await self._reply_in_thread(
            channel_id=channel_id,
            thread_ts=thread_ts,
            text=text,
            user_id=user_id,
        )
        self._remember_thread_note(channel_id, thread_ts, posted_ts, result)
        query_id = await self._record_audit_and_tokens(
            query=query,
            result=result,
            user_email=user_email,
        )
        await self._save_playground_conversation(
            conversation_id=conversation_id
            or _slack_conversation_id(channel_id, thread_ts),
            user_question=user_question or query,
            result=result,
            query_id=query_id,
            attachment_names=attachment_names,
            visible_messages=visible_messages,
            bot_id=resolved_bot_id,
            user_names=user_names,
            team=team,
        )
        logger.debug(
            "[slack] clarification request posted channel=%s thread=%s",
            channel_id,
            thread_ts,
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
        target_channel = channel_id or pending["channel_id"]
        reply_user_id = pending["user_id"] or user_id
        user_email = pending.get("user_email") or await self._resolve_user_email(
            reply_user_id
        )

        create_token_tracker()
        conversation_id = _slack_conversation_id(target_channel, thread_ts)
        session_factory = getattr(self.services, "session_factory", None)
        prior_clipboard = await asyncio.to_thread(
            _load_secret_clipboard,
            session_factory,
            conversation_id,
            _SLACK_CLIPBOARD_FALLBACK,
            _SLACK_CLIPBOARD_LOCK,
        )
        prior_evidence = await asyncio.to_thread(
            _load_evidence_store,
            session_factory,
            conversation_id,
            _SLACK_EVIDENCE_FALLBACK,
            _SLACK_EVIDENCE_LOCK,
        )
        updated_clipboard: dict[str, str | None] = {"blob": None}
        updated_evidence: dict[str, str | None] = {"blob": None}

        try:
            result = await self._run_agent_query(
                query,
                team=str(pending.get("team") or "core"),
                conversation_id=conversation_id,
                prior_secret_clipboard=prior_clipboard,
                on_secret_clipboard=lambda blob: updated_clipboard.__setitem__(
                    "blob", blob
                ),
                prior_evidence_store=prior_evidence,
                on_evidence_store=lambda blob: updated_evidence.__setitem__(
                    "blob", blob
                ),
            )
        except Exception:
            logger.exception(
                "[slack] clarification follow-up failed id=%s agent_role=%s",
                clarification_id,
                agent_role,
            )
            await self._reply_failure(
                channel_id=target_channel,
                thread_ts=thread_ts,
                user_id=reply_user_id,
                query=query,
                text=_AGENT_ERROR_TEXT,
                result={"response": "agent_exception", "tool_calls": [], "trace": []},
                user_email=user_email,
            )
            return

        if updated_clipboard["blob"]:
            await asyncio.to_thread(
                _save_secret_clipboard,
                session_factory,
                conversation_id,
                updated_clipboard["blob"],
                _SLACK_CLIPBOARD_FALLBACK,
                _SLACK_CLIPBOARD_LOCK,
                _SLACK_CONVERSATION_TTL_SECONDS,
            )
        if updated_evidence["blob"]:
            await asyncio.to_thread(
                _save_evidence_store,
                session_factory,
                conversation_id,
                updated_evidence["blob"],
                _SLACK_EVIDENCE_FALLBACK,
                _SLACK_EVIDENCE_LOCK,
                _SLACK_CONVERSATION_TTL_SECONDS,
            )

        if result.get("error"):
            await self._reply_failure(
                channel_id=target_channel,
                thread_ts=thread_ts,
                user_id=reply_user_id,
                query=query,
                text=_AGENT_ERROR_TEXT,
                result=result,
                user_email=user_email,
            )
            return

        await self._post_agent_success(
            channel_id=target_channel,
            thread_ts=thread_ts,
            user_id=reply_user_id,
            query=query,
            result=result,
            user_email=user_email,
            conversation_id=conversation_id,
            user_question=query,
            team=str(pending.get("team") or "core"),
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
        conversation_id: str | None = None,
        user_question: str | None = None,
        attachment_names: list[str] | None = None,
        visible_messages: list[dict[str, Any]] | None = None,
        bot_id: str | None = None,
        user_names: dict[str, str] | None = None,
        team: str = "core",
    ) -> None:
        query_id = await self._record_audit_and_tokens(
            query=query,
            result=result,
            user_email=user_email,
        )
        await self._save_playground_conversation(
            conversation_id=conversation_id
            or _slack_conversation_id(channel_id, thread_ts),
            user_question=user_question or query,
            result=result,
            query_id=query_id,
            attachment_names=attachment_names,
            visible_messages=visible_messages,
            bot_id=bot_id,
            user_names=user_names,
            team=team,
        )
        merged_user_names = {
            **(getattr(self, "_user_display_names_cache", None) or {}),
            **(user_names or {}),
        }
        response_text = restore_slack_user_mentions(
            self._format_response(result), merged_user_names
        )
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
