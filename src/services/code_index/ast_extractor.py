"""Universal, language-agnostic AST symbol/call/import extractor.

Uses ``tree-sitter-language-pack`` (300+ languages) when installed, with clean
fallbacks to Python's stdlib ``ast`` and a multi-language declaration scanner so
indexing works for any repository and any language without build toolchains.
"""

from __future__ import annotations

import ast
import hashlib
import logging
import re
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any

logger = logging.getLogger(__name__)

_EXTENSION_TO_LANGUAGE: dict[str, str] = {
    ".go": "go",
    ".py": "python",
    ".pyi": "python",
    ".js": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".jsx": "javascript",
    ".ts": "typescript",
    ".mts": "typescript",
    ".cts": "typescript",
    ".tsx": "tsx",
    ".java": "java",
    ".kt": "kotlin",
    ".kts": "kotlin",
    ".rs": "rust",
    ".c": "c",
    ".h": "c",
    ".cc": "cpp",
    ".cpp": "cpp",
    ".cxx": "cpp",
    ".hpp": "cpp",
    ".hh": "cpp",
    ".cs": "csharp",
    ".rb": "ruby",
    ".php": "php",
    ".scala": "scala",
    ".swift": "swift",
    ".proto": "proto",
    ".graphql": "graphql",
    ".gql": "graphql",
    ".sql": "sql",
    ".sh": "bash",
    ".bash": "bash",
    ".zsh": "bash",
    ".tf": "hcl",
    ".hcl": "hcl",
    ".lua": "lua",
    ".ex": "elixir",
    ".exs": "elixir",
    ".erl": "erlang",
    ".dart": "dart",
    ".zig": "zig",
    ".yaml": "yaml",
    ".yml": "yaml",
    ".toml": "toml",
    ".json": "json",
}

_DEFINITION_NODE_KINDS: dict[str, str] = {
    "function_declaration": "function",
    "function_definition": "function",
    "function_item": "function",
    "func_literal": "function",
    "arrow_function": "function",
    "method_declaration": "method",
    "method_definition": "method",
    "method_elem": "method",
    "constructor_declaration": "method",
    "class_declaration": "class",
    "class_definition": "class",
    "abstract_class_declaration": "class",
    "interface_declaration": "interface",
    "trait_item": "interface",
    "trait_declaration": "interface",
    "protocol_declaration": "interface",
    "struct_item": "struct",
    "struct_specifier": "struct",
    "struct_declaration": "struct",
    "enum_item": "enum",
    "enum_declaration": "enum",
    "enum_specifier": "enum",
    "type_spec": "type",
    "type_alias_declaration": "type",
    "type_declaration": "type",
    "impl_item": "impl",
    "module": "module",
    "module_declaration": "module",
    "object_declaration": "class",
    "object_definition": "class",
    "message": "message",
    "service": "service",
    "rpc": "rpc",
    "const_spec": "constant",
    "var_spec": "variable",
}

_CALL_NODE_TYPES = frozenset(
    {
        "call_expression",
        "call",
        "method_invocation",
        "function_call_expression",
        "member_call_expression",
        "invocation_expression",
        "macro_invocation",
    }
)

_IMPORT_NODE_TYPES = frozenset(
    {
        "import_spec",
        "import_declaration",
        "import_statement",
        "import_from_statement",
        "use_declaration",
        "preproc_include",
        "import_header",
    }
)

_COMMENT_NODE_TYPES = frozenset(
    {
        "comment",
        "line_comment",
        "block_comment",
        "doc_comment",
    }
)

_FALLBACK_DECLARATION_RE = re.compile(
    r"^\s*(?:(?:export|public|private|protected|internal|static|async|abstract|final|override|pub(?:\([^)]*\))?)\s+)*"
    r"(?:func\s*(?:\([^)]*\)\s*)?|type|class|interface|struct|enum|trait|impl|service|message|rpc|def|fn|function)\s+"
    r"([A-Za-z_][A-Za-z0-9_]*)",
    re.MULTILINE,
)

_FALLBACK_IMPORT_RE = re.compile(
    r'^\s*(?:import|from|use|include|#include)\s+["\'<]?([A-Za-z0-9_./:@-]+)["\'>]?',
    re.MULTILINE,
)

