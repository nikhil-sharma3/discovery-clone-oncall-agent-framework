"""Scoped GET-only GitHub REST evidence; complete bodies stay request-local."""

import base64
import json
import re
import threading
from urllib.parse import quote

from src.integrations.github_actions_read_client import GitHubActionsReadClient
from src.integrations.read_only_mcp_client import _validate_scope
from src.integrations.repository_cache import APPROVED_REPOSITORIES
from src.integrations.repository_diagnostics import repository_diagnostic
from src.llm.run_context import current_request_context

_ALLOWED = {*APPROVED_REPOSITORIES, "core-oncall-agent-framework"}


def _key(value):
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,200}", value) or value in {".", ".."}:
        raise ValueError("Use an exact GitHub owner/repository key")
    return value


def pat_repo_denied(owner, repo):
    run = current_request_context.get(None)
    return bool(
        run and (owner, repo) in run.request_state.get("_github_denied_repos", set())
    )


class GitHubReadClient(GitHubActionsReadClient):
    def _check_repo_visibility(self, path):
        match = re.fullmatch(r"(/repos/([^/]+)/([^/]+))/.+", path)
        run = current_request_context.get(None)
        if not match or not run:
            return
        base, owner, repo = match.groups()
        key = owner, repo
        state = run.request_state
        lock = state.setdefault("_github_visibility_locks", {}).setdefault(
            key, threading.Lock()
        )
        with lock:
            checked = state.setdefault("_github_visibility_checked", set())
            if key in checked:
                return
            with self._get(base) as probe:
                if probe.status_code in {403, 404}:
                    state.setdefault("_github_denied_repos", set()).add(key)
                if probe.status_code in {200, 403, 404}:
                    checked.add(key)

    def request(self, path, params=None, *, accept="application/vnd.github+json"):
        repository = re.match(r"/repos/([^/]+)/([^/]+)(?:/|$)", path)
        if repository and pat_repo_denied(*repository.groups()):
            raise ValueError(
                "GitHub PAT repository read already denied in this investigation"
            )
        response = self._get(path, params=params, accept=accept)
        try:
            if response.status_code != 200:
                if response.status_code in {403, 404}:
                    self._check_repo_visibility(path)
                message = ""
                for chunk in response.iter_content(2048):
                    try:
                        message = str(json.loads(chunk[:4096]).get("message", ""))
                    except (ValueError, AttributeError):
                        pass
                    break
                detail = repository_diagnostic(message, self._token)
                raise ValueError(
                    f"GitHub PAT GET HTTP {response.status_code}: "
                    f"{detail or 'check resource identity, PAT access or rate limits'}"
                )
            parts, size = [], 0
            for part in response.iter_content(16384):
                size += len(part)
                if size > 4 * 1024 * 1024:
                    raise ValueError(
                        "GitHub response exceeds the bounded 4 MiB transfer; narrow the resource/page"
                    )
                parts.append(part)
            return b"".join(parts), 'rel="next"' in response.headers.get("Link", "")
        finally:
            response.close()

    def repository(self, operation, args):
        if not self._token:
            raise ValueError("GITHUB_PAT is not configured")
        error = _validate_scope("github", operation, args, _ALLOWED)
        if error:
            raise ValueError(error)
        owner, repo = _key(args.get("owner", "hotstar")), _key(args.get("repo", ""))
        base = f"/repos/{owner}/{repo}"
        if operation == "get_file_contents":
            path = args.get("path", "")
            if (
                path.startswith("/")
                or "\\" in path
                or any(part in {".", ".."} for part in path.split("/"))
            ):
                raise ValueError("Use a safe repository-relative file path")
            ref = args.get("sha") or args.get("ref")
            params = {"ref": ref} if ref and ref != "HEAD" else None
            raw, _ = self.request(base + "/contents/" + quote(path, safe="/"), params)
            data = json.loads(raw)
            if isinstance(data, dict) and data.get("type") == "file":
                if data.get("encoding") == "none":
                    body, _ = self.request(
                        base + "/contents/" + quote(path, safe="/"),
                        params,
                        accept="application/vnd.github.raw+json",
                    )
                else:
                    body = base64.b64decode(data.get("content", ""))
                if len(body) > 2_000_000 or b"\x00" in body:
                    raise ValueError(
                        "File is binary or exceeds the 2 MB code evidence bound"
                    )
                return (
                    f"successfully downloaded text file (SHA: {data.get('sha', '')})\n"
                    + body.decode("utf-8")
                )
            return json.dumps(data)
        raise ValueError("Unsupported repository operation")

    def search(self, args):
        error = _validate_scope("github", "search_code", args, _ALLOWED)
        if error:
            raise ValueError(error)
        raw, more = self.request(
            "/search/code",
            {
                "q": args["query"],
                "per_page": min(20, args.get("perPage") or 5),
                "page": args.get("page", 1),
            },
        )
        data = json.loads(raw)
        return json.dumps(
            {
                "total_count": data.get("total_count"),
                "has_next_page": more,
                "incomplete_results": data.get("incomplete_results", False),
                "items": [
                    {
                        key: item[key]
                        for key in ("name", "path", "sha", "html_url")
                        if key in item
                    }
                    for item in data.get("items", [])
                ],
            }
        )

    def compare(self, repo: str, base_ref: str, head_ref: str, path: str = "") -> str:
        if not self._token:
            raise ValueError("GITHUB_PAT is not configured")
        _key(repo)
        if repo not in _ALLOWED:
            raise ValueError(
                "Use an approved Hotstar repository for GitHub compare reads"
            )
        for ref in (base_ref, head_ref):
            if (
                not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_./-]{0,199}", ref)
                or ".." in ref
            ):
                raise ValueError("Use a commit SHA, branch, or tag for compare refs")
        spec = f"{quote(base_ref, safe='')}...{quote(head_ref, safe='')}"
        raw, _ = self.request(f"/repos/hotstar/{repo}/compare/{spec}")
        data = json.loads(raw)
        base_sha = (data.get("base_commit") or {}).get("sha") or base_ref
        merge_base_sha = (data.get("merge_base_commit") or {}).get("sha")
        commits = data.get("commits") or []
        total_commits = data.get("total_commits", len(commits))
        if data.get("status") == "identical":
            head_sha = base_sha
        elif commits and len(commits) == total_commits:
            head_sha = commits[-1].get("sha") or head_ref
        else:
            head_sha = head_ref
        all_files = data.get("files") or []
        files = all_files
        prefix = path.strip().removeprefix("./").strip("/")
        if prefix:
            files = [
                f
                for f in files
                if f.get("filename") == prefix
                or str(f.get("filename", "")).startswith(prefix + "/")
            ]
        notes = []
        if merge_base_sha and merge_base_sha != base_sha:
            notes.append(
                f"Note: Three-dot compare uses merge base {merge_base_sha} (differs from base commit {base_sha})."
            )
        if len(all_files) >= 300:
            notes.append(
                "Note: GitHub Compare API returned 300 files (maximum per comparison); additional changed files may be omitted."
            )
        if total_commits > len(commits):
            notes.append(
                f"Note: Compare response includes {len(commits)} of {total_commits} commits (API cap is 250 commits)."
            )
        note_text = ("\n".join(notes) + "\n") if notes else ""
        header = (
            f"Repo: hotstar/{repo}\n"
            f"Source: GitHub Compare API (PAT)\n"
            f"Base commit: {base_sha}\n"
            f"Head commit: {head_sha}\n"
            f"Status: {data.get('status', 'unknown')} "
            f"(ahead_by={data.get('ahead_by', 0)}, behind_by={data.get('behind_by', 0)}, "
            f"total_commits={total_commits})\n" + note_text
        )
        if not files:
            return header + "No differences in this scope."
        summary = "Changed files:\n" + "\n".join(
            f"- {f.get('status', 'modified')} {f.get('filename')} "
            f"(+{f.get('additions', 0)}/-{f.get('deletions', 0)})"
            for f in files
        )
        patches = "\n\n".join(
            f"--- {f.get('filename')} ({f.get('status', 'modified')}) ---\n"
            + (f.get("patch") or "[patch omitted by GitHub; file too large or binary]")
            for f in files
        )
        body = summary + "\n\n" + patches
        return (
            header
            + body[:12000]
            + (
                "\nDiff shortened; narrow path to inspect the remaining changes."
                if len(body) > 12000
                else ""
            )
        )

    def read_resource(
        self, repo, resource, number=None, ref="HEAD", page=1, per_page=20
    ):
        if not self._token:
            raise ValueError("GITHUB_PAT is not configured")
        _key(repo)
        if repo not in _ALLOWED and resource != "commit":
            raise ValueError(
                "Use an approved Hotstar repository for detailed GitHub reads"
            )
        base = f"/repos/hotstar/{repo}"
        paths = {
            "repository": "",
            "commit": "/commits/" + quote(ref, safe=""),
            "commit_status": "/commits/" + quote(ref, safe="") + "/status",
            "hooks": "/hooks",
            "workflows": "/actions/workflows",
            "branches": "/branches",
            "commits": "/commits",
            "releases": "/releases",
            "tags": "/tags",
            "pull_requests": "/pulls",
        }
        if resource in {
            "pull_request",
            "pr_files",
            "pr_comments",
            "pr_review_comments",
            "pr_reviews",
            "pr_diff",
        }:
            if not number or number < 1:
                raise ValueError("A positive pull request number is required")
            path = (
                f"/issues/{number}/comments"
                if resource == "pr_comments"
                else f"/pulls/{number}"
                + {
                    "pr_files": "/files",
                    "pr_review_comments": "/comments",
                    "pr_reviews": "/reviews",
                }.get(resource, "")
            )
        elif resource in paths:
            path = paths[resource]
        else:
            raise ValueError(
                "Unsupported GitHub read resource; no write endpoints are available"
            )
        accept = (
            "application/vnd.github.diff"
            if resource == "pr_diff"
            else "application/vnd.github+json"
        )
        raw, more = self.request(
            base + path, {"page": page, "per_page": per_page}, accept=accept
        )
        return raw.decode("utf-8"), more

    def named(self, name, args):
        operation = name.removeprefix("github_")
        if operation == "get_file_contents":
            return self.repository(operation, args)
        if operation == "search_code":
            return self.search(args)
        scope_error = _validate_scope("github", operation, args, _ALLOWED)
        if scope_error:
            raise ValueError(scope_error)
        if args.get("owner", "hotstar") != "hotstar":
            raise ValueError(
                "Use the MCP metadata fallback for external repository ownership"
            )
        resource = {
            "get_commit": "commit",
            "list_branches": "branches",
            "list_commits": "commits",
            "list_tags": "tags",
            "list_releases": "releases",
            "list_pull_requests": "pull_requests",
        }.get(operation)
        number = None
        if operation == "pull_request_read":
            resource = {
                "get": "pull_request",
                "get_files": "pr_files",
                "get_diff": "pr_diff",
                "get_comments": "pr_comments",
                "get_review_comments": "pr_review_comments",
                "get_reviews": "pr_reviews",
            }.get(args.get("method", "get"))
            number = args.get("pullNumber") or args.get("pull_number")
        if resource is None:
            raise ValueError("No PAT adapter for this read; use MCP fallback")
        raw, more = (
            ("", False)
            if operation in {"list_commits", "list_pull_requests"}
            else self.read_resource(
                args["repo"],
                resource,
                number=number,
                ref=args.get("sha") or args.get("ref") or "HEAD",
                page=args.get("page", 1),
                per_page=min(50, args.get("perPage") or args.get("per_page") or 20),
            )
        )
        if operation in {"list_commits", "list_pull_requests"}:
            params = {
                "page": args.get("page", 1),
                "per_page": min(50, args.get("perPage") or args.get("per_page") or 20),
            }
            filters = (
                ("sha", "author", "since", "until", "path")
                if operation == "list_commits"
                else ("state", "head", "base", "sort", "direction")
            )
            params.update(
                {key: args[key] for key in filters if args.get(key) is not None}
            )
            endpoint = "/commits" if operation == "list_commits" else "/pulls"
            raw_bytes, more = self.request(
                f"/repos/hotstar/{_key(args['repo'])}" + endpoint, params
            )
            raw = raw_bytes.decode("utf-8")
        # Preserve API pagination in the response rather than silently stopping.
        try:
            data = json.loads(raw)
        except ValueError:
            data = raw
        return json.dumps({"data": data, "has_next_page": more})
