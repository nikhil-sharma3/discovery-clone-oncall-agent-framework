"""Bounded, commit-aware graph snapshots derived from cached or PostgreSQL-indexed source."""

from __future__ import annotations

import threading
from collections import OrderedDict
from pathlib import PurePosixPath
from typing import Any

from src.integrations.repository_cache import APPROVED_REPOSITORIES, RepositoryCache
from src.services.code_index.ast_extractor import extract_file_index

_SOURCE_SUFFIXES = {
    ".go",
    ".json",
    ".java",
    ".js",
    ".jsx",
    ".kt",
    ".py",
    ".proto",
    ".rs",
    ".sql",
    ".ts",
    ".tsx",
    ".toml",
    ".xml",
    ".yaml",
    ".yml",
}
_MAX_FILES = 60
_MAX_NODES = 250
_CACHE_SIZE = 8
_SNAPSHOTS: OrderedDict[tuple[str, str], dict[str, Any]] = OrderedDict()
_SNAPSHOT_LOCK = threading.Lock()


def cached_repositories(
    cache: RepositoryCache, *, index_repo: Any = None
) -> list[dict[str, str]]:
    """List local cached repositories plus any external repos indexed from GitHub MCP."""
    repos: list[dict[str, str]] = []
    seen: set[str] = set()
    for name in APPROVED_REPOSITORIES:
        try:
            if not cache._repo(name).is_dir():
                continue
            commit = cache.resolve(name, "HEAD")
        except (OSError, ValueError):
            continue
        full = "hotstar/" + name
        seen.add(full)
        repos.append(
            {"repo": full, "name": name, "commit": commit, "source": "local_cache"}
        )

    if index_repo is not None:
        try:
            for item in index_repo.list_indexed_repos():
                if item["repo"] not in seen:
                    seen.add(item["repo"])
                    repos.append(
                        {
                            "repo": item["repo"],
                            "name": item["repo"].rsplit("/", 1)[-1],
                            "commit": item["commit"],
                            "source": item.get("source_kind", "github_mcp"),
                        }
                    )
        except Exception:
            pass
    return repos


def _summarize(source: str, path: str) -> tuple[str, list[tuple[str, str]]]:
    parsed = extract_file_index(source, path)
    symbols = [
        (sym.qualified_name or sym.name, sym.doc or sym.signature)
        for sym in parsed.symbols[:12]
    ]
    return parsed.module_summary[:240], symbols