_MAX_SYMBOLS_PER_FILE = 400
_MAX_CALLS_PER_FILE = 800
_MAX_IMPORTS_PER_FILE = 200


@dataclass(frozen=True)
class ExtractedSymbol:
    symbol_id: str
    name: str
    qualified_name: str
    kind: str
    signature: str
    doc: str
    start_line: int
    end_line: int


@dataclass(frozen=True)
class ExtractedCall:
    caller_symbol: str
    callee_name: str
    line: int


@dataclass(frozen=True)
class ExtractedImport:
    imported_path: str
    alias: str = ""


@dataclass
class FileIndexResult:
    language: str
    indexer: str
    module_summary: str = ""
    symbols: list[ExtractedSymbol] = field(default_factory=list)
    calls: list[ExtractedCall] = field(default_factory=list)
    imports: list[ExtractedImport] = field(default_factory=list)


def git_blob_sha(content: bytes | str) -> str:
    """Compute a Git-compatible blob SHA-1 so remote GitHub files share the same key format."""
    raw = (
        content.encode("utf-8", errors="replace")
        if isinstance(content, str)
        else content
    )
    header = f"blob {len(raw)}\0".encode("ascii")
    return hashlib.sha1(header + raw).hexdigest()


def detect_language(file_path: str) -> str:
    """Detect a Tree-sitter language name from a repository-relative path."""
    suffix = PurePosixPath(file_path).suffix.lower()
    if suffix in _EXTENSION_TO_LANGUAGE:
        return _EXTENSION_TO_LANGUAGE[suffix]
    try:
        import tree_sitter_language_pack as tslp

        detector = getattr(tslp, "detect_language", None) or getattr(
            tslp, "detect_language_from_path", None
        )
        if callable(detector):
            detected = detector(file_path)
            if isinstance(detected, str) and detected:
                return detected
    except Exception:
        pass
    return suffix.lstrip(".") or "text"


_TS_PACK: Any | None = None
_LANGUAGE_ALIASES: dict[str, tuple[str, ...]] = {
    "proto": ("proto", "protobuf"),
}


def _resolve_pack_instance(tslp: Any) -> Any | None:
    global _TS_PACK
    if _TS_PACK is not None:
        return _TS_PACK
    pack_cls = getattr(tslp, "Pack", None)
    if pack_cls is None:
        return None
    for factory_name in ("default", "open", "from_cache"):
        factory = getattr(pack_cls, factory_name, None)
        if callable(factory):
            try:
                _TS_PACK = factory()
                return _TS_PACK
            except Exception:
                continue
    return None


def _get_tree_sitter_parser(language: str) -> Any | None:
    if not language or language in {"text", "json", "yaml", "toml"}:
        return None
    try:
        import tree_sitter_language_pack as tslp
    except Exception:
        return None

    candidates = _LANGUAGE_ALIASES.get(language, (language,))
    has_lang = getattr(tslp, "has_language", None)
    resolved_lang = language
    if callable(has_lang):
        for cand in candidates:
            try:
                if has_lang(cand):
                    resolved_lang = cand
                    break
            except Exception:
                continue

    # Preferred 1.9+ / 2.x path: get_language() -> standalone tree_sitter.Parser(lang)
    # so parsed nodes expose standard .type / .start_point / .start_byte attributes.
    get_language = getattr(tslp, "get_language", None)
    if callable(get_language):
        try:
            from tree_sitter import Parser

            return Parser(get_language(resolved_lang))
        except Exception:
            pass

    # Alternative 2.x Pack handle path (if get_language is absent)
    pack = _resolve_pack_instance(tslp)
    if pack is not None:
        try:
            from tree_sitter import Parser

            return Parser(pack.language(resolved_lang))
        except Exception:
            pass

    # Legacy 0.x fallback
    get_parser = getattr(tslp, "get_parser", None)
    if callable(get_parser):
        try:
            return get_parser(resolved_lang)
        except Exception:
            return None
    return None


def _node_text(source_bytes: bytes, node: Any) -> str:
    return source_bytes[node.start_byte : node.end_byte].decode(
        "utf-8", errors="replace"
    )


