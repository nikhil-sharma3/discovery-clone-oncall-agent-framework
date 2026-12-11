"""Fixed-origin GET-only Actions reads; never forwards PATs to log storage."""

import json
import re
from collections import deque
from urllib.parse import urlsplit

import requests

from src.integrations.repository_cache import APPROVED_REPOSITORIES
from src.integrations.repository_diagnostics import repository_diagnostic
from src.settings import setting

_MAX_BYTES = 512 * 1024
_RUN_FIELDS = (
    "id",
    "name",
    "path",
    "html_url",
    "head_sha",
    "head_branch",
    "status",
    "conclusion",
    "event",
    "run_attempt",
    "created_at",
    "updated_at",
    "workflow_id",
)
_JOB_FIELDS = (
    "id",
    "run_id",
    "name",
    "html_url",
    "head_sha",
    "status",
    "conclusion",
    "started_at",
    "completed_at",
)


def _projection(data, fields):
    return {key: data[key] for key in fields if key in data}


def _endpoint(base, operation, run_id, job_id, page, branch, status):
    params = {"per_page": 10, "page": page}
    if operation == "runs":
        path = base + "/runs"
        params.update(
            {
                key: value
                for key, value in {"branch": branch, "status": status}.items()
                if value
            }
        )
    elif operation in {"run", "jobs"} and run_id and run_id > 0:
        path = base + f"/runs/{run_id}" + ("/jobs" if operation == "jobs" else "")
    elif operation in {"job", "logs"} and job_id and job_id > 0:
        path = base + f"/jobs/{job_id}" + ("/logs" if operation == "logs" else "")
    else:
        raise ValueError(
            "Use runs, run/jobs with run_id, or job/logs with job_id; writes are not supported"
        )
    return path, params if operation in {"runs", "jobs"} else None


def _log_excerpt(text, pattern, offset, limit):
    lines = text.splitlines()
    if pattern:
        hits = [
            i for i, line in enumerate(lines) if pattern.casefold() in line.casefold()
        ]
    elif offset is not None:
        hits = []
    else:
        hits = [
            i
            for i, line in enumerate(lines)
            if re.search(
                r"##\[error\]|\berror:|\bfatal:|permission denied|no space left|FAILED",
                line,
                re.I,
            )
        ]
    if hits:
        indices = sorted(
            {j for i in hits[:6] for j in range(max(0, i - 5), min(len(lines), i + 12))}
        )
    elif pattern:
        indices = []
    elif offset is not None:
        indices = list(range(offset, min(len(lines), offset + limit)))
    else:
        indices = list(range(max(0, len(lines) - limit), len(lines)))
    selected = indices[:limit]
    return {
        "window_lines": len(lines),
        "matched": bool(hits),
        "next_offset": selected[-1] + 1
        if selected and selected[-1] + 1 < len(lines)
        else None,
        "content": "\n".join(f"{i + 1}: {lines[i][:1500]}" for i in selected)[:16000],
    }


def _metadata(data, operation, page, headers):
    if operation == "run":
        return _projection(data, _RUN_FIELDS)
    if operation == "job":
        return {
            **_projection(data, _JOB_FIELDS),
            "steps": [
                _projection(step, ("number", "name", "status", "conclusion"))
                for step in data.get("steps", [])
            ],
        }
    key, fields = (
        ("workflow_runs", _RUN_FIELDS) if operation == "runs" else ("jobs", _JOB_FIELDS)
    )
    return {
        "total_count": data.get("total_count"),
        "page": page,
        "has_next_page": 'rel="next"' in headers.get("Link", ""),
        key: [_projection(item, fields) for item in data.get(key, [])],
    }


