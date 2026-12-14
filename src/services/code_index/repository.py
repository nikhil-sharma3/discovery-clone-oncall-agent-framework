"""PostgreSQL-backed incremental AST code index for local and GitHub MCP repos."""

from __future__ import annotations

import logging
import re
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import PurePosixPath
from typing import Any, Iterator

from sqlalchemy import text
from sqlalchemy.orm import Session

from src.integrations.repository_cache import APPROVED_REPOSITORIES, RepositoryCache
from src.services.code_index.ast_extractor import (
    FileIndexResult,
    detect_language,
    extract_file_index,
    git_blob_sha,
)

logger = logging.getLogger(__name__)

_INDEXABLE_SUFFIXES = frozenset(
    {
        ".go",
        ".py",
        ".pyi",
        ".js",
        ".mjs",
        ".cjs",
        ".jsx",
        ".ts",
        ".mts",
        ".cts",
        ".tsx",
        ".java",
        ".kt",
        ".kts",
        ".rs",
        ".c",
        ".h",
        ".cc",
        ".cpp",
        ".cxx",
        ".hpp",
        ".cs",
        ".rb",
        ".php",
        ".scala",
        ".swift",
        ".proto",
        ".graphql",
        ".gql",
        ".sql",
        ".sh",
        ".bash",
        ".tf",
        ".hcl",
        ".lua",
        ".ex",
        ".exs",
        ".dart",
        ".zig",
    }
)
_EXCLUDED_DIR_PARTS = frozenset(
    {
        "vendor",
        "node_modules",
        "generated",
        "build",
        "dist",
        "target",
        ".git",
        "__pycache__",
        ".venv",
        "venv",
    }
)
_MAX_INDEXABLE_FILE_CHARS = 512_000
_MAX_REMOTE_BLOB_CACHE_ROWS = 4_000
_KEEP_COMMITS_PER_REPO = 5

_SCHEMA_DDL = (
    """
    CREATE TABLE IF NOT EXISTS code_index_commits (
        repo          TEXT NOT NULL,
        commit_sha    TEXT NOT NULL,
        source_kind   TEXT NOT NULL DEFAULT 'local_cache',
        indexer       TEXT NOT NULL DEFAULT 'treesitter',
        status        TEXT NOT NULL DEFAULT 'ready',
        file_count    INTEGER NOT NULL DEFAULT 0,
        indexed_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
        error         TEXT,
        PRIMARY KEY (repo, commit_sha)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS code_commit_files (
        repo          TEXT NOT NULL,
        commit_sha    TEXT NOT NULL,
        file_path     TEXT NOT NULL,
        blob_sha      TEXT NOT NULL,
        language      TEXT NOT NULL DEFAULT 'text',
        module_summary TEXT NOT NULL DEFAULT '',
        PRIMARY KEY (repo, commit_sha, file_path)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_code_commit_files_blob
        ON code_commit_files (repo, blob_sha)
    """,
    """
    CREATE TABLE IF NOT EXISTS code_symbols (
        repo           TEXT NOT NULL,
        blob_sha       TEXT NOT NULL,
        symbol_id      TEXT NOT NULL,
        name           TEXT NOT NULL,
        qualified_name TEXT NOT NULL,
        kind           TEXT NOT NULL,
        signature      TEXT NOT NULL,
        doc            TEXT NOT NULL DEFAULT '',
        start_line     INTEGER NOT NULL,
        end_line       INTEGER NOT NULL,
        language       TEXT NOT NULL DEFAULT 'text',
        indexer        TEXT NOT NULL DEFAULT 'treesitter',
        PRIMARY KEY (repo, blob_sha, symbol_id, start_line)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_code_symbols_name
        ON code_symbols (repo, lower(name))
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_code_symbols_global_name
        ON code_symbols (lower(name))
    """,
    """
    CREATE TABLE IF NOT EXISTS code_calls (
        repo          TEXT NOT NULL,
        blob_sha      TEXT NOT NULL,
        caller_symbol TEXT NOT NULL,
        callee_name   TEXT NOT NULL,
        line          INTEGER NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_code_calls_callee
        ON code_calls (repo, lower(callee_name))
    """,
    """
    CREATE TABLE IF NOT EXISTS code_imports (
        repo          TEXT NOT NULL,
        blob_sha      TEXT NOT NULL,
        imported_path TEXT NOT NULL,
        alias         TEXT NOT NULL DEFAULT ''
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_code_imports_path
        ON code_imports (repo, lower(imported_path))
    """,
    """
    CREATE TABLE IF NOT EXISTS code_remote_blobs (
        repo       TEXT NOT NULL,
        blob_sha   TEXT NOT NULL,
        file_path  TEXT NOT NULL,
        content    TEXT NOT NULL,
        size_chars INTEGER NOT NULL,
        cached_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
        PRIMARY KEY (repo, blob_sha)
    )
    """,
)


