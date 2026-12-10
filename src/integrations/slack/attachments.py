"""Fetch Slack-hosted message attachments into request-scoped local files."""

from __future__ import annotations

import logging
import os
import re
import tempfile
from pathlib import Path
from urllib.parse import unquote, urlsplit

import requests

logger = logging.getLogger(__name__)

MAX_FILE_BYTES = 500 * 1024 * 1024
MAX_TOTAL_BYTES = 500 * 1024 * 1024
_CHUNK_BYTES = 1024 * 1024
_SLACK_FILE_HOSTS = {"files.slack.com"}
_SAFE_NAME = re.compile(r"[^A-Za-z0-9._-]+")


def user_file_records(
    thread_history: list[dict],
    files: list[dict] | None,
    user_id: str,
    bot_id: str | None,
) -> list[dict]:
    """Collect unique files shared by users in this Slack thread."""
    records: dict[str, dict] = {}
    messages = [*thread_history, {"files": files or [], "user": user_id}]
    for message in messages:
        if message.get("bot_id") or (bot_id and message.get("user") == bot_id):
            continue
        for item in message.get("files", []) or []:
            if not isinstance(item, dict):
                continue
            file_id = str(item.get("id") or item.get("file_id") or "").strip()
            if not file_id:
                continue
            records[file_id] = {
                "id": file_id,
                "filename": str(item.get("name") or item.get("title") or file_id),
                "size": item.get("size"),
                "mimetype": str(item.get("mimetype") or ""),
            }
    return list(records.values())


def download_user_files(
    webclient,
    bot_token: str,
    records: list[dict],
    *,
    verify: str | bool = True,
) -> tuple[tempfile.TemporaryDirectory, list[dict], list[dict]]:
    """Download hosted Slack files with strict size and destination checks.

    Returns a temporary-directory owner, local file descriptors, and per-file
    failures. Slack remote files are deliberately not fetched.
    """
    temporary = tempfile.TemporaryDirectory(prefix="slack-attachments-")
    destination = Path(temporary.name)
    available: list[dict] = []
    failures: list[dict] = []
    total_bytes = 0

    for record in records:
        downloaded, failure = _download_one_user_file(
            webclient,
            bot_token,
            record,
            destination,
            len(available),
            total_bytes,
            verify,
        )
        if failure:
            failures.append(failure)
        if downloaded:
            available.append(downloaded)
            total_bytes += downloaded["size"]

    return temporary, available, failures


def _download_one_user_file(
    webclient,
    bot_token: str,
    record: dict,
    destination: Path,
    file_index: int,
    total_bytes: int,
    verify: str | bool,
) -> tuple[dict | None, dict | None]:
    filename = _safe_filename(record.get("filename"), record["id"])
    target = destination / f"{file_index:03d}-{filename}"
    try:
        item = _download_user_file(
            webclient, bot_token, record, filename, target, total_bytes, verify
        )
        return item, None
    except AttachmentReadError as exc:
        reason = str(exc)
    except Exception as exc:
        reason = _slack_error_reason(exc)
        logger.info(
            "[slack] attachment download failed file_id=%s error=%s",
            record["id"],
            type(exc).__name__,
        )
    _remove_partial_file(target)
    return None, {"filename": filename, "reason": reason}


def _download_user_file(
    webclient,
    bot_token: str,
    record: dict,
    filename: str,
    target: Path,
    total_bytes: int,
    verify: str | bool,
) -> dict:
    metadata = _attachment_metadata(webclient, record)
    declared_size = _declared_size(metadata, record)
    _check_size_limits(declared_size, total_bytes)
    download_url = _trusted_download_url(metadata)
    downloaded = _stream_download(download_url, bot_token, target, total_bytes, verify)
    if declared_size and downloaded != declared_size:
        raise AttachmentReadError("downloaded size did not match Slack metadata")
    return {
        "filename": _safe_filename(metadata.get("name") or filename, record["id"]),
        "path": str(target),
        "mime_type": str(metadata.get("mimetype") or record.get("mimetype") or ""),
        "size": downloaded,
    }


def _attachment_metadata(webclient, record: dict) -> dict:
    response = webclient.files_info(file=record["id"])
    metadata = response.get("file") if isinstance(response, dict) else None
    if not isinstance(metadata, dict) or metadata.get("id") != record["id"]:
        raise AttachmentReadError("Slack returned no matching file metadata")
    if metadata.get("is_external") or metadata.get("mode") == "external":
        raise AttachmentReadError("external Slack files are not fetched")
    return metadata


def _declared_size(metadata: dict, record: dict) -> int | None:
    size = metadata.get("size")
    if not isinstance(size, int) or size < 0:
        size = record.get("size")
    return size if isinstance(size, int) and size >= 0 else None


def _check_size_limits(size: int | None, total_bytes: int) -> None:
    if size is not None and size > MAX_FILE_BYTES:
        raise AttachmentReadError("file exceeds the 500 MiB per-file limit")
    if size is not None and total_bytes + size > MAX_TOTAL_BYTES:
        raise AttachmentReadError("files exceed the 500 MiB per-request limit")


def _trusted_download_url(metadata: dict) -> str:
    url = metadata.get("url_private_download") or metadata.get("url_private")
    parsed = urlsplit(str(url or ""))
    if (
        parsed.scheme != "https"
        or parsed.hostname not in _SLACK_FILE_HOSTS
        or parsed.username
        or parsed.password
    ):
        raise AttachmentReadError("file has no trusted Slack download URL")
    return str(url)


def _stream_download(
    download_url: str,
    bot_token: str,
    target: Path,
    total_bytes: int,
    verify: str | bool,
) -> int:
    downloaded = 0
    with requests.get(
        download_url,
        headers={"Authorization": f"Bearer {bot_token}"},
        stream=True,
        timeout=(10, 120),
        verify=verify,
        allow_redirects=False,
    ) as response:
        response.raise_for_status()
        _check_advertised_size(response.headers.get("Content-Length"), total_bytes)
        with target.open("wb") as output:
            for chunk in response.iter_content(chunk_size=_CHUNK_BYTES):
                if not chunk:
                    continue
                downloaded += len(chunk)
                _check_size_limits(downloaded, total_bytes)
                output.write(chunk)
    return downloaded


def _check_advertised_size(content_length: str | None, total_bytes: int) -> None:
    if content_length and content_length.isdecimal():
        _check_size_limits(int(content_length), total_bytes)


def _slack_error_reason(error: Exception) -> str:
    response = getattr(error, "response", None)
    data = getattr(response, "data", {}) or {}
    return str(data.get("error") or "Slack file download failed")


def _remove_partial_file(target: Path) -> None:
    if target.exists():
        target.unlink()


class AttachmentReadError(Exception):
    """A safe, user-displayable attachment-read failure."""


def _safe_filename(value, fallback: str) -> str:
    name = unquote(os.path.basename(str(value or fallback))).strip()
    name = _SAFE_NAME.sub("_", name).strip("._")[:120]
    return name or "slack-attachment.bin"