class GitHubActionsReadClient:
    def __init__(self, token):
        self._token = token

    def _get(
        self,
        path,
        *,
        params=None,
        byte_range=None,
        accept="application/vnd.github+json",
    ):
        headers = {
            "Accept": accept,
            "Authorization": f"Bearer {self._token}",
            "X-GitHub-Api-Version": "2026-03-10",
        }
        if byte_range:
            headers["Range"] = byte_range
        return requests.get(
            "https://api.github.com" + path,
            headers=headers,
            params=params,
            timeout=30,
            allow_redirects=False,
            stream=True,
            verify=setting("REQUESTS_CA_BUNDLE") or True,
        )

    @staticmethod
    def _body(response, *, tail=False, start=0):
        chunks, kept, total = deque(), 0, 0
        ceiling = 32 * 1024 * 1024 if tail or start else _MAX_BYTES + 16384
        incomplete = False
        for chunk in response.iter_content(16384):
            chunk_start = total
            total += len(chunk)
            if not tail:
                chunk = chunk[max(0, start - chunk_start) :]
            chunks.append(chunk)
            kept += len(chunk)
            if tail:
                while chunks and kept - len(chunks[0]) >= _MAX_BYTES:
                    kept -= len(chunks.popleft())
            elif kept > _MAX_BYTES:
                break
            if total >= ceiling:
                incomplete = True
                break
        raw = b"".join(chunks)
        return (
            (raw[-_MAX_BYTES:] if tail else raw[:_MAX_BYTES]),
            total > _MAX_BYTES,
            incomplete,
        )

    def read(
        self,
        repo,
        operation,
        run_id=None,
        job_id=None,
        page=1,
        branch="",
        status="",
        offset=None,
        limit=120,
        pattern="",
        log_start_byte=None,
    ):
        if repo not in {*APPROVED_REPOSITORIES, "core-oncall-agent-framework"}:
            raise ValueError("Use an approved Hotstar repository name")
        if not self._token:
            raise ValueError("GITHUB_PAT is not configured")
        base = f"/repos/hotstar/{repo}/actions"
        path, params = _endpoint(base, operation, run_id, job_id, page, branch, status)
        byte_range = (
            (
                f"bytes={log_start_byte}-{log_start_byte + _MAX_BYTES - 1}"
                if log_start_byte is not None
                else f"bytes=-{_MAX_BYTES}"
            )
            if operation == "logs"
            else None
        )
        response = self._get(
            path,
            params=params if operation in {"runs", "jobs"} else None,
            byte_range=byte_range,
        )
        try:
            if operation == "logs" and response.status_code == 302:
                location = response.headers.get("Location", "")
                parsed = urlsplit(location)
                if (
                    parsed.scheme != "https"
                    or parsed.username
                    or parsed.password
                    or parsed.port not in (None, 443)
                    or not parsed.hostname
                    or not parsed.hostname.endswith(
                        (".blob.core.windows.net", ".actions.githubusercontent.com")
                    )
                ):
                    raise ValueError(
                        "GitHub returned an unsupported log-download host; no credentials were forwarded"
                    )
                response.close()
                response = requests.get(
                    location,
                    headers={"Range": byte_range},
                    timeout=30,
                    stream=True,
                    allow_redirects=False,
                    verify=setting("REQUESTS_CA_BUNDLE") or True,
                )
            if response.status_code not in (200, 206):
                raise ValueError(
                    f"GitHub Actions HTTP {response.status_code} for {repo} {operation}. "
                    "Check PAT access, repository/run identity, log retention or rate limits."
                )
            range_ignored = operation == "logs" and response.status_code == 200
            raw, truncated, incomplete = self._body(
                response,
                tail=range_ignored and log_start_byte is None,
                start=log_start_byte or 0 if range_ignored else 0,
            )
            if operation == "logs":
                text = repository_diagnostic(
                    raw.decode("utf-8", errors="replace"),
                    self._token,
                    max_chars=_MAX_BYTES,
                )
                return {
                    "repo": repo,
                    "job_id": job_id,
                    "url": f"https://github.com/hotstar/{repo}/actions/runs/{run_id}/job/{job_id}"
                    if run_id
                    else f"https://api.github.com/repos/hotstar/{repo}/actions/jobs/{job_id}/logs",
                    "byte_range": response.headers.get(
                        "Content-Range",
                        "Bounded streamed tail"
                        if log_start_byte is None
                        else f"Streamed window from byte {log_start_byte}",
                    ),
                    "transfer_limit_reached": incomplete,
                    "capture_truncated": truncated,
                    "scope": "Bounded byte window; line numbers are relative to this window, not the whole log",
                    **_log_excerpt(text, pattern, offset, limit),
                }
            if truncated:
                raise ValueError(
                    "Actions metadata exceeded 512 KiB; narrow the requested page"
                )
            return _metadata(json.loads(raw), operation, page, response.headers)
        finally:
            response.close()