def code_index_graph(  # noqa: C901 - builds and validates the graph query result
    cache: RepositoryCache,
    repo: str,
    *,
    commit: str | None = None,
    index_repo: Any = None,
) -> dict[str, Any]:
    """Build a small source graph for one cached or PostgreSQL-indexed commit."""
    normalized = repo if "/" in repo else "hotstar/" + repo
    name = normalized.removeprefix("hotstar/")
    is_local_approved = (
        normalized.startswith("hotstar/") and name in APPROVED_REPOSITORIES
    )

    if not is_local_approved and not cache.temporary:
        if index_repo is None:
            raise ValueError("Repository is outside the approved code-index registry.")
        resolved_commit = commit or index_repo.latest_commit(normalized)
        if not resolved_commit:
            raise ValueError(f"Repository {normalized} has not been indexed yet.")
        symbols = index_repo.search_symbols(
            "", repo=normalized, commit=resolved_commit, limit=150
        )
        return _graph_from_indexed_symbols(normalized, resolved_commit, symbols)

    commit = commit or cache.resolve(name, "HEAD")
    cache_key = (normalized, commit)
    with _SNAPSHOT_LOCK:
        snapshot = _SNAPSHOTS.get(cache_key)
        if snapshot is not None:
            _SNAPSHOTS.move_to_end(cache_key)
            return snapshot

    file_paths = []
    file_listing = None
    for offset in range(0, 300, 100):
        file_listing = cache.list_files(name, commit, offset=offset, limit=100)
        file_paths.extend(file_listing["files"])
        if (
            sum(
                PurePosixPath(path).suffix.lower() in _SOURCE_SUFFIXES
                and not any(
                    part in {"vendor", "node_modules", "generated", "build"}
                    for part in path.split("/")
                )
                for path in file_paths
            )
            >= _MAX_FILES
            or file_listing["next_offset"] is None
        ):
            break
    assert file_listing is not None
    files = [
        path
        for path in file_paths
        if PurePosixPath(path).suffix.lower() in _SOURCE_SUFFIXES
        and not any(
            part in {"vendor", "node_modules", "generated", "build"}
            for part in path.split("/")
        )
    ]
    source_dirs = ("src/", "internal/", "pkg/", "cmd/", "services/", "proto/")
    files = sorted(files, key=lambda path: (not path.startswith(source_dirs), path))[
        :_MAX_FILES
    ]
    nodes: dict[str, dict[str, Any]] = {}
    edges: dict[tuple[str, str, str], dict[str, Any]] = {}

    def add_node(node_id: str, kind: str, label: str, **values: Any) -> None:
        if len(nodes) < _MAX_NODES:
            nodes.setdefault(
                node_id,
                {"id": node_id, "kind": kind, "name": label, "count": 1, **values},
            )

    def add_edge(source: str, target: str, predicate: str) -> None:
        key = (source, target, predicate)
        edges.setdefault(
            key,
            {"source": source, "target": target, "predicate": predicate, "count": 1},
        )

    root_id = "repo:" + name
    add_node(root_id, "repository", normalized, repo=normalized, commit=commit)
    for path in files:
        file_id = "file:" + path
        try:
            source, blob = cache.read_file(name, commit, path)
        except (OSError, ValueError):
            continue
        summary, symbols = _summarize(source[:100_000], path)
        add_node(
            file_id,
            "file",
            PurePosixPath(path).name,
            repo=normalized,
            path=path,
            commit=commit,
            blob=blob,
            summary=summary,
        )
        add_edge(root_id, file_id, "contains")
        for symbol_name, symbol_summary in symbols:
            symbol_id = f"symbol:{path}:{symbol_name}"
            add_node(
                symbol_id,
                "symbol",
                symbol_name,
                repo=normalized,
                path=path,
                commit=commit,
                summary=symbol_summary[:240],
            )
            if symbol_id in nodes:
                add_edge(file_id, symbol_id, "defines")
    with _SNAPSHOT_LOCK:
        _SNAPSHOTS[cache_key] = snapshot = {
            "mode": "code_index",
            "repo": normalized,
            "commit": commit,
            "indexed_files": sum(node["kind"] == "file" for node in nodes.values()),
            "total_files": file_listing["total_matches"],
            "truncated": file_listing["total_matches"] > len(files),
            "nodes": list(nodes.values()),
            "edges": list(edges.values()),
        }
        _SNAPSHOTS.move_to_end(cache_key)
        while len(_SNAPSHOTS) > _CACHE_SIZE:
            _SNAPSHOTS.popitem(last=False)
        return snapshot


def _graph_from_indexed_symbols(
    repo: str, commit: str, symbols: list[dict[str, Any]]
) -> dict[str, Any]:
    nodes: dict[str, dict[str, Any]] = {}
    edges: dict[tuple[str, str, str], dict[str, Any]] = {}
    root_id = "repo:" + repo
    nodes[root_id] = {
        "id": root_id,
        "kind": "repository",
        "name": repo,
        "count": 1,
        "repo": repo,
        "commit": commit,
    }
    for sym in symbols:
        if len(nodes) >= _MAX_NODES:
            break
        path = sym["file_path"]
        file_id = "file:" + path
        if file_id not in nodes:
            nodes[file_id] = {
                "id": file_id,
                "kind": "file",
                "name": PurePosixPath(path).name,
                "count": 1,
                "repo": repo,
                "path": path,
                "commit": commit,
            }
            edges[(root_id, file_id, "contains")] = {
                "source": root_id,
                "target": file_id,
                "predicate": "contains",
                "count": 1,
            }
        sym_id = f"symbol:{path}:{sym['qualified_name']}"
        if sym_id not in nodes and len(nodes) < _MAX_NODES:
            nodes[sym_id] = {
                "id": sym_id,
                "kind": "symbol",
                "name": sym["qualified_name"],
                "count": 1,
                "repo": repo,
                "path": path,
                "commit": commit,
                "summary": (sym.get("doc") or sym.get("signature") or "")[:240],
            }
            edges[(file_id, sym_id, "defines")] = {
                "source": file_id,
                "target": sym_id,
                "predicate": "defines",
                "count": 1,
            }
    return {
        "mode": "code_index",
        "repo": repo,
        "commit": commit,
        "indexed_files": sum(node["kind"] == "file" for node in nodes.values()),
        "total_files": sum(node["kind"] == "file" for node in nodes.values()),
        "truncated": len(nodes) >= _MAX_NODES,
        "nodes": list(nodes.values()),
        "edges": list(edges.values()),
    }
