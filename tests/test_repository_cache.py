import os
import subprocess
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock, patch

from src.agents.tools.repository_tools import create_repository_tools
from src.config import Config
from src.integrations.repository_cache import (
    APPROVED_REPOSITORIES,
    RepositoryCache,
    RepositoryCacheError,
)
from src.llm.run_context import AgentRunContext, current_request_context
from tests.config_support import settings_env


class RepositoryCacheTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.source = Path(self.temp.name) / "upstream"
        self.source.mkdir()
        self.env = {
            **os.environ,
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CONFIG_NOSYSTEM": "1",
        }
        self.git("init", "-b", "trunk")
        self.git("config", "user.name", "Fixture")
        self.git("config", "user.email", "fixture@example.invalid")
        (self.source / "config.go").write_text('package config\nvar Enabled = "old"\n')
        (self.source / "wiki").mkdir()
        (self.source / "wiki" / "notes.md").write_text("Enabled wiki example\n")
        self.old = self.commit("old fixture")
        self.git("tag", "v1")
        self.repo = "um-token-validator"
        self.cache = RepositoryCache(
            str(Path(self.temp.name) / "cache"),
            "test-pat-not-for-logging",
            read_only=False,
        )
        self.cache._url = lambda repo: self.source.as_uri()
        # Real Git object/fetch operations with only the fixture's local transport
        # enabled in tests. Production permits only its hard-coded HTTPS URLs.
        real_run = subprocess.run
        self.commands = []

        def run(args, **kwargs):
            if (
                isinstance(args, list)
                and args[:1] == ["git"]
                and "protocol.file.allow=never" in args
            ):
                self.commands.append((list(args), dict(kwargs["env"])))
                args = [
                    "protocol.file.allow=always"
                    if arg == "protocol.file.allow=never"
                    else arg
                    for arg in args
                ]
            return real_run(args, **kwargs)

        self.patcher = patch(
            "src.integrations.repository_cache.subprocess.run", side_effect=run
        )
        self.patcher.start()
        self.addCleanup(self.patcher.stop)

        real_popen = subprocess.Popen

        def popen(args, **kwargs):
            if kwargs.get("start_new_session") and "fetch" in args:
                self.commands.append((list(args), dict(kwargs["env"])))
                args = [
                    "protocol.file.allow=always"
                    if arg == "protocol.file.allow=never"
                    else arg
                    for arg in args
                ]
            return real_popen(args, **kwargs)

        fetch_patch = patch(
            "src.integrations.repository_cache.subprocess.Popen", side_effect=popen
        )
        fetch_patch.start()
        self.addCleanup(fetch_patch.stop)

    def git(self, *args):
        return (
            subprocess.check_output(
                [
                    "git",
                    "-c",
                    "core.hooksPath=/dev/null",
                    "-C",
                    str(self.source),
                    *args,
                ],
                env=self.env,
                stderr=subprocess.DEVNULL,
            )
            .decode()
            .strip()
        )

    def commit(self, subject):
        self.git("add", ".")
        self.git(
            "commit", "-qm", subject + "\n\nCo-authored-by: Codex <noreply@openai.com>"
        )
        return self.git("rev-parse", "HEAD")

    def advance(self):
        (self.source / "config.go").write_text('package config\nvar Enabled = "new"\n')
        return self.commit("new fixture")

    def branch_tip(self, branch, value):
        # Fixture upstream only; the cache never has a checked-out worktree.
        self.git("switch", "-C", branch, self.old)
        (self.source / "config.go").write_text(
            f'package config\nvar Enabled = "{value}"\n'
        )
        commit = self.commit("branch fixture " + value)
        self.git("switch", "trunk")
        return commit

    def test_refresh_caches_all_branch_tips_and_new_branches_without_tags(self):
        feature = self.branch_tip("feature/proxy-v2", "feature-old")
        release = self.branch_tip("release/2026.11", "release-old")
        self.assertEqual(self.cache.refresh(self.repo), self.old)
        reader = RepositoryCache(str(self.cache.root))
        for ref in [
            "feature/proxy-v2",
            "refs/heads/feature/proxy-v2",
            "refs/remotes/origin/feature/proxy-v2",
        ]:
            self.assertEqual(reader.resolve(self.repo, ref), feature)
        self.assertEqual(reader.resolve(self.repo, "release/2026.11"), release)
        self.assertEqual(reader.resolve(self.repo), self.old)
        with self.assertRaises(RepositoryCacheError):
            reader.resolve(self.repo, "v1")
        later = self.branch_tip("feature/added-later", "later")
        self.cache.refresh(self.repo, force=True)
        self.assertEqual(reader.resolve(self.repo, "feature/added-later"), later)
        self.git("branch", "-D", "feature/proxy-v2")
        self.cache.refresh(self.repo, force=True)
        self.assertEqual(reader.resolve(self.repo, "feature/proxy-v2"), feature)
        self.assertIn(
            "feature-old", reader.read_file(self.repo, feature, "config.go")[0]
        )

    def test_branch_collaborators_keep_their_pinned_commit_after_rewrite(self):
        old_feature = self.branch_tip("feature/proxy-v2", "feature-old")
        self.cache.refresh(self.repo)
        reader = RepositoryCache(str(self.cache.root))
        tools = {tool.name: tool for tool in create_repository_tools([], reader)}
        context = AgentRunContext()
        token = current_request_context.set(context)
        try:
            first = tools["repository_search"].invoke(
                {"repo": self.repo, "ref": "feature/proxy-v2", "query": "Enabled"}
            )
            self.assertIn(old_feature, first)
            new_feature = self.branch_tip("feature/proxy-v2", "feature-new")
            self.cache.refresh(self.repo, force=True)
            peer = current_request_context.set(
                AgentRunContext(request_state=context.request_state)
            )
            args = {
                "files": [
                    {"repo": self.repo, "ref": "feature/proxy-v2", "path": "config.go"}
                ]
            }
            try:
                old_read = tools["repository_read_files"].invoke(args)
                self.assertIn(old_feature, old_read)
                self.assertIn("feature-old", old_read)
            finally:
                current_request_context.reset(peer)
            fresh = current_request_context.set(AgentRunContext())
            try:
                new_read = tools["repository_read_files"].invoke(args)
                self.assertIn(new_feature, new_read)
                self.assertIn("feature-new", new_read)
            finally:
                current_request_context.reset(fresh)
        finally:
            current_request_context.reset(token)

    def test_all_branch_refreshes_and_pinned_reads_work_concurrently(self):
        old_feature = self.branch_tip("feature/proxy-v2", "feature-old")
        self.cache.refresh(self.repo)
        reader = RepositoryCache(str(self.cache.root))
        pinned = reader.resolve(self.repo, "feature/proxy-v2")
        self.assertEqual(pinned, old_feature)
        new_feature = self.branch_tip("feature/proxy-v2", "feature-new")
        new_default = self.advance()
        second_writer = RepositoryCache(str(self.cache.root), read_only=False)
        second_writer._url = self.cache._url
        gate = threading.Barrier(6)

        def action(index):
            gate.wait(timeout=5)
            if index < 2:
                writer = self.cache if index == 0 else second_writer
                return writer.refresh(self.repo, force=True)
            for _ in range(4):
                self.assertIn(
                    "feature-old", reader.read_file(self.repo, pinned, "config.go")[0]
                )
                self.assertIn(
                    "feature-old", reader.search(self.repo, pinned, "Enabled")
                )
                self.assertEqual(
                    reader.list_files(self.repo, pinned, pattern="*.go")["files"],
                    ["config.go"],
                )
                self.assertIn(
                    "feature-old", reader.diff(self.repo, self.old, pinned, "config.go")
                )
            return pinned

        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(action, range(6)))
        self.assertEqual(results[:2], [new_default, new_default])
        self.assertEqual(results[2:], [pinned] * 4)
        self.assertEqual(reader.resolve(self.repo), new_default)
        self.assertEqual(reader.resolve(self.repo, "feature/proxy-v2"), new_feature)

    def test_failed_branch_ref_update_does_not_partially_advance_default(self):
        old_feature = self.branch_tip("feature/proxy-v2", "feature-old")
        self.cache.refresh(self.repo)
        reader = RepositoryCache(str(self.cache.root))
        new_feature = self.branch_tip("feature/proxy-v2", "feature-new")
        new_default = self.advance()
        blocked_ref = (
            self.cache._repo(self.repo) / "refs/remotes/origin/feature/proxy-v2.lock"
        )
        blocked_ref.write_text("simulate a stale writer lock")
        try:
            with self.assertRaises(RepositoryCacheError):
                self.cache.refresh(self.repo, force=True)
            self.assertEqual(reader.resolve(self.repo), self.old)
            self.assertEqual(reader.resolve(self.repo, "trunk"), self.old)
            self.assertEqual(reader.resolve(self.repo, "feature/proxy-v2"), old_feature)
        finally:
            blocked_ref.unlink()
        self.cache.refresh(self.repo, force=True)
        self.assertEqual(reader.resolve(self.repo), new_default)
        self.assertEqual(reader.resolve(self.repo, "feature/proxy-v2"), new_feature)

    def test_refresh_discovers_nonstandard_default_and_retains_old_revision(self):
        self.assertEqual(self.cache.resolve(self.repo), self.old)
        new = self.advance()
        self.assertEqual(self.cache.refresh(self.repo, force=True), new)
        self.assertIn(
            '"old"', self.cache.read_file(self.repo, self.old, "config.go")[0]
        )
        self.assertIn('"new"', self.cache.read_file(self.repo, new, "config.go")[0])
        self.assertFalse((self.cache._repo(self.repo) / "config.go").exists())
        self.assertEqual(self.cache.resolve(self.repo, "v1"), self.old)

    def test_uncached_historical_sha_is_fetched_without_changing_default(self):
        new = self.advance()
        self.cache.resolve(self.repo)
        self.assertEqual(self.cache.resolve(self.repo, self.old), self.old)
        self.assertEqual(self.cache.resolve(self.repo), new)
        self.assertIn(
            '"old"', self.cache.read_file(self.repo, self.old, "config.go")[0]
        )

    def test_concurrent_refreshes_and_historical_reads_do_not_switch_each_other(self):
        self.cache.resolve(self.repo)
        new = self.advance()

        def action(i):
            if i % 2:
                return self.cache.refresh(self.repo, force=True)
            return self.cache.read_file(self.repo, self.old, "config.go")[0]

        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(action, range(12)))
        self.assertTrue(
            all(
                value == new if i % 2 else '"old"' in value
                for i, value in enumerate(results)
            )
        )

    def test_investigation_pins_search_read_and_collaborators_across_refresh(self):
        tools = {t.name: t for t in create_repository_tools([], self.cache)}
        context = AgentRunContext()
        token = current_request_context.set(context)
        try:
            first = tools["repository_search"].invoke(
                {"repo": self.repo, "query": "Enabled"}
            )
            self.assertIn(self.old, first)
            self.assertNotIn("wiki/notes.md", first)
            new = self.advance()
            self.cache.refresh(self.repo, force=True)
            peer_token = current_request_context.set(
                AgentRunContext(request_state=context.request_state)
            )
            try:
                old_read = tools["repository_read_files"].invoke(
                    {"files": [{"repo": self.repo, "path": "config.go"}]}
                )
                self.assertIn('"old"', old_read)
                self.assertIn("/blob/" + self.old + "/", old_read)
            finally:
                current_request_context.reset(peer_token)
            another_token = current_request_context.set(AgentRunContext())
            try:
                fresh = tools["repository_read_files"].invoke(
                    {"files": [{"repo": self.repo, "path": "config.go"}]}
                )
                self.assertIn('"new"', fresh)
                self.assertIn(new, fresh)
            finally:
                current_request_context.reset(another_token)
        finally:
            current_request_context.reset(token)

    def test_cache_miss_warms_only_a_verified_commit_prefix(self):
        import json

        cache, github, warm = Mock(), Mock(), Mock()
        prefix = self.old[:8]
        cache.resolve.side_effect = RepositoryCacheError("not cached")
        warm.get.return_value.fetch.return_value = self.old
        cache.search.return_value = "from pinned cache"
        github.read_resource.return_value = (json.dumps({"sha": self.old}), False)
        tools = {
            t.name: t
            for t in create_repository_tools(
                [], cache, github_reader=github, sessions=warm
            )
        }
        run = AgentRunContext()
        token = current_request_context.set(run)
        try:
            result = tools["repository_search"].invoke(
                {"repo": self.repo, "ref": prefix, "query": "Enabled"}
            )
            self.assertEqual(result, "from pinned cache")
            warm.get.return_value.fetch.assert_called_once_with(self.repo, self.old)
            cache.resolve.side_effect = RepositoryCacheError("not cached")
            wrong_prefix = (
                "0000000" if not self.old.startswith("0000000") else "fffffff"
            )
            result = tools["repository_search"].invoke(
                {"repo": self.repo, "ref": wrong_prefix, "query": "Enabled"}
            )
            self.assertTrue(result.startswith("Error:"))
            self.assertEqual(warm.get.return_value.fetch.call_count, 1)
        finally:
            current_request_context.reset(token)

    def test_local_no_matches_does_not_call_remote_search(self):
        remote = Mock()
        remote.name = "github_search_code"
        tools = {t.name: t for t in create_repository_tools([remote], self.cache)}
        token = current_request_context.set(AgentRunContext())
        try:
            result = tools["repository_search"].invoke(
                {"repo": self.repo, "query": "does-not-exist"}
            )
            self.assertIn("No literal matches", result)
            remote.invoke.assert_not_called()
        finally:
            current_request_context.reset(token)

    def test_missing_local_file_does_not_retry_remote_providers(self):
        from types import SimpleNamespace

        remote = Mock()
        tools = {
            t.name: t
            for t in create_repository_tools(
                [
                    SimpleNamespace(name="github_get_file_contents", invoke=remote),
                    SimpleNamespace(name="sourcebot_read_file", invoke=remote),
                ],
                self.cache,
            )
        }
        token = current_request_context.set(AgentRunContext())
        try:
            args = {"files": [{"repo": self.repo, "path": "missing.go"}]}
            self.assertIn(
                "confirmed missing file", tools["repository_read_files"].invoke(args)
            )
            self.assertIn(
                "confirmed missing file", tools["repository_read_files"].invoke(args)
            )
            remote.assert_not_called()
        finally:
            current_request_context.reset(token)

    def test_historical_search_and_wiki_paths_use_selected_revision(self):
        new = self.advance()
        self.cache.resolve(self.repo)
        old = self.cache.resolve(self.repo, self.old)
        self.assertIn(
            '"old"', self.cache.search(self.repo, old, "Enabled", "config.go")
        )
        self.assertNotIn(
            '"new"', self.cache.search(self.repo, old, "Enabled", "config.go")
        )
        self.assertIn(
            "wiki/notes.md", self.cache.search(self.repo, new, "Enabled", "wiki")
        )

    def test_search_tool_accepts_literal_directory_with_spaces(self):
        directory = self.source / "Input Sets"
        directory.mkdir()
        (directory / "alias.yaml").write_text("serviceRef: checkout\n")
        revision = self.commit("add input set")
        tools = {tool.name: tool for tool in create_repository_tools([], self.cache)}
        token = current_request_context.set(AgentRunContext())
        try:
            result = tools["repository_search"].invoke(
                {
                    "repo": self.repo,
                    "path": "Input Sets",
                    "query": "checkout",
                    "ref": revision,
                }
            )
            self.assertIn("Input Sets/alias.yaml", result)
        finally:
            current_request_context.reset(token)

    def test_paths_refs_and_repositories_cannot_escape_cache(self):
        for path in [
            "../secret",
            "/etc/passwd",
            "app/../../secret",
            ".git/config",
            "a\\b",
        ]:
            with self.subTest(path=path), self.assertRaises(RepositoryCacheError):
                self.cache.read_file(self.repo, self.old, path)
        with self.assertRaises(RepositoryCacheError):
            self.cache.resolve("../other")
        for ref in ["--upload-pack=evil", "HEAD~1", "refs/../secret"]:
            with self.subTest(ref=ref), self.assertRaises(RepositoryCacheError):
                self.cache.resolve(self.repo, ref)

    def test_shared_git_mutations_are_rejected_except_fetch_and_initial_creation(self):
        self.cache.resolve(self.repo)
        for operation in [
            "checkout",
            "switch",
            "reset",
            "stash",
            "merge",
            "pull",
            "update-ref",
            "branch",
            "clean",
            "gc",
            "prune",
            "push",
            "commit",
        ]:
            with (
                self.subTest(operation=operation),
                self.assertRaises(RepositoryCacheError),
            ):
                self.cache._run(self.repo, operation)
        with self.assertRaises(RepositoryCacheError):
            self.cache._run(self.repo, "init", "--bare")

    def test_reader_never_writes_metadata_locks_refs_or_fetches(self):
        self.cache.resolve(self.repo)
        reader = RepositoryCache(str(self.cache.root))

        def snapshot():
            return {
                str(p.relative_to(reader.root)): (p.stat().st_mtime_ns, p.read_bytes())
                for p in reader.root.rglob("*")
                if p.is_file()
            }

        before = snapshot()
        commit = reader.resolve(self.repo)
        reader.read_file(self.repo, commit, "config.go")
        reader.search(self.repo, commit, "Enabled")
        reader.list_files(self.repo, commit, pattern="*.go")
        reader.diff(self.repo, commit, commit)
        self.assertEqual(reader.resolve(self.repo, commit), commit)
        for verb in ["fetch", "init", "ls-remote", "fsck"]:
            with self.subTest(verb=verb), self.assertRaises(RepositoryCacheError):
                reader._run(self.repo, verb)
        with self.assertRaises(RepositoryCacheError):
            reader.refresh(self.repo)
        with self.assertRaises(RepositoryCacheError):
            reader.start()
        self.assertEqual(before, snapshot())

    def test_local_file_discovery_and_diff_are_scoped_and_revision_safe(self):
        old = self.cache.resolve(self.repo)
        new = self.advance()
        self.cache.refresh(self.repo, force=True)
        reader = RepositoryCache(str(self.cache.root))
        listing = reader.list_files(self.repo, new, pattern="*.go")
        self.assertEqual(listing["files"], ["config.go"])
        page = reader.list_files(self.repo, new, limit=1)
        self.assertEqual(page["next_offset"], 1)
        self.assertEqual(
            reader.list_files(self.repo, new, path="wiki")["files"], ["wiki/notes.md"]
        )
        diff = reader.diff(self.repo, old, new, "config.go")
        self.assertIn('-var Enabled = "old"', diff)
        self.assertIn('+var Enabled = "new"', diff)
        self.assertIn("No differences", reader.diff(self.repo, old, new, "wiki"))
        self.assertEqual(reader.resolve(self.repo), new)

    def test_discovery_and_diff_tools_share_investigation_snapshot(self):
        self.cache.resolve(self.repo)
        reader = RepositoryCache(str(self.cache.root))
        tools = {t.name: t for t in create_repository_tools([], reader)}
        token = current_request_context.set(AgentRunContext())
        try:
            listing = tools["repository_list_files"].invoke(
                {"repo": self.repo, "pattern": "*.go"}
            )
            self.assertIn(self.old, listing)
            self.advance()
            self.cache.refresh(self.repo, force=True)
            diff = tools["repository_diff"].invoke(
                {"repo": self.repo, "base_ref": self.old}
            )
            self.assertIn("No differences", diff)
        finally:
            current_request_context.reset(token)

    def test_reader_does_not_create_missing_cache_or_fetch_missing_revision(self):
        missing = Path(self.temp.name) / "missing-cache"
        reader = RepositoryCache(str(missing))
        with self.assertRaises(RepositoryCacheError):
            reader.resolve(self.repo)
        self.assertFalse(missing.exists())
        new = self.advance()
        self.cache.resolve(self.repo)
        reader = RepositoryCache(str(self.cache.root))
        commands_before = len(self.commands)
        with self.assertRaises(RepositoryCacheError):
            reader.resolve(self.repo, self.old)
        self.assertEqual(reader.resolve(self.repo), new)
        self.assertFalse(
            any("fetch" in args for args, _ in self.commands[commands_before:])
        )

    def test_repair_keeps_old_investigation_readable_until_its_lease_ends(self):
        from src.integrations.repository_sessions import (
            close_repository_session,
            resolve_snapshot,
            snapshot_reader,
        )

        self.cache.refresh(self.repo)
        shared = RepositoryCache(str(self.cache.root))
        state = {}
        self.addCleanup(close_repository_session, state)
        pinned = resolve_snapshot(shared, None, self.repo, "HEAD", state)
        original = shared._repo(self.repo)
        # Mimic a corrupt reachable ref in the mounted volume. The pinned tree
        # is still usable. An unrelated orphan of the original branch follows.
        (original / "cache-verified").unlink()
        (original / "refs/heads/broken").write_text("a" * 40 + "\n")
        self.git("switch", "--orphan", "replacement")
        (self.source / "config.go").write_text("new upstream")
        new = self.commit("replacement tree")
        self.git("branch", "-M", "trunk")
        self.assertEqual(self.cache.refresh(self.repo, force=True), new)
        self.assertNotEqual(original, shared._repo(self.repo))
        self.assertEqual(shared.resolve(self.repo), new)
        self.cache.refresh(self.repo, force=True)
        reader = snapshot_reader(shared, state, self.repo, pinned)
        self.assertIn('"old"', reader.read_file(self.repo, pinned, "config.go")[0])
        self.assertTrue(original.exists())
        close_repository_session(state)
        self.cache.refresh(self.repo, force=True)
        self.assertFalse(original.exists())
        self.assertEqual(
            shared.read_file(self.repo, new, "config.go")[0], "new upstream"
        )

    def test_stale_shallow_lock_and_failed_replacement_preserve_active_cache(self):
        import time

        self.cache.refresh(self.repo)
        path = self.cache._repo(self.repo)
        lock = path / "shallow.lock"
        lock.write_text("abandoned")
        stale = time.time() - 600
        os.utime(lock, (stale, stale))
        new = self.advance()
        fetch = self.cache._refresh_refs

        def interrupted(repo, *, verify=False):
            if verify:
                raise RepositoryCacheError("remote disconnected during replacement")
            return fetch(repo)

        with patch.object(self.cache, "_refresh_refs", side_effect=interrupted):
            with self.assertRaisesRegex(RepositoryCacheError, "remote disconnected"):
                self.cache.refresh(self.repo, force=True)
        self.assertEqual(self.cache._repo(self.repo), path)
        self.assertEqual(
            self.cache.read_file(self.repo, self.old, "config.go")[0].splitlines()[0],
            "package config",
        )
        self.assertFalse(any((self.cache.root / ".generations" / self.repo).iterdir()))
        self.assertEqual(self.cache.refresh(self.repo, force=True), new)
        self.assertTrue(lock.is_file())

    def test_remote_failure_does_not_rebuild_or_mark_snapshot_fresh(self):
        self.cache.refresh(self.repo)
        marker = self.cache._repo(self.repo) / "cache-refreshed"
        before = marker.stat().st_mtime_ns
        with patch.object(
            self.cache, "_url", return_value=(self.source / "unknown").as_uri()
        ):
            with self.assertRaises(RepositoryCacheError):
                self.cache.refresh(self.repo, force=True)
        self.assertFalse((self.cache.root / ".generations").exists())
        self.assertEqual(marker.stat().st_mtime_ns, before)
        self.assertEqual(
            RepositoryCache(str(self.cache.root)).resolve(self.repo), self.old
        )

    def test_stale_default_is_labelled_without_changing_exact_revision_results(self):
        from src.integrations.repository_sessions import close_repository_session

        self.cache.refresh(self.repo)
        os.utime(self.cache._repo(self.repo) / "cache-refreshed", (1, 1))
        shared = RepositoryCache(str(self.cache.root))
        tools = {tool.name: tool for tool in create_repository_tools([], shared)}
        state = AgentRunContext()
        token = current_request_context.set(state)
        try:
            args = {"repo": self.repo, "path": "config.go"}
            result = tools["repository_read_files"].invoke({"files": [args]})
            self.assertIn("Last successful cache refresh was 1970-", result)
            self.assertIn(self.old, result)
            exact = tools["repository_read_files"].invoke(
                {"files": [{**args, "ref": self.old}]}
            )
            self.assertNotIn("may have advanced", exact)
        finally:
            close_repository_session(state.request_state)
            current_request_context.reset(token)

    def test_real_clone_fetch_and_failure_update_metrics(self):
        from prometheus_client import REGISTRY

        def value(operation, status):
            return (
                REGISTRY.get_sample_value(
                    "oncall_agent_repository_cache_refresh_total",
                    {"operation": operation, "status": status},
                )
                or 0
            )

        clone, fetch, failed = (
            value("clone", "success"),
            value("fetch", "success"),
            value("clone", "error"),
        )
        self.cache.resolve(self.repo)
        self.cache.refresh(self.repo, force=True)
        with patch.object(
            self.cache, "_url", return_value=(Path(self.temp.name) / "missing").as_uri()
        ):
            with self.assertRaises(RepositoryCacheError):
                self.cache.refresh("hs-core-state-machine")
        self.assertEqual(value("clone", "success") - clone, 1)
        self.assertEqual(value("fetch", "success") - fetch, 1)
        self.assertEqual(value("clone", "error") - failed, 1)

    def test_pat_only_in_network_environment_never_git_config_or_argv(self):
        self.cache.resolve(self.repo)
        self.cache.read_file(self.repo, self.old, "config.go")
        for args, env in self.commands:
            self.assertNotIn(self.cache._token, " ".join(args))
            if "ls-remote" in args or "fetch" in args:
                self.assertEqual(env["GITHUB_PAT"], self.cache._token)
                self.assertIn("GIT_ASKPASS", env)
            else:
                self.assertNotIn("GITHUB_PAT", env)
        self.assertNotIn(
            self.cache._token, (self.cache._repo(self.repo) / "config").read_text()
        )

    def test_config_enables_cache_with_pat_without_exposing_secret_in_repr(self):
        with settings_env({"GITHUB_PAT": "test-pat-secret"}, clear=True):
            config = Config.load()
        self.assertTrue(config.repository_cache_enabled)
        self.assertNotIn("test-pat-secret", repr(config))
        self.assertEqual(len(APPROVED_REPOSITORIES), len(set(APPROVED_REPOSITORIES)))
        self.assertIn("um-user-management-service", APPROVED_REPOSITORIES)

    def test_session_diff_reuses_shared_objects_and_cleans_abandoned_sessions(self):
        from src.integrations.repository_sessions import (
            RepositorySessions,
            close_repository_session,
        )

        head = self.advance()
        self.git("tag", "-a", "v2", "-m", "annotated tag")
        self.cache.refresh(self.repo)
        shared = RepositoryCache(str(self.cache.root))
        before = (self.cache._repo(self.repo) / "FETCH_HEAD").read_bytes()
        sessions = RepositorySessions(self.cache, max_bytes=1024**3, max_refs=2)
        self.addCleanup(self.cache.close)
        real_popen = subprocess.Popen
        fetches = []

        def local_fetch(args, **kwargs):
            if "fetch" in args:
                fetches.append(args)
                args = [
                    "protocol.file.allow=always"
                    if arg == "protocol.file.allow=never"
                    else arg
                    for arg in args
                ]
            return real_popen(args, **kwargs)

        tools = {
            t.name: t for t in create_repository_tools([], shared, sessions=sessions)
        }
        run = AgentRunContext()
        token = current_request_context.set(run)
        self.addCleanup(current_request_context.reset, token)
        self.addCleanup(close_repository_session, run.request_state)
        with patch("subprocess.Popen", side_effect=local_fetch):
            for head_ref in ("HEAD", "v2"):
                result = tools["repository_diff"].invoke(
                    dict(repo=self.repo, base_ref="v1", head_ref=head_ref)
                )
                self.assertIn(self.old, result)
                self.assertIn(head, result)
            session = sessions.get(run.request_state)
            with ThreadPoolExecutor(max_workers=4) as pool:
                self.assertEqual(
                    list(pool.map(lambda _: session.fetch(self.repo, "v1"), range(4))),
                    [self.old] * 4,
                )
            self.assertEqual(len(fetches), 2)
            self.assertIn(
                '"old"', session.reader.read_file(self.repo, self.old, "config.go")[0]
            )
        self.assertEqual(
            before, (self.cache._repo(self.repo) / "FETCH_HEAD").read_bytes()
        )
        with self.assertRaises(RepositoryCacheError):
            shared.resolve(self.repo, self.old)
        other = {}
        peer = sessions.get(other)
        self.addCleanup(close_repository_session, other)
        orphan = sessions.root / "session-abandoned"
        orphan.mkdir()
        sessions.cleanup()
        self.assertFalse(orphan.exists())
        self.assertTrue(session.reader.root.exists())
        close_repository_session(run.request_state)
        self.assertFalse(session.reader.root.exists())
        self.assertTrue(peer.reader.root.exists())

    def test_parallel_trunk_and_historical_code_analysis_without_diff(self):
        from src.integrations.repository_sessions import (
            RepositorySessions,
            close_repository_session,
        )

        head = self.advance()
        self.cache.refresh(self.repo)
        shared = RepositoryCache(str(self.cache.root))
        sessions = RepositorySessions(self.cache, max_bytes=1024**3, max_refs=1)
        self.addCleanup(self.cache.close)
        tools = {
            t.name: t for t in create_repository_tools([], shared, sessions=sessions)
        }
        ready = threading.Barrier(2)
        historical_finished = threading.Event()
        real_popen = subprocess.Popen

        def fixture_git(args, **kwargs):
            return real_popen(
                [
                    "protocol.file.allow=always"
                    if a == "protocol.file.allow=never"
                    else a
                    for a in args
                ],
                **kwargs,
            )

        def analyze(ref, sha, value):
            run = AgentRunContext()
            token = current_request_context.set(run)
            try:
                file = dict(repo=self.repo, path="config.go", ref=ref)
                self.assertIn(
                    value, tools["repository_read_files"].invoke({"files": [file]})
                )
                ready.wait(timeout=10)
                if ref == "HEAD":
                    self.assertNotIn("_repository_session", run.request_state)
                    self.assertTrue(historical_finished.wait(timeout=10))
                query_ref = sha[:10] if ref != "HEAD" else ref
                args = dict(repo=self.repo, ref=query_ref)
                self.assertIn(sha, tools["repository_list_files"].invoke(args))
                self.assertIn(
                    value, tools["repository_search"].invoke(dict(**args, query=value))
                )
            finally:
                close_repository_session(run.request_state)
                current_request_context.reset(token)
                if ref != "HEAD":
                    historical_finished.set()

        with patch("subprocess.Popen", side_effect=fixture_git):
            with ThreadPoolExecutor(max_workers=2) as pool:
                trunk = pool.submit(analyze, "HEAD", head, "new")
                historical = pool.submit(analyze, self.old, self.old, "old")
                historical.result()
                trunk.result()
        self.assertEqual(shared.resolve(self.repo, "HEAD"), head)
        self.assertEqual(list(sessions.root.glob("session-*")), [])

    def test_dependency_session_serves_search_and_reuses_file_without_trunk_clone(self):
        from src.agents.tools.repository_tools import cached_sourcebot_range
        from src.integrations.repository_sessions import (
            RepositorySessions,
            close_repository_session,
        )

        dep = "hs-launchdarkly-golib"
        shared = RepositoryCache(str(self.cache.root))
        sessions = RepositorySessions(self.cache, max_bytes=1024**3, max_refs=1)
        self.addCleanup(self.cache.close)
        tools = {
            tool.name: tool
            for tool in create_repository_tools([], shared, sessions=sessions)
        }
        context = AgentRunContext()
        token = current_request_context.set(context)
        self.addCleanup(current_request_context.reset, token)
        self.addCleanup(close_repository_session, context.request_state)
        real_popen = subprocess.Popen

        def fixture_git(args, **kwargs):
            args = [
                "protocol.file.allow=always" if a == "protocol.file.allow=never" else a
                for a in args
            ]
            return real_popen(args, **kwargs)

        with patch("subprocess.Popen", side_effect=fixture_git):
            result = tools["repository_search"].invoke(
                dict(repo=dep, ref="v1", query="Enabled")
            )
            self.assertIn(self.old, result)
            file = dict(repo=dep, ref="v1", path="config.go")
            self.assertIn(
                "old", tools["repository_read_files"].invoke({"files": [file]})
            )
            args = dict(
                file, repo="github.com/hotstar/" + dep, ref=self.old, offset=2, limit=1
            )
            self.assertIn('2: var Enabled = "old"', cached_sourcebot_range(args))
            self.assertIsNone(cached_sourcebot_range(dict(args, ref="f" * 40)))
        self.assertFalse((self.cache.root / (dep + ".git")).exists())

    def test_session_disk_admission_and_readonly_writer(self):
        from src.integrations.repository_sessions import (
            RepositorySessions,
            close_repository_session,
        )

        with self.assertRaisesRegex(RepositoryCacheError, "writer"):
            RepositorySessions(RepositoryCache(str(self.cache.root)), 1, 2)
        state = {}
        sessions = RepositorySessions(self.cache, max_bytes=1, max_refs=2)
        self.addCleanup(self.cache.close)
        self.addCleanup(close_repository_session, state)
        with self.assertRaisesRegex(RepositoryCacheError, "disk admission"):
            sessions.get(state).fetch(self.repo, "v1")

    def test_warming_cancels_fetch_when_disk_monitor_trips(self):
        process = Mock(pid=12345)
        process.poll.return_value = None
        with patch(
            "src.integrations.repository_cache.subprocess.Popen", return_value=process
        ):
            with patch(
                "src.integrations.repository_cache.cache_bytes", side_effect=[0, 100]
            ):
                with patch("src.integrations.repository_cache.os.killpg") as kill:
                    with self.assertRaisesRegex(RepositoryCacheError, "monitored disk"):
                        self.cache._bounded_fetch(["git"], {}, None, 10)
        kill.assert_called_once()
        process.wait.assert_called_once_with(timeout=5)


if __name__ == "__main__":
    unittest.main()