def _extract_node_name(source_bytes: bytes, node: Any) -> str:
    for field_name in ("name", "declarator", "type"):
        child = node.child_by_field_name(field_name)
        if child is not None:
            if child.type in {
                "identifier",
                "field_identifier",
                "type_identifier",
                "property_identifier",
                "constant",
                "simple_identifier",
            }:
                return _node_text(source_bytes, child).strip()
            nested = child.child_by_field_name(
                "declarator"
            ) or child.child_by_field_name("name")
            if nested is not None:
                text = _node_text(source_bytes, nested).strip()
                if text:
                    return text.split("(")[0].strip()
            text = _node_text(source_bytes, child).strip()
            if text and len(text) <= 120 and "\n" not in text:
                return text
    for child in getattr(node, "named_children", ()):
        if child.type in {
            "identifier",
            "field_identifier",
            "type_identifier",
            "property_identifier",
            "simple_identifier",
            "message_name",
            "service_name",
            "rpc_name",
        }:
            return _node_text(source_bytes, child).strip()
    return ""


def _extract_receiver(source_bytes: bytes, node: Any) -> str:
    receiver = node.child_by_field_name("receiver")
    if receiver is None:
        return ""
    text = _node_text(source_bytes, receiver).strip("() \t\n")
    if not text:
        return ""
    # Go receiver e.g. "(s *AuthService)" -> "AuthService"
    parts = text.split()
    return parts[-1].lstrip("*") if parts else ""


def _extract_leading_doc(lines: list[str], start_line_0: int) -> str:
    comments: list[str] = []
    for line in reversed(lines[max(0, start_line_0 - 5) : start_line_0]):
        stripped = line.strip()
        if not stripped:
            if comments:
                break
            continue
        if not stripped.startswith(("#", "//", "/*", "*", "///", "--")):
            break
        cleaned = stripped.lstrip("#/*- ").rstrip("*/ ")
        if cleaned:
            comments.append(cleaned)
    return " ".join(reversed(comments))[:280]


def _extract_signature(source_bytes: bytes, node: Any) -> str:
    text = _node_text(source_bytes, node)
    first_lines = [line.strip() for line in text.splitlines()[:3] if line.strip()]
    if not first_lines:
        return ""
    sig = first_lines[0]
    if sig.endswith("(") and len(first_lines) > 1:
        sig = " ".join(first_lines[:2])
    return sig[:240]


def _extract_callee_name(source_bytes: bytes, node: Any) -> str:
    target = (
        node.child_by_field_name("function")
        or node.child_by_field_name("name")
        or node.child_by_field_name("method")
    )
    if target is None:
        named = getattr(node, "named_children", ())
        target = named[0] if named else None
    if target is None:
        return ""
    raw = _node_text(source_bytes, target).strip()
    if not raw or "\n" in raw or len(raw) > 120:
        return ""
    # Strip trailing generic arguments or whitespace
    raw = raw.split("[", 1)[0].strip()
    return raw


