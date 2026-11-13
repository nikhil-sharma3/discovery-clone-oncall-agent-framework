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
        self.env = {**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}
        self.git("init", "-b", "trunk")
        self.git("config", "user.name", "Fixture")
        self.git("config", "user.email", "fixture@example.invalid")
        (self.source / "config.go").write_text('package config\nvar Enabled = "old"\n')
        (self.source / "wiki").mkdir()
        (self.source / "wiki" / "notes.md").write_text("Enabled wiki example\n")
        self.old = self.commit("old fixture")
        self.git("tag", "v1")
        self.repo = "um-token-validator"
        self.cache = RepositoryCache(str(Path(self.temp.name) / "cache"), "test-pat-not-for-logging", read_only=False)
        self.cache._url = lambda repo: self.source.as_uri()
        # Real Git object/fetch operations with only the fixture's local transport
        # enabled in tests. Production permits only its hard-coded HTTPS URLs.
        real_run = subprocess.run
        self.commands = []

        def run(args, **kwargs):
            if isinstance(args, list) and args[:1] == ["git"] and "protocol.file.allow=never" in args:
                self.commands.append((list(args), dict(kwargs["env"])))
                args = ["protocol.file.allow=always" if arg == "protocol.file.allow=never" else arg for arg in args]
            return real_run(args, **kwargs)

        self.patcher = patch("src.integrations.repository_cache.subprocess.run", side_effect=run)
        self.patcher.start()
        self.addCleanup(self.patcher.stop)

    def git(self, *args):
        return (
            subprocess.check_output(
                ["git", "-c", "core.hooksPath=/dev/null", "-C", str(self.source), *args],
                env=self.env,
                stderr=subprocess.DEVNULL,
            )
            .decode()
            .strip()
        )

    def commit(self, subject):
        self.git("add", ".")
        self.git("commit", "-qm", subject + "\n\nCo-authored-by: Codex <noreply@openai.com>")
        return self.git("rev-parse", "HEAD")

    def advance(self):
        (self.source / "config.go").write_text('package config\nvar Enabled = "new"\n')
        return self.commit("new fixture")

    def branch_tip(self, branch, value):
        # Fixture upstream only; the cache never has a checked-out worktree.
        self.git("switch", "-C", branch, self.old)
        (self.source / "config.go").write_text(f'package config\nvar Enabled = "{value}"\n')
        commit = self.commit("branch fixture " + value)
        self.git("switch", "trunk")
        return commit

    def test_refresh_caches_all_branch_tips_and_new_branches_without_tags(self):
        feature = self.branch_tip("feature/proxy-v2", "feature-old")
        release = self.branch_tip("release/2026.11", "release-old")
        self.assertEqual(self.cache.refresh(self.repo), self.old)
        reader = RepositoryCache(str(self.cache.root))
        for ref in ["feature/proxy-v2", "refs/heads/feature/proxy-v2", "refs/remotes/origin/feature/proxy-v2"]:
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
        self.assertIn("feature-old", reader.read_file(self.repo, feature, "config.go")[0])

    def test_branch_collaborators_keep_their_pinned_commit_after_rewrite(self):
        old_feature = self.branch_tip("feature/proxy-v2", "feature-old")
        self.cache.refresh(self.repo)
        reader = RepositoryCache(str(self.cache.root))
        tools = {tool.name: tool for tool in create_repository_tools([], reader)}
        context = AgentRunContext()
        token = current_request_context.set(context)
        try:
            first = tools["repository_search"].invoke({"repo": self.repo, "ref": "feature/proxy-v2", "query": "Enabled"})
            self.assertIn(old_feature, first)
            new_feature = self.branch_tip("feature/proxy-v2", "feature-new")
            self.cache.refresh(self.repo, force=True)
            peer = current_request_context.set(AgentRunContext(request_state=context.request_state))
            args = {"files": [{"repo": self.repo, "ref": "feature/proxy-v2", "path": "config.go"}]}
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
                self.assertIn("feature-old", reader.read_file(self.repo, pinned, "config.go")[0])
                self.assertIn("feature-old", reader.search(self.repo, pinned, "Enabled"))
                self.assertEqual(reader.list_files(self.repo, pinned, pattern="*.go")["files"], ["config.go"])
                self.assertIn("feature-old", reader.diff(self.repo, self.old, pinned, "config.go"))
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
        blocked_ref = self.cache._repo(self.repo) / "refs/remotes/origin/feature/proxy-v2.lock"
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
        self.assertIn('"old"', self.cache.read_file(self.repo, self.old, "config.go")[0])
        self.assertIn('"new"', self.cache.read_file(self.repo, new, "config.go")[0])
        self.assertFalse((self.cache._repo(self.repo) / "config.go").exists())
        self.assertEqual(self.cache.resolve(self.repo, "v1"), self.old)

    def test_uncached_historical_sha_is_fetched_without_changing_default(self):
        new = self.advance()
        self.cache.resolve(self.repo)
        self.assertEqual(self.cache.resolve(self.repo, self.old), self.old)
        self.assertEqual(self.cache.resolve(self.repo), new)
        self.assertIn('"old"', self.cache.read_file(self.repo, self.old, "config.go")[0])

    def test_concurrent_refreshes_and_historical_reads_do_not_switch_each_other(self):
        self.cache.resolve(self.repo)
        new = self.advance()

        def action(i):
            if i % 2:
                return self.cache.refresh(self.repo, force=True)
            return self.cache.read_file(self.repo, self.old, "config.go")[0]

        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(action, range(12)))
        self.assertTrue(all(value == new if i % 2 else '"old"' in value for i, value in enumerate(results)))

    def test_investigation_pins_search_read_and_collaborators_across_refresh(self):
        tools = {t.name: t for t in create_repository_tools([], self.cache)}
        context = AgentRunContext()
        token = current_request_context.set(context)
        try:
            first = tools["repository_search"].invoke({"repo": self.repo, "query": "Enabled"})
            self.assertIn(self.old, first)
            self.assertNotIn("wiki/notes.md", first)
            new = self.advance()
            self.cache.refresh(self.repo, force=True)
            peer_token = current_request_context.set(AgentRunContext(request_state=context.request_state))
            try:
                old_read = tools["repository_read_files"].invoke({"files": [{"repo": self.repo, "path": "config.go"}]})
                self.assertIn('"old"', old_read)
                self.assertIn("/blob/" + self.old + "/", old_read)
            finally:
                current_request_context.reset(peer_token)
            another_token = current_request_context.set(AgentRunContext())
            try:
                fresh = tools["repository_read_files"].invoke({"files": [{"repo": self.repo, "path": "config.go"}]})
                self.assertIn('"new"', fresh)
                self.assertIn(new, fresh)
            finally:
                current_request_context.reset(another_token)
        finally:
            current_request_context.reset(token)

    def test_local_no_matches_does_not_call_remote_search(self):
        remote = Mock()
        remote.name = "github_search_code"
        tools = {t.name: t for t in create_repository_tools([remote], self.cache)}
        token = current_request_context.set(AgentRunContext())
        try:
            result = tools["repository_search"].invoke({"repo": self.repo, "query": "does-not-exist"})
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
            self.assertIn("confirmed missing file", tools["repository_read_files"].invoke(args))
            self.assertIn("confirmed missing file", tools["repository_read_files"].invoke(args))
            remote.assert_not_called()
        finally:
            current_request_context.reset(token)

    def test_historical_search_and_wiki_paths_use_selected_revision(self):
        new = self.advance()
        self.cache.resolve(self.repo)
        old = self.cache.resolve(self.repo, self.old)
        self.assertIn('"old"', self.cache.search(self.repo, old, "Enabled", "config.go"))
        self.assertNotIn('"new"', self.cache.search(self.repo, old, "Enabled", "config.go"))
        self.assertIn("wiki/notes.md", self.cache.search(self.repo, new, "Enabled", "wiki"))

    def test_paths_refs_and_repositories_cannot_escape_cache(self):
        for path in ["../secret", "/etc/passwd", "app/../../secret", ".git/config", "a\\b"]:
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
            with self.subTest(operation=operation), self.assertRaises(RepositoryCacheError):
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
        for verb in ["fetch", "init", "ls-remote"]:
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
        self.assertEqual(reader.list_files(self.repo, new, path="wiki")["files"], ["wiki/notes.md"])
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
            listing = tools["repository_list_files"].invoke({"repo": self.repo, "pattern": "*.go"})
            self.assertIn(self.old, listing)
            self.advance()
            self.cache.refresh(self.repo, force=True)
            diff = tools["repository_diff"].invoke({"repo": self.repo, "base_ref": self.old})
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
        self.assertFalse(any("fetch" in args for args, _ in self.commands[commands_before:]))

    def test_real_clone_fetch_and_failure_update_metrics(self):
        from prometheus_client import REGISTRY

        def value(operation, status):
            return (
                REGISTRY.get_sample_value(
                    "oncall_agent_repository_cache_refresh_total", {"operation": operation, "status": status}
                )
                or 0
            )

        clone, fetch, failed = value("clone", "success"), value("fetch", "success"), value("clone", "error")
        self.cache.resolve(self.repo)
        self.cache.refresh(self.repo, force=True)
        with patch.object(self.cache, "_url", return_value=(Path(self.temp.name) / "missing").as_uri()):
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
        self.assertNotIn(self.cache._token, (self.cache._repo(self.repo) / "config").read_text())

    def test_config_enables_cache_with_pat_without_exposing_secret_in_repr(self):
        with settings_env({"GITHUB_PAT": "test-pat-secret"}, clear=True):
            config = Config.load()
        self.assertTrue(config.repository_cache_enabled)
        self.assertNotIn("test-pat-secret", repr(config))
        self.assertEqual(len(APPROVED_REPOSITORIES), 28)

    def test_historical_warming_coalesces_and_preserves_other_readers_and_fetch_head(self):
        from src.integrations.repository_revision_warmer import RepositoryRevisionWarmer

        head = self.advance()
        self.cache.refresh(self.repo)
        reader = RepositoryCache(str(self.cache.root), read_only=True)
        before = (self.cache._repo(self.repo) / "FETCH_HEAD").read_text()
        with self.assertRaises(RepositoryCacheError):
            reader.resolve(self.repo, self.old)
        warmer = RepositoryRevisionWarmer(self.cache)
        self.addCleanup(self.cache.close)
        actual_popen = subprocess.Popen
        fetches = []

        def fixture_popen(args, **kwargs):
            if isinstance(args, list) and "protocol.file.allow=never" in args:
                args = ["protocol.file.allow=always" if arg == "protocol.file.allow=never" else arg for arg in args]
                if "--no-write-fetch-head" in args:
                    fetches.append(args)
            return actual_popen(args, **kwargs)

        with patch("src.integrations.repository_cache.subprocess.Popen", side_effect=fixture_popen):
            with ThreadPoolExecutor(max_workers=4) as pool:
                results = list(pool.map(lambda _: warmer.ensure(self.repo, self.old, {}), range(4)))
        self.assertEqual(len(results), 4)
        self.assertEqual(len(fetches), 1)
        self.assertEqual(reader.resolve(self.repo), head)
        self.assertEqual((self.cache._repo(self.repo) / "FETCH_HEAD").read_text(), before)
        self.assertIn('Enabled = "old"', reader.read_file(self.repo, self.old, "config.go")[0])
        self.assertIn('Enabled = "new"', reader.read_file(self.repo, head, "config.go")[0])
        self.assertTrue((self.cache._repo(self.repo) / "refs/cache/commits" / self.old).exists())

    def test_warming_never_runs_in_readonly_reader_and_stops_at_disk_admission(self):
        from src.integrations.repository_revision_warmer import RepositoryRevisionWarmer

        reader = RepositoryCache(str(self.cache.root), read_only=True)
        with self.assertRaisesRegex(RepositoryCacheError, "sync writer"):
            RepositoryRevisionWarmer(reader).warm(self.repo, self.old)
        with patch("src.integrations.repository_revision_warmer.cache_bytes", return_value=10**12):
            with self.assertRaisesRegex(RepositoryCacheError, "disk admission"):
                RepositoryRevisionWarmer(self.cache).warm(self.repo, "f" * 40)

    def test_warming_caps_query_queue_and_retained_revisions(self):
        from src.integrations.repository_revision_warmer import RepositoryRevisionWarmer

        warmer = RepositoryRevisionWarmer(self.cache, max_per_query=1, wait_seconds=0)
        warmer._thread = Mock()  # Leave queue pending to exercise admission bounds.
        state = {}
        with self.assertRaisesRegex(RepositoryCacheError, "pending"):
            warmer.ensure(self.repo, "a" * 40, state)
        with self.assertRaisesRegex(RepositoryCacheError, "pending"):
            warmer.ensure(self.repo, "a" * 40, state)
        self.assertEqual(warmer._queue.qsize(), 1)
        with self.assertRaisesRegex(RepositoryCacheError, "investigation"):
            warmer.ensure(self.repo, "b" * 40, state)
        for digit in "bcdef01":
            with self.assertRaisesRegex(RepositoryCacheError, "pending"):
                warmer.ensure(self.repo, digit * 40, {})
        with self.assertRaisesRegex(RepositoryCacheError, "queue is full"):
            warmer.ensure(self.repo, "2" * 40, {})
        retained = self.cache._repo(self.repo) / "refs/cache/commits"
        retained.mkdir(parents=True)
        (retained / self.old).write_text(self.old + "\n")
        with self.assertRaisesRegex(RepositoryCacheError, "commit cap"):
            RepositoryRevisionWarmer(self.cache, max_commits=1).warm(self.repo, "f" * 40)

    def test_warming_cancels_fetch_when_disk_monitor_trips(self):
        process = Mock(pid=12345)
        process.poll.return_value = None
        with patch("src.integrations.repository_cache.subprocess.Popen", return_value=process):
            with patch("src.integrations.repository_revision_warmer.cache_bytes", return_value=100):
                with patch("src.integrations.repository_cache.os.killpg") as kill:
                    with self.assertRaisesRegex(RepositoryCacheError, "monitored disk"):
                        self.cache._bounded_fetch(["git"], {}, None, 10)
        kill.assert_called_once()
        process.wait.assert_called_once_with(timeout=5)


if __name__ == "__main__":
    unittest.main()