def normalize_repo_name(repo: str) -> str:
    """Normalize any repo identifier (``owner/repo``, GitHub URL, or Hotstar slug)."""
    cleaned = str(repo or "").strip()
    cleaned = re.sub(r"^https?://github\.com/", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"^github\.com/", "", cleaned, flags=re.IGNORECASE)
    cleaned = cleaned.removesuffix(".git").strip("/")
    if not cleaned:
        return ""
    if "/" not in cleaned:
        return f"hotstar/{cleaned}"
    parts = [part for part in cleaned.split("/") if part]
    if len(parts) >= 2:
        return f"{parts[0]}/{parts[1]}"
    return cleaned


def is_indexable_path(file_path: str) -> bool:
    if not file_path or file_path.startswith("/"):
        return False
    parts = file_path.split("/")
    if any(part in _EXCLUDED_DIR_PARTS for part in parts[:-1]):
        return False
    suffix = PurePosixPath(file_path).suffix.lower()
    return suffix in _INDEXABLE_SUFFIXES


class CodeIndexRepository:
    """Incremental, commit-aware AST index stored in PostgreSQL for local and remote repos."""

    def __init__(self, session_factory) -> None:
        self.session_factory = session_factory
        self._schema_ready = False
        self._schema_lock = threading.Lock()

    @contextmanager
    def _session(self) -> Iterator[Session]:
        session = self.session_factory()
        try:
            yield session
        finally:
            session.close()

    @contextmanager
    def _transaction(self) -> Iterator[Session]:
        with self._session() as session:
            try:
                yield session
                session.commit()
            except Exception:
                session.rollback()
                raise

    def ensure_schema(self) -> None:
        if self._schema_ready:
            return
        with self._schema_lock:
            if self._schema_ready:
                return
            with self._transaction() as session:
                for stmt in _SCHEMA_DDL:
                    session.execute(text(stmt))
            self._schema_ready = True

    def _try_advisory_lock(self, session: Session, lock_name: str) -> bool:
        try:
            locked = session.execute(
                text("SELECT pg_try_advisory_xact_lock(hashtext(:key))"),
                {"key": lock_name},
            ).scalar()
            return bool(locked)
        except Exception:
            # Non-Postgres test backends (e.g. SQLite) do not have pg_try_advisory_xact_lock.
            return True

    def _persist_parsed_blob(
        self,
        session: Session,
        *,
        repo: str,
        blob_sha: str,
        file_path: str,
        parsed: FileIndexResult,
        store_remote_content: str | None = None,
    ) -> None:
        session.execute(
            text("DELETE FROM code_symbols WHERE repo = :repo AND blob_sha = :blob"),
            {"repo": repo, "blob": blob_sha},
        )
        session.execute(
            text("DELETE FROM code_calls WHERE repo = :repo AND blob_sha = :blob"),
            {"repo": repo, "blob": blob_sha},
        )
        session.execute(
            text("DELETE FROM code_imports WHERE repo = :repo AND blob_sha = :blob"),
            {"repo": repo, "blob": blob_sha},
        )
        if parsed.symbols:
            session.execute(
                text(
                    """
                    INSERT INTO code_symbols (
                        repo, blob_sha, symbol_id, name, qualified_name,
                        kind, signature, doc, start_line, end_line, language, indexer
                    ) VALUES (
                        :repo, :blob_sha, :symbol_id, :name, :qualified_name,
                        :kind, :signature, :doc, :start_line, :end_line, :language, :indexer
                    ) ON CONFLICT DO NOTHING
                    """
                ),
                [
                    {
                        "repo": repo,
                        "blob_sha": blob_sha,
                        "symbol_id": sym.symbol_id,
                        "name": sym.name,
                        "qualified_name": sym.qualified_name,
                        "kind": sym.kind,
                        "signature": sym.signature,
                        "doc": sym.doc,
                        "start_line": sym.start_line,
                        "end_line": sym.end_line,
                        "language": parsed.language,
                        "indexer": parsed.indexer,
                    }
                    for sym in parsed.symbols
                ],
            )
        if parsed.calls:
            session.execute(
                text(
                    """
                    INSERT INTO code_calls (
                        repo, blob_sha, caller_symbol, callee_name, line
                    ) VALUES (
                        :repo, :blob_sha, :caller_symbol, :callee_name, :line
                    )
                    """
                ),
                [
                    {
                        "repo": repo,
                        "blob_sha": blob_sha,
                        "caller_symbol": call.caller_symbol,
                        "callee_name": call.callee_name,
                        "line": call.line,
                    }
                    for call in parsed.calls
                ],
            )
        if parsed.imports:
            session.execute(
                text(
                    """
                    INSERT INTO code_imports (
                        repo, blob_sha, imported_path, alias
                    ) VALUES (
                        :repo, :blob_sha, :imported_path, :alias
                    )
                    """
                ),
                [
                    {
                        "repo": repo,
                        "blob_sha": blob_sha,
                        "imported_path": imp.imported_path,
                        "alias": imp.alias,
                    }
                    for imp in parsed.imports
                ],
            )
        if (
            store_remote_content is not None
            and len(store_remote_content) <= _MAX_INDEXABLE_FILE_CHARS
        ):
            session.execute(
                text(
                    """
                    INSERT INTO code_remote_blobs (
                        repo, blob_sha, file_path, content, size_chars, cached_at
                    ) VALUES (
                        :repo, :blob_sha, :file_path, :content, :size_chars, :now
                    )
                    ON CONFLICT (repo, blob_sha) DO UPDATE
                    SET file_path = EXCLUDED.file_path,
                        cached_at = EXCLUDED.cached_at
                    """
                ),
                {
                    "repo": repo,
                    "blob_sha": blob_sha,
                    "file_path": file_path,
                    "content": store_remote_content,
                    "size_chars": len(store_remote_content),
                    "now": datetime.now(timezone.utc),
                },
            )

    def index_local_commit(
        self,
        cache: RepositoryCache,
        repo: str,
        commit: str | None = None,
        *,
        max_files: int = 3000,
    ) -> dict[str, Any]:
        """Incrementally index one local RepositoryCache commit (only parses new Git blobs)."""
        self.ensure_schema()
        normalized = normalize_repo_name(repo)
        slug = normalized.removeprefix("hotstar/")
        commit_sha = commit or cache.resolve(slug, "HEAD")

        with self._transaction() as session:
            existing = session.execute(
                text(
                    "SELECT status, file_count FROM code_index_commits "
                    "WHERE repo = :repo AND commit_sha = :commit"
                ),
                {"repo": normalized, "commit": commit_sha},
            ).first()
            if existing and existing.status == "ready":
                return {
                    "repo": normalized,
                    "commit": commit_sha,
                    "status": "cached",
                    "files_total": int(existing.file_count),
                    "blobs_parsed": 0,
                }
            if not self._try_advisory_lock(
                session, f"code_index:{normalized}:{commit_sha}"
            ):
                return {
                    "repo": normalized,
                    "commit": commit_sha,
                    "status": "locked_by_other_worker",
                    "blobs_parsed": 0,
                }

            # List (file_path, blob_sha) straight from Git objects without checkout.
            raw_tree = cache._run(slug, "ls-tree", "-r", "-z", commit_sha)
            entries: list[tuple[str, str]] = []
            for item in raw_tree.split(b"\x00"):
                if not item or b"\t" not in item:
                    continue
                meta, path_bytes = item.split(b"\t", 1)
                parts = meta.decode("ascii", errors="ignore").split()
                if len(parts) < 3 or parts[1] != "blob":
                    continue
                file_path = path_bytes.decode("utf-8", errors="replace")
                if not is_indexable_path(file_path):
                    continue
                entries.append((file_path, parts[2]))
                if len(entries) >= max_files:
                    break

            all_blobs = {blob for _, blob in entries}
            known_blobs: set[str] = set()
            if all_blobs:
                rows = session.execute(
                    text(
                        "SELECT DISTINCT blob_sha FROM code_commit_files WHERE repo = :repo"
                    ),
                    {"repo": normalized},
                ).scalars()
                known_blobs = set(rows) & all_blobs

            blobs_parsed = 0
            file_rows: list[dict[str, Any]] = []
            parsed_summaries: dict[str, tuple[str, str]] = {}
            for file_path, blob_sha in entries:
                lang = detect_language(file_path)
                summary = ""
                if blob_sha not in known_blobs and blob_sha not in parsed_summaries:
                    try:
                        source, _ = cache.read_file(slug, commit_sha, file_path)
                    except (OSError, ValueError):
                        continue
                    if len(source) > _MAX_INDEXABLE_FILE_CHARS:
                        continue
                    parsed = extract_file_index(source, file_path)
                    self._persist_parsed_blob(
                        session,
                        repo=normalized,
                        blob_sha=blob_sha,
                        file_path=file_path,
                        parsed=parsed,
                    )
                    parsed_summaries[blob_sha] = (
                        parsed.language,
                        parsed.module_summary,
                    )
                    blobs_parsed += 1
                if blob_sha in parsed_summaries:
                    lang, summary = parsed_summaries[blob_sha]
                file_rows.append(
                    {
                        "repo": normalized,
                        "commit_sha": commit_sha,
                        "file_path": file_path,
                        "blob_sha": blob_sha,
                        "language": lang,
                        "module_summary": summary,
                    }
                )

            session.execute(
                text(
                    "DELETE FROM code_commit_files WHERE repo = :repo AND commit_sha = :commit"
                ),
                {"repo": normalized, "commit": commit_sha},
            )
            if file_rows:
                session.execute(
                    text(
                        """
                        INSERT INTO code_commit_files (
                            repo, commit_sha, file_path, blob_sha, language, module_summary
                        ) VALUES (
                            :repo, :commit_sha, :file_path, :blob_sha, :language, :module_summary
                        ) ON CONFLICT DO NOTHING
                        """
                    ),
                    file_rows,
                )

            session.execute(
                text(
                    """
                    INSERT INTO code_index_commits (
                        repo, commit_sha, source_kind, indexer, status, file_count, indexed_at, error
                    ) VALUES (
                        :repo, :commit, 'local_cache', 'treesitter', 'ready', :file_count, :now, NULL
                    )
                    ON CONFLICT (repo, commit_sha) DO UPDATE
                    SET status = 'ready',
                        file_count = EXCLUDED.file_count,
                        indexed_at = EXCLUDED.indexed_at,
                        error = NULL
                    """
                ),
                {
                    "repo": normalized,
                    "commit": commit_sha,
                    "file_count": len(file_rows),
                    "now": datetime.now(timezone.utc),
                },
            )
            self._prune_old_commits(session, normalized)

        logger.info(
            "[code_index] indexed repo=%s commit=%s files=%d new_blobs=%d",
            normalized,
            commit_sha[:12],
            len(file_rows),
            blobs_parsed,
        )
        return {
            "repo": normalized,
            "commit": commit_sha,
            "status": "indexed",
            "files_total": len(file_rows),
            "blobs_parsed": blobs_parsed,
        }

    def ingest_remote_file(
        self,
        *,
        repo: str,
        file_path: str,
        content: str,
        ref: str = "HEAD",
        blob_sha: str | None = None,
        source_kind: str = "github_mcp",
    ) -> dict[str, Any] | None:
        """Passively index a file fetched from GitHub MCP / REST for any repository."""
        normalized = normalize_repo_name(repo)
        file_path = str(file_path or "").strip().lstrip("/")
        if (
            not normalized
            or not file_path
            or not content
            or len(content) > _MAX_INDEXABLE_FILE_CHARS
            or not is_indexable_path(file_path)
        ):
            return None
        self.ensure_schema()
        commit_key = str(ref or "HEAD").strip()[:120] or "HEAD"
        resolved_blob = (blob_sha or "").strip() or git_blob_sha(content)
        parsed = extract_file_index(content, file_path)

        with self._transaction() as session:
            already_indexed = session.execute(
                text(
                    "SELECT 1 FROM code_symbols WHERE repo = :repo AND blob_sha = :blob LIMIT 1"
                ),
                {"repo": normalized, "blob": resolved_blob},
            ).first()
            if not already_indexed:
                self._persist_parsed_blob(
                    session,
                    repo=normalized,
                    blob_sha=resolved_blob,
                    file_path=file_path,
                    parsed=parsed,
                    store_remote_content=content,
                )
            else:
                # Refresh remote blob cache timestamp so read_symbol can serve it locally.
                session.execute(
                    text(
                        """
                        INSERT INTO code_remote_blobs (
                            repo, blob_sha, file_path, content, size_chars, cached_at
                        ) VALUES (
                            :repo, :blob_sha, :file_path, :content, :size_chars, :now
                        )
                        ON CONFLICT (repo, blob_sha) DO UPDATE
                        SET cached_at = EXCLUDED.cached_at
                        """
                    ),
                    {
                        "repo": normalized,
                        "blob_sha": resolved_blob,
                        "file_path": file_path,
                        "content": content,
                        "size_chars": len(content),
                        "now": datetime.now(timezone.utc),
                    },
                )

            session.execute(
                text(
                    """
                    INSERT INTO code_commit_files (
                        repo, commit_sha, file_path, blob_sha, language, module_summary
                    ) VALUES (
                        :repo, :commit, :file_path, :blob, :language, :summary
                    )
                    ON CONFLICT (repo, commit_sha, file_path) DO UPDATE
                    SET blob_sha = EXCLUDED.blob_sha,
                        language = EXCLUDED.language,
                        module_summary = EXCLUDED.module_summary
                    """
                ),
                {
                    "repo": normalized,
                    "commit": commit_key,
                    "file_path": file_path,
                    "blob": resolved_blob,
                    "language": parsed.language,
                    "summary": parsed.module_summary,
                },
            )
            session.execute(
                text(
                    """
                    INSERT INTO code_index_commits (
                        repo, commit_sha, source_kind, indexer, status, file_count, indexed_at
                    ) VALUES (
                        :repo, :commit, :source_kind, :indexer, 'ready',
                        (SELECT count(*) FROM code_commit_files WHERE repo = :repo AND commit_sha = :commit),
                        :now
                    )
                    ON CONFLICT (repo, commit_sha) DO UPDATE
                    SET file_count = (
                            SELECT count(*) FROM code_commit_files
                            WHERE repo = :repo AND commit_sha = :commit
                        ),
                        indexed_at = EXCLUDED.indexed_at
                    """
                ),
                {
                    "repo": normalized,
                    "commit": commit_key,
                    "source_kind": source_kind,
                    "indexer": parsed.indexer,
                    "now": datetime.now(timezone.utc),
                },
            )

        return {
            "repo": normalized,
            "commit": commit_key,
            "file_path": file_path,
            "blob_sha": resolved_blob,
            "language": parsed.language,
            "symbols_indexed": len(parsed.symbols),
            "calls_indexed": len(parsed.calls),
        }

    def _prune_old_commits(self, session: Session, repo: str) -> None:
        old_commits = (
            session.execute(
                text(
                    """
                    SELECT commit_sha FROM code_index_commits
                    WHERE repo = :repo AND source_kind = 'local_cache'
                    ORDER BY indexed_at DESC
                    OFFSET :keep
                    """
                ),
                {"repo": repo, "keep": _KEEP_COMMITS_PER_REPO},
            )
            .scalars()
            .all()
        )
        if not old_commits:
            return
        for sha in old_commits:
            session.execute(
                text(
                    "DELETE FROM code_commit_files WHERE repo = :repo AND commit_sha = :commit"
                ),
                {"repo": repo, "commit": sha},
            )
            session.execute(
                text(
                    "DELETE FROM code_index_commits WHERE repo = :repo AND commit_sha = :commit"
                ),
                {"repo": repo, "commit": sha},
            )
        # Clean orphaned blobs no longer referenced by any tracked commit.
        for table in (
            "code_symbols",
            "code_calls",
            "code_imports",
            "code_remote_blobs",
        ):
            session.execute(
                text(
                    f"""
                    DELETE FROM {table} AS t
                    WHERE t.repo = :repo
                      AND NOT EXISTS (
                          SELECT 1 FROM code_commit_files AS f
                          WHERE f.repo = t.repo AND f.blob_sha = t.blob_sha
                      )
                    """
                ),
                {"repo": repo},
            )

    def latest_commit(self, repo: str) -> str | None:
        self.ensure_schema()
        normalized = normalize_repo_name(repo)
        with self._session() as session:
            return session.execute(
                text(
                    """
                    SELECT commit_sha FROM code_index_commits
                    WHERE repo = :repo AND status = 'ready'
                    ORDER BY indexed_at DESC
                    LIMIT 1
                    """
                ),
                {"repo": normalized},
            ).scalar()

    def search_symbols(
        self,
        query: str,
        *,
        repo: str | None = None,
        commit: str | None = None,
        kind: str | None = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        """Search AST-indexed symbols across local and GitHub MCP repositories."""
        self.ensure_schema()
        needle = str(query or "").strip().casefold()
        if not needle:
            return []
        limit = max(1, min(int(limit), 50))
        normalized_repo = normalize_repo_name(repo) if repo else None
        resolved_commit = commit or (
            self.latest_commit(normalized_repo) if normalized_repo else None
        )

        params: dict[str, Any] = {
            "exact": needle,
            "prefix": f"{needle}%",
            "pattern": f"%{needle}%",
            "limit": limit,
        }
        where_clauses = [
            "(lower(s.name) LIKE :pattern OR lower(s.qualified_name) LIKE :pattern OR lower(s.signature) LIKE :pattern)"
        ]
        if normalized_repo:
            where_clauses.append("f.repo = :repo")
            params["repo"] = normalized_repo
        if resolved_commit:
            where_clauses.append("f.commit_sha = :commit")
            params["commit"] = resolved_commit
        else:
            # Restrict to each repo's newest indexed commit when searching globally.
            where_clauses.append(
                """
                f.commit_sha = (
                    SELECT c.commit_sha FROM code_index_commits c
                    WHERE c.repo = f.repo AND c.status = 'ready'
                    ORDER BY c.indexed_at DESC LIMIT 1
                )
                """
            )
        if kind:
            where_clauses.append("lower(s.kind) = :kind")
            params["kind"] = kind.strip().casefold()

        sql = f"""
            SELECT
                f.repo, f.commit_sha, f.file_path, s.blob_sha,
                s.name, s.qualified_name, s.kind, s.signature, s.doc,
                s.start_line, s.end_line, s.language
            FROM code_symbols s
            JOIN code_commit_files f
              ON f.repo = s.repo AND f.blob_sha = s.blob_sha
            WHERE {" AND ".join(where_clauses)}
            ORDER BY
                CASE
                    WHEN lower(s.name) = :exact THEN 0
                    WHEN lower(s.qualified_name) = :exact THEN 1
                    WHEN lower(s.name) LIKE :prefix THEN 2
                    ELSE 3
                END,
                f.repo, f.file_path, s.start_line
            LIMIT :limit
        """
        with self._session() as session:
            rows = session.execute(text(sql), params).mappings().all()
        return [dict(row) for row in rows]

    def find_callers(
        self,
        callee_name: str,
        *,
        repo: str | None = None,
        commit: str | None = None,
        limit: int = 25,
    ) -> list[dict[str, Any]]:
        """Find call sites referencing ``callee_name`` across indexed repos."""
        self.ensure_schema()
        needle = str(callee_name or "").strip().casefold()
        if not needle:
            return []
        limit = max(1, min(int(limit), 50))
        normalized_repo = normalize_repo_name(repo) if repo else None
        resolved_commit = commit or (
            self.latest_commit(normalized_repo) if normalized_repo else None
        )

        params: dict[str, Any] = {
            "exact": needle,
            "suffix": f"%.{needle}",
            "limit": limit,
        }
        where_clauses = [
            "(lower(c.callee_name) = :exact OR lower(c.callee_name) LIKE :suffix)"
        ]
        if normalized_repo:
            where_clauses.append("f.repo = :repo")
            params["repo"] = normalized_repo
        if resolved_commit:
            where_clauses.append("f.commit_sha = :commit")
            params["commit"] = resolved_commit
        else:
            where_clauses.append(
                """
                f.commit_sha = (
                    SELECT ic.commit_sha FROM code_index_commits ic
                    WHERE ic.repo = f.repo AND ic.status = 'ready'
                    ORDER BY ic.indexed_at DESC LIMIT 1
                )
                """
            )

        sql = f"""
            SELECT
                f.repo, f.commit_sha, f.file_path, c.caller_symbol,
                c.callee_name, c.line
            FROM code_calls c
            JOIN code_commit_files f
              ON f.repo = c.repo AND f.blob_sha = c.blob_sha
            WHERE {" AND ".join(where_clauses)}
            ORDER BY f.repo, f.file_path, c.line
            LIMIT :limit
        """
        with self._session() as session:
            rows = session.execute(text(sql), params).mappings().all()
        return [dict(row) for row in rows]

    def read_remote_blob(self, repo: str, blob_sha: str) -> str | None:
        self.ensure_schema()
        normalized = normalize_repo_name(repo)
        with self._session() as session:
            return session.execute(
                text(
                    "SELECT content FROM code_remote_blobs "
                    "WHERE repo = :repo AND blob_sha = :blob"
                ),
                {"repo": normalized, "blob": blob_sha},
            ).scalar()

    def list_indexed_repos(self) -> list[dict[str, Any]]:
        self.ensure_schema()
        with self._session() as session:
            rows = (
                session.execute(
                    text(
                        """
                    SELECT DISTINCT ON (repo)
                        repo, commit_sha, source_kind, indexer, file_count, indexed_at
                    FROM code_index_commits
                    WHERE status = 'ready'
                    ORDER BY repo, indexed_at DESC
                    """
                    )
                )
                .mappings()
                .all()
            )
        return [
            {
                "repo": row["repo"],
                "commit": row["commit_sha"],
                "source_kind": row["source_kind"],
                "indexer": row["indexer"],
                "file_count": int(row["file_count"]),
                "indexed_at": row["indexed_at"].isoformat()
                if row["indexed_at"]
                else None,
            }
            for row in rows
        ]


class BackgroundCodeIndexer:
    """Low-priority daemon worker that incrementally indexes local RepositoryCache commits."""

    def __init__(
        self,
        cache: RepositoryCache,
        index_repo: CodeIndexRepository,
        *,
        interval_seconds: int = 180,
    ) -> None:
        self._cache = cache
        self._index_repo = index_repo
        self._interval = max(30, int(interval_seconds))
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread is not None:
            return
        self._index_repo.ensure_schema()

        def loop() -> None:
            while not self._stop.is_set():
                for repo in APPROVED_REPOSITORIES:
                    if self._stop.is_set():
                        return
                    try:
                        if not self._cache._repo(repo).is_dir():
                            continue
                        self._index_repo.index_local_commit(self._cache, repo)
                    except Exception as exc:
                        logger.debug(
                            "[code_index] background index skipped repo=hotstar/%s: %s",
                            repo,
                            exc,
                        )
                self._stop.wait(self._interval)

        self._thread = threading.Thread(
            target=loop, name="code-ast-indexer", daemon=True
        )
        self._thread.start()

    def close(self) -> None:
        self._stop.set()
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join(timeout=5)