def _extract_with_tree_sitter(
    source: str, file_path: str, language: str, parser: Any
) -> FileIndexResult:
    source_bytes = source.encode("utf-8", errors="replace")
    tree = parser.parse(source_bytes)
    lines = source.splitlines()
    symbols: list[ExtractedSymbol] = []
    calls: list[ExtractedCall] = []
    imports: list[ExtractedImport] = []
    seen_calls: set[tuple[str, str, int]] = set()
    seen_imports: set[tuple[str, str]] = set()

    module_summary = next(
        (
            line.strip().lstrip("#/*- ").rstrip("*/ ")
            for line in lines[:12]
            if line.strip().startswith(("#", "//", "/*", "*"))
        ),
        "",
    )[:240]

    def walk(node: Any, scope_stack: list[str]) -> None:
        node_type = node.type
        pushed = False

        if node_type in _IMPORT_NODE_TYPES and len(imports) < _MAX_IMPORTS_PER_FILE:
            raw_imp = " ".join(_node_text(source_bytes, node).split())
            quoted = re.findall(r'["\']([^"\']+)["\']', raw_imp)
            if quoted:
                imp_path = quoted[-1]
            else:
                tokens = raw_imp.split()
                imp_path = tokens[1] if len(tokens) > 1 else raw_imp
            imp_path = imp_path.strip(";,").strip()[:200]
            alias = ""
            alias_node = node.child_by_field_name("alias") or node.child_by_field_name(
                "name"
            )
            if alias_node is not None:
                alias = _node_text(source_bytes, alias_node).strip()[:80]
            key = (imp_path, alias)
            if imp_path and key not in seen_imports:
                seen_imports.add(key)
                imports.append(ExtractedImport(imported_path=imp_path, alias=alias))

        elif (
            node_type in _DEFINITION_NODE_KINDS and len(symbols) < _MAX_SYMBOLS_PER_FILE
        ):
            # Skip root module node
            if node_type != "module" or node.parent is not None:
                name = _extract_node_name(source_bytes, node)
                if name:
                    kind = _DEFINITION_NODE_KINDS[node_type]
                    if node_type == "type_spec":
                        type_child = node.child_by_field_name("type")
                        if type_child is not None:
                            if "struct" in type_child.type:
                                kind = "struct"
                            elif "interface" in type_child.type:
                                kind = "interface"
                    receiver = _extract_receiver(source_bytes, node)
                    prefix_parts = [*scope_stack]
                    if receiver and (not prefix_parts or prefix_parts[-1] != receiver):
                        prefix_parts.append(receiver)
                    qualified = (
                        ".".join([*prefix_parts, name]) if prefix_parts else name
                    )
                    start_line = node.start_point[0] + 1
                    end_line = node.end_point[0] + 1
                    symbol_id = f"{file_path}::{qualified}"
                    symbols.append(
                        ExtractedSymbol(
                            symbol_id=symbol_id,
                            name=name,
                            qualified_name=qualified,
                            kind=kind,
                            signature=_extract_signature(source_bytes, node),
                            doc=_extract_leading_doc(lines, start_line - 1),
                            start_line=start_line,
                            end_line=end_line,
                        )
                    )
                    scope_stack.append(qualified.split(".")[-1])
                    pushed = True

        elif node_type in _CALL_NODE_TYPES and len(calls) < _MAX_CALLS_PER_FILE:
            callee = _extract_callee_name(source_bytes, node)
            if callee:
                caller = ".".join(scope_stack) if scope_stack else "<module>"
                line_no = node.start_point[0] + 1
                key = (caller, callee, line_no)
                if key not in seen_calls:
                    seen_calls.add(key)
                    calls.append(
                        ExtractedCall(
                            caller_symbol=caller,
                            callee_name=callee,
                            line=line_no,
                        )
                    )

        for child in node.children:
            walk(child, scope_stack)

        if pushed:
            scope_stack.pop()

    walk(tree.root_node, [])
    return FileIndexResult(
        language=language,
        indexer="treesitter",
        module_summary=module_summary,
        symbols=symbols,
        calls=calls,
        imports=imports,
    )


