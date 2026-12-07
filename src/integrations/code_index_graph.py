"""Bounded, commit-aware graph snapshots derived directly from cached source."""

from __future__ import annotations

import ast
import re
import threading
from collections import OrderedDict
from pathlib import PurePosixPath
from typing import Any

from src.integrations.repository_cache import APPROVED_REPOSITORIES, RepositoryCache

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
_DECLARATION = re.compile(
    r"^\s*(?:(?:export|public|private|protected|static|async|abstract|final)\s+)*"
    r"(?:func|type|class|interface|struct|enum|service|message|rpc|def|function)\s+"
    r"([A-Za-z_][A-Za-z0-9_]*)",
    re.MULTILINE,
)


def cached_repositories(cache: RepositoryCache) -> list[dict[str, str]]:
    """List approved repositories that already have a local Git snapshot."""
    repos = []
    for name in APPROVED_REPOSITORIES:
        try:
            if not cache._repo(name).is_dir():
                continue
            commit = cache.resolve(name, "HEAD")
        except (OSError, ValueError):
            continue
        repos.append({"repo": "hotstar/" + name, "name": name, "commit": commit})
    return repos


def _python_symbols(source: str) -> tuple[str, list[tuple[str, str]]]:
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return "", []
    module_summary = ast.get_docstring(tree) or ""
    symbols = []
    for item in sorted(
        ast.walk(tree), key=lambda candidate: getattr(candidate, "lineno", 0)
    ):
        if isinstance(item, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            summary = ast.get_docstring(item) or ""
            symbols.append((item.name, summary))
    return module_summary, symbols


def _summarize(source: str, path: str) -> tuple[str, list[tuple[str, str]]]:
    if path.endswith(".py"):
        module_summary, symbols = _python_symbols(source)
    else:
        module_summary = ""
        lines = source.splitlines()
        symbols = []
        for match in _DECLARATION.finditer(source):
            line_number = source.count("\n", 0, match.start())
            comments = []
            for line in reversed(lines[max(0, line_number - 4) : line_number]):
                stripped = line.strip()
                if not stripped:
                    if comments:
                        break
                    continue
                if not stripped.startswith(("#", "//", "/*", "*")):
                    break
                comments.append(stripped.lstrip("#/* ").rstrip("*/ "))
            symbols.append((match.group(1), " ".join(reversed(comments))))
    if not module_summary:
        module_summary = next(
            (
                line.strip().lstrip("#/* ").rstrip("*/ ")
                for line in source.splitlines()[:12]
                if line.strip().startswith(("#", "//", "/*", "*"))
            ),
            "",
        )
    return module_summary[:240], symbols[:12]


def code_index_graph(  # noqa: C901 - builds and validates the graph query result
    cache: RepositoryCache, repo: str, *, commit: str | None = None
) -> dict[str, Any]:  # noqa: C901
    """Build a small source graph for one cached commit without involving learning approval."""
    name = repo.removeprefix("hotstar/")
    if name not in APPROVED_REPOSITORIES and not cache.temporary:
        raise ValueError("Repository is outside the approved code-index registry.")
    commit = commit or cache.resolve(name, "HEAD")
    cache_key = (name, commit)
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
    add_node(
        root_id, "repository", "hotstar/" + name, repo="hotstar/" + name, commit=commit
    )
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
            repo="hotstar/" + name,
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
                repo="hotstar/" + name,
                path=path,
                commit=commit,
                summary=symbol_summary[:240],
            )
            if symbol_id in nodes:
                add_edge(file_id, symbol_id, "defines")
    with _SNAPSHOT_LOCK:
        _SNAPSHOTS[cache_key] = snapshot = {
            "mode": "code_index",
            "repo": "hotstar/" + name,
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