def _extract_python_stdlib(source: str, file_path: str) -> FileIndexResult:
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return _extract_fallback_regex(source, file_path, "python")

    lines = source.splitlines()
    module_summary = (
        (ast.get_docstring(tree) or "").strip().splitlines()[0][:240]
        if ast.get_docstring(tree)
        else ""
    )
    symbols: list[ExtractedSymbol] = []
    calls: list[ExtractedCall] = []
    imports: list[ExtractedImport] = []

    def visit(node: ast.AST, scope: list[str]) -> None:
        pushed = False
        if isinstance(node, ast.Import) and len(imports) < _MAX_IMPORTS_PER_FILE:
            for alias in node.names:
                imports.append(
                    ExtractedImport(imported_path=alias.name, alias=alias.asname or "")
                )
        elif isinstance(node, ast.ImportFrom) and len(imports) < _MAX_IMPORTS_PER_FILE:
            mod = node.module or ""
            for alias in node.names:
                full = f"{mod}.{alias.name}" if mod else alias.name
                imports.append(
                    ExtractedImport(imported_path=full, alias=alias.asname or "")
                )
        elif (
            isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
            and len(symbols) < _MAX_SYMBOLS_PER_FILE
        ):
            kind = (
                "class"
                if isinstance(node, ast.ClassDef)
                else ("method" if scope else "function")
            )
            qualified = ".".join([*scope, node.name]) if scope else node.name
            start_line = getattr(node, "lineno", 1)
            end_line = getattr(node, "end_lineno", start_line) or start_line
            sig = (
                lines[start_line - 1].strip()[:240]
                if 0 < start_line <= len(lines)
                else node.name
            )
            doc = (
                (ast.get_docstring(node) or "").strip().splitlines()[0][:280]
                if ast.get_docstring(node)
                else ""
            )
            symbols.append(
                ExtractedSymbol(
                    symbol_id=f"{file_path}::{qualified}",
                    name=node.name,
                    qualified_name=qualified,
                    kind=kind,
                    signature=sig,
                    doc=doc,
                    start_line=start_line,
                    end_line=end_line,
                )
            )
            scope.append(node.name)
            pushed = True
        elif isinstance(node, ast.Call) and len(calls) < _MAX_CALLS_PER_FILE:
            func_node = node.func
            callee = ""
            if isinstance(func_node, ast.Name):
                callee = func_node.id
            elif isinstance(func_node, ast.Attribute):
                callee = (
                    f"{func_node.value.id}.{func_node.attr}"
                    if isinstance(func_node.value, ast.Name)
                    else func_node.attr
                )
            if callee:
                calls.append(
                    ExtractedCall(
                        caller_symbol=".".join(scope) if scope else "<module>",
                        callee_name=callee,
                        line=getattr(node, "lineno", 1),
                    )
                )

        for child in ast.iter_child_nodes(node):
            visit(child, scope)
        if pushed:
            scope.pop()

    visit(tree, [])
    return FileIndexResult(
        language="python",
        indexer="python_ast",
        module_summary=module_summary,
        symbols=symbols,
        calls=calls,
        imports=imports,
    )


def _extract_fallback_regex(
    source: str, file_path: str, language: str
) -> FileIndexResult:
    lines = source.splitlines()
    module_summary = next(
        (
            line.strip().lstrip("#/*- ").rstrip("*/ ")
            for line in lines[:12]
            if line.strip().startswith(("#", "//", "/*", "*"))
        ),
        "",
    )[:240]
    symbols: list[ExtractedSymbol] = []
    matches = list(_FALLBACK_DECLARATION_RE.finditer(source))[:_MAX_SYMBOLS_PER_FILE]
    for idx, match in enumerate(matches):
        name = match.group(1)
        start_line = source.count("\n", 0, match.start()) + 1
        next_start = (
            source.count("\n", 0, matches[idx + 1].start())
            if idx + 1 < len(matches)
            else len(lines)
        )
        end_line = max(start_line, min(next_start, start_line + 120))
        sig = (
            lines[start_line - 1].strip()[:240]
            if 0 < start_line <= len(lines)
            else name
        )
        symbols.append(
            ExtractedSymbol(
                symbol_id=f"{file_path}::{name}",
                name=name,
                qualified_name=name,
                kind="symbol",
                signature=sig,
                doc=_extract_leading_doc(lines, start_line - 1),
                start_line=start_line,
                end_line=end_line,
            )
        )
    imports = [
        ExtractedImport(imported_path=m.group(1)[:200])
        for m in list(_FALLBACK_IMPORT_RE.finditer(source))[:_MAX_IMPORTS_PER_FILE]
    ]
    return FileIndexResult(
        language=language,
        indexer="regex_fallback",
        module_summary=module_summary,
        symbols=symbols,
        calls=[],
        imports=imports,
    )


def extract_file_index(source: str, file_path: str) -> FileIndexResult:
    """Extract symbols, calls, and imports from any source file."""
    language = detect_language(file_path)
    parser = _get_tree_sitter_parser(language)
    if parser is not None:
        try:
            return _extract_with_tree_sitter(source, file_path, language, parser)
        except Exception as exc:
            logger.debug(
                "[code_index] tree-sitter parse failed for %s (%s): %s; using fallback",
                file_path,
                language,
                exc,
            )
    if language == "python":
        return _extract_python_stdlib(source, file_path)
    return _extract_fallback_regex(source, file_path, language)
