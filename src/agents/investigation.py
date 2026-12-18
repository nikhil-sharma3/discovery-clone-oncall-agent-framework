"""Small request-scoped evidence checklist, not a second planning model."""

from __future__ import annotations

import ast
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
from typing import Annotated, Literal

from pydantic import BaseModel, Field

from src.agents.shared_findings import (
    shared_findings,
    upsert_shared_findings,
)
from src.agents.tools.secret_scratchpad import (
    redact_sensitive_tree,
    scratchpad,
    scrub_output_secrets,
)
from src.agents.tools.tool_def import ToolDef
from src.llm.evidence_compaction import (
    evidence_miss_message,
    evidence_slice,
    store_evidence,
)
from src.llm.run_context import current_request_context

logger = logging.getLogger(__name__)

CAPABILITY_PREFIXES = {
    "github_actions": ("github_actions_",),
    "github_repository": ("github_", "repository_"),
    "harness": ("harness_",),
    "eks": ("eks_",),
    "coralogix": ("query_coralogix_", "coralogix_"),
    "atlassian": ("rovo_", "search_atlassian", "search_jira", "search_confluence"),
    "launchdarkly": ("ld_",),
}
_NON_EVIDENCE_TOOL_NAMES = {
    "get_current_time",
    "epoch_to_time",
    "time_to_epoch",
    "resolve_runtime_scope",
    "update_investigation",
    "read_shared_findings",
    "update_shared_findings",
}

_PROCESSED_EVIDENCE_MAX_CHARS = 20_000
_PYTHON_OUTPUT_MAX_CHARS = 16_000
_PYTHON_PACKAGE_SPEC_RE = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}"
    r"(?:\[[A-Za-z0-9,._-]{1,64}\])?"
    r"(?:(?:==|!=|>=|<=|~=|===|>|<)[A-Za-z0-9._*+-]{1,32})?$"
)
_FENCED_JSON_RE = re.compile(r"```(?:json)?\s*([\s\S]*?)```", re.IGNORECASE)
_PYTHON_SAVED_EVIDENCE_FILENAME = ".saved_evidence.json"
_PYTHON_HARNESS_CODE = r"""
import ast, json, os, re, sys
from urllib.parse import quote, quote_plus

_payload = json.loads(sys.stdin.read())
SECRETS = _payload.get("secrets") or {}
_SECRET_TOMBSTONES = _payload.get("secret_tombstones") or {}
_EVIDENCE = _payload.get("evidence") or {}
_EVIDENCE_TOMBSTONES = _payload.get("evidence_tombstones") or {}
SHARED_FINDINGS = _payload.get("shared_findings") or []
_USER_CODE = _payload.get("code") or ""
_SAVED_EVIDENCE_PATH = _payload.get("saved_evidence_path") or ""
_SECRET_REF_RE = re.compile(r"\{\{secret:([A-Za-z0-9_.-]+)(\|(url|path))?\}\}")
_FENCED_JSON_RE = re.compile(r"```(?:json)?\s*([\s\S]*?)```", re.IGNORECASE)
_EVIDENCE_NAME_RE = re.compile(r"[^A-Za-z0-9_.:-]+")
_EVIDENCE_READS = set()
_SAVED_EVIDENCE = []
_NOTIFIED_MISSES = set()


def list_secret_keys():
    return sorted(SECRETS.keys())


def _secret_miss_error(key):
    tomb = _SECRET_TOMBSTONES.get(key)
    if isinstance(tomb, dict):
        reason = tomb.get("reason") or "invalidated"
        return KeyError(
            f"Secret '{key}' was {reason} from the clipboard. Do not retry with this placeholder."
        )
    return KeyError(f"Secret key not found in clipboard: {key}")


def get_secret(ref_or_key):
    text = str(ref_or_key or "").strip()
    m = _SECRET_REF_RE.fullmatch(text)
    key = m.group(1) if m else text
    if key not in SECRETS:
        raise _secret_miss_error(key)
    return SECRETS[key]


def resolve_secrets(value):
    if isinstance(value, str):
        def _rep(match):
            key = match.group(1)
            if key not in SECRETS:
                raise _secret_miss_error(key)
            raw = SECRETS[key]
            if match.group(3) == "url":
                return quote_plus(raw, safe="")
            if match.group(3) == "path":
                return quote(raw, safe="")
            return raw
        return _SECRET_REF_RE.sub(_rep, value)
    if isinstance(value, dict):
        return {k: resolve_secrets(v) for k, v in value.items()}
    if isinstance(value, list):
        return [resolve_secrets(v) for v in value]
    return value


def list_evidence_ids():
    return sorted(_EVIDENCE.keys())


def evidence_status(evidence_id):
    key = str(evidence_id or "")
    if key in _EVIDENCE:
        return "live"
    tomb = _EVIDENCE_TOMBSTONES.get(key)
    if isinstance(tomb, dict):
        return str(tomb.get("reason") or "invalidated")
    return "missing"


def _note_evidence_miss(key):
    if key in _NOTIFIED_MISSES:
        return
    tomb = _EVIDENCE_TOMBSTONES.get(key)
    if isinstance(tomb, dict):
        _NOTIFIED_MISSES.add(key)
        reason = tomb.get("reason") or "invalidated"
        by = tomb.get("invalidated_by")
        detail = f" (upstream: {by})" if by else ""
        print(
            f"[evidence_store] '{key}' was {reason}{detail}; do not retry reading it with other evidence tools.",
            file=sys.stderr,
        )


def get_evidence(evidence_id):
    key = str(evidence_id)
    val = _EVIDENCE.get(key)
    if val is None:
        _note_evidence_miss(key)
        return None
    _EVIDENCE_READS.add(key)
    return val


def save_evidence(name, data, summary="", derived_from=None):
    raw_name = _EVIDENCE_NAME_RE.sub("_", str(name or "").strip()).strip("_.")[:96]
    if not raw_name:
        raise ValueError("save_evidence requires a nonempty name")
    eid = raw_name if raw_name.startswith("py:") else f"py:{raw_name}"
    if derived_from is None:
        lineage = sorted(k for k in _EVIDENCE_READS if k != eid)
    else:
        lineage = sorted({str(k).strip() for k in derived_from if str(k).strip() and str(k).strip() != eid})
    is_text = isinstance(data, str)
    serialized = data if is_text else json.dumps(data, ensure_ascii=False, default=str, separators=(",", ":"))
    _EVIDENCE[eid] = serialized
    _SAVED_EVIDENCE.append(
        {
            "evidence_id": eid,
            "data": data,
            "summary": str(summary or "")[:240],
            "content_type": "text" if is_text else "json",
            "derived_from": lineage,
        }
    )
    return eid


def _parse_json_candidate(text):
    # 1. Direct JSON (with one unwrap pass for double-encoded JSON strings)
    try:
        parsed = json.loads(text)
        if isinstance(parsed, str):
            inner = parsed.strip()
            if inner.startswith(("{", "[")):
                try:
                    return True, json.loads(inner)
                except (TypeError, ValueError):
                    pass
        return True, parsed
    except (TypeError, ValueError):
        pass

    # 2. Markdown code fences (```json ... ```)
    for match in _FENCED_JSON_RE.finditer(text):
        block = match.group(1).strip()
        if not block:
            continue
        try:
            return True, json.loads(block)
        except (TypeError, ValueError):
            pass

    # 3. Scan for embedded JSON objects/arrays (handles text prefixes like
    #    "Filtered 16 Deployment in hs-core\n{...}", trailing notes, and NDJSON)
    decoder = json.JSONDecoder()
    values = []
    cursor = 0
    length = len(text)
    while cursor < length:
        next_obj = text.find("{", cursor)
        next_arr = text.find("[", cursor)
        starts = [idx for idx in (next_obj, next_arr) if idx >= 0]
        if not starts:
            break
        start = min(starts)
        try:
            val, end = decoder.raw_decode(text, start)
        except ValueError:
            cursor = start + 1
            continue
        values.append(val)
        cursor = end
    if len(values) == 1:
        return True, values[0]
    if len(values) > 1:
        return True, values

    # 4. Python literal dict/list outputs (e.g. "{'input': ..., 'epoch': ...}")
    stripped = text.strip()
    if stripped.startswith(("{", "[")):
        try:
            lit = ast.literal_eval(stripped)
            if isinstance(lit, (dict, list)):
                return True, lit
        except (SyntaxError, ValueError):
            pass
    return False, None


def get_evidence_json(evidence_id):
    raw = get_evidence(evidence_id)
    if raw is None:
        return None
    if not isinstance(raw, str):
        return raw
    ok, parsed = _parse_json_candidate(raw)
    if ok:
        return parsed
    preview = raw.strip().replace("\n", "\\n")[:200]
    raise ValueError(
        f"Evidence {evidence_id!r} could not be parsed as JSON; use get_evidence({evidence_id!r}) "
        f"to inspect raw text. Preview: {preview!r}"
    )


_exec_globals = {
    "__name__": "__main__",
    "SECRETS": SECRETS,
    "SHARED_FINDINGS": SHARED_FINDINGS,
    "list_secret_keys": list_secret_keys,
    "get_secret": get_secret,
    "resolve_secrets": resolve_secrets,
    "list_evidence_ids": list_evidence_ids,
    "evidence_status": evidence_status,
    "get_evidence": get_evidence,
    "get_evidence_json": get_evidence_json,
    "save_evidence": save_evidence,
}
exec(compile(_USER_CODE, "<local_analysis>", "exec"), _exec_globals)
if _SAVED_EVIDENCE and _SAVED_EVIDENCE_PATH:
    with open(_SAVED_EVIDENCE_PATH, "w", encoding="utf-8") as _fh:
        json.dump(_SAVED_EVIDENCE, _fh, ensure_ascii=False, default=str)
"""


def _extract_json_document(raw: object) -> tuple[bool, object]:
    """Parse plain JSON, double-encoded JSON, fenced JSON, text-prefixed JSON, NDJSON, or Python literals."""
    if not isinstance(raw, str):
        return False, None
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, str):
            inner = parsed.strip()
            if inner.startswith(("{", "[")):
                try:
                    return True, json.loads(inner)
                except (TypeError, ValueError):
                    pass
        return True, parsed
    except (TypeError, ValueError):
        pass

    for match in _FENCED_JSON_RE.finditer(raw):
        block = match.group(1).strip()
        if not block:
            continue
        try:
            return True, json.loads(block)
        except (TypeError, ValueError):
            pass

    decoder = json.JSONDecoder()
    values: list[object] = []
    cursor = 0
    length = len(raw)
    while cursor < length:
        next_obj = raw.find("{", cursor)
        next_arr = raw.find("[", cursor)
        starts = [idx for idx in (next_obj, next_arr) if idx >= 0]
        if not starts:
            break
        start = min(starts)
        try:
            val, end = decoder.raw_decode(raw, start)
        except ValueError:
            cursor = start + 1
            continue
        values.append(val)
        cursor = end
    if len(values) == 1:
        return True, values[0]
    if len(values) > 1:
        return True, values

    stripped = raw.strip()
    if stripped.startswith(("{", "[")):
        try:
            lit = ast.literal_eval(stripped)
            if isinstance(lit, (dict, list)):
                return True, lit
        except (SyntaxError, ValueError):
            pass
    return False, None


def _ensure_python_packages(packages: list[str]) -> tuple[str | None, str | None]:
    """Install requested PyPI packages into an isolated cached directory (no secrets in env)."""
    cleaned: list[str] = []
    for pkg in packages:
        spec = str(pkg or "").strip()
        if not spec:
            continue
        if not _PYTHON_PACKAGE_SPEC_RE.fullmatch(spec):
            return None, f"Invalid package specifier: {spec!r}"
        if spec not in cleaned:
            cleaned.append(spec)
    if not cleaned:
        return None, None

    cache_key = hashlib.sha256("\n".join(sorted(cleaned)).encode("utf-8")).hexdigest()[
        :24
    ]
    target_dir = os.path.join(tempfile.gettempdir(), "core_oncall_py_deps", cache_key)
    marker_file = os.path.join(target_dir, ".installed")
    if os.path.isfile(marker_file):
        return target_dir, None

    os.makedirs(target_dir, exist_ok=True)
    install_env = {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "HOME": tempfile.gettempdir(),
        "PIP_DISABLE_PIP_VERSION_CHECK": "1",
        "PIP_NO_INPUT": "1",
    }
    for env_key in (
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "NO_PROXY",
        "PIP_INDEX_URL",
        "PIP_EXTRA_INDEX_URL",
        "PIP_TRUSTED_HOST",
        "SSL_CERT_FILE",
        "REQUESTS_CA_BUNDLE",
    ):
        if os.environ.get(env_key):
            install_env[env_key] = os.environ[env_key]

    uv_bin = shutil.which("uv")
    if uv_bin:
        cmd = [
            uv_bin,
            "pip",
            "install",
            "--python",
            sys.executable,
            "--target",
            target_dir,
            "--quiet",
            *cleaned,
        ]
    else:
        cmd = [
            sys.executable,
            "-m",
            "pip",
            "install",
            "--target",
            target_dir,
            "--no-input",
            "--quiet",
            *cleaned,
        ]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=60,
            env=install_env,
            cwd=tempfile.gettempdir(),
        )
    except subprocess.TimeoutExpired:
        return None, "Package installation timed out after 60s."
    except OSError as exc:
        return None, f"Package installation failed to start: {exc}"
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "unknown installer error").strip()[:600]
        return None, f"Package installation failed: {err}"
    try:
        with open(marker_file, "w", encoding="utf-8") as fh:
            fh.write("\n".join(cleaned))
    except OSError:
        pass
    return target_dir, None


def _run_local_python(
    state: dict,
    code: str,
    packages: list[str] | None = None,
    timeout_seconds: int = 15,
) -> str:
    """Execute local Python analysis with clipboard + evidence access and scrubbed output."""
    if not code or not code.strip():
        return "Error: code must be a nonempty Python script."
    timeout = max(1, min(int(timeout_seconds or 15), 30))

    extra_site_dir = None
    if packages:
        extra_site_dir, pkg_error = _ensure_python_packages(packages)
        if pkg_error:
            return f"Error: {pkg_error}"

    pad = scratchpad(state)
    secret_values = dict(pad.get("values") or {})
    secret_tombstones = (
        dict(pad.get("tombstones") or {})
        if isinstance(pad.get("tombstones"), dict)
        else {}
    )
    evidence_outputs = state.get("_evidence_outputs")
    evidence_map = (
        {
            str(k): str(v)
            for k, v in evidence_outputs.items()
            if isinstance(v, str) and len(v) <= 2_000_000
        }
        if isinstance(evidence_outputs, dict)
        else {}
    )
    raw_tombstones = state.get("_evidence_tombstones")
    evidence_tombstones = (
        {str(k): dict(v) for k, v in raw_tombstones.items() if isinstance(v, dict)}
        if isinstance(raw_tombstones, dict)
        else {}
    )

    saved_evidence_ids: list[str] = []
    with tempfile.TemporaryDirectory(prefix="core_py_run_") as workdir:
        saved_evidence_path = os.path.join(workdir, _PYTHON_SAVED_EVIDENCE_FILENAME)
        stdin_payload = json.dumps(
            {
                "secrets": secret_values,
                "secret_tombstones": secret_tombstones,
                "evidence": evidence_map,
                "evidence_tombstones": evidence_tombstones,
                "shared_findings": shared_findings(state),
                "code": code,
                "saved_evidence_path": saved_evidence_path,
            },
            ensure_ascii=False,
        )
        run_env = {
            "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
            "HOME": workdir,
            "TMPDIR": workdir,
            "PYTHONIOENCODING": "utf-8",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        if extra_site_dir:
            run_env["PYTHONPATH"] = extra_site_dir
        try:
            proc = subprocess.run(
                [sys.executable, "-I", "-c", _PYTHON_HARNESS_CODE]
                if not extra_site_dir
                else [sys.executable, "-c", _PYTHON_HARNESS_CODE],
                input=stdin_payload,
                capture_output=True,
                text=True,
                timeout=timeout,
                env=run_env,
                cwd=workdir,
            )
        except subprocess.TimeoutExpired:
            return json.dumps(
                {
                    "ok": False,
                    "error": f"Local Python execution timed out after {timeout}s.",
                },
                ensure_ascii=False,
            )
        except OSError as exc:
            return json.dumps(
                {
                    "ok": False,
                    "error": f"Could not start local Python runner: {exc}",
                },
                ensure_ascii=False,
            )

        if proc.returncode == 0 and os.path.isfile(saved_evidence_path):
            try:
                with open(saved_evidence_path, encoding="utf-8") as fh:
                    saved_items = json.load(fh)
            except (OSError, ValueError):
                saved_items = []
            if isinstance(saved_items, list):
                for entry in saved_items[:16]:
                    if not isinstance(entry, dict):
                        continue
                    eid = str(entry.get("evidence_id") or "").strip()
                    if not eid:
                        continue
                    data = entry.get("data")
                    ctype = str(entry.get("content_type") or "json")
                    if isinstance(data, str):
                        safe_payload: object = scrub_output_secrets(
                            data, state, prefix=f"python.evidence.{eid}"
                        )
                    else:
                        safe_payload = redact_sensitive_tree(
                            data, state, prefix=f"python.evidence.{eid}"
                        )
                    summary = scrub_output_secrets(
                        str(entry.get("summary") or ""),
                        state,
                        prefix=f"python.evidence.{eid}.summary",
                    )
                    derived_from = entry.get("derived_from")
                    stored = store_evidence(
                        state,
                        eid,
                        safe_payload,
                        source_tool="run_local_python",
                        summary=summary or f"Derived Python artifact ({eid})",
                        content_type=ctype,
                        derived_from=derived_from
                        if isinstance(derived_from, list)
                        else None,
                    )
                    if stored and stored not in saved_evidence_ids:
                        saved_evidence_ids.append(stored)

    raw_stdout = (proc.stdout or "")[: _PYTHON_OUTPUT_MAX_CHARS * 2]
    raw_stderr = (proc.stderr or "")[: _PYTHON_OUTPUT_MAX_CHARS * 2]
    safe_stdout = scrub_output_secrets(raw_stdout, state, prefix="python.stdout")
    safe_stderr = scrub_output_secrets(raw_stderr, state, prefix="python.stderr")

    stdout_truncated = len(safe_stdout) > _PYTHON_OUTPUT_MAX_CHARS
    stderr_truncated = len(safe_stderr) > _PYTHON_OUTPUT_MAX_CHARS
    result: dict[str, object] = {
        "ok": proc.returncode == 0,
        "returncode": proc.returncode,
        "stdout": safe_stdout[:_PYTHON_OUTPUT_MAX_CHARS],
        "stderr": safe_stderr[:_PYTHON_OUTPUT_MAX_CHARS],
        "stdout_truncated": stdout_truncated,
        "stderr_truncated": stderr_truncated,
    }
    if saved_evidence_ids:
        result["saved_evidence_ids"] = saved_evidence_ids
    return json.dumps(result, ensure_ascii=False)


def _path_value(value, path: str):
    current = value
    for part in path.split(".") if path else []:
        if not isinstance(current, dict) or part not in current:
            return False, None
        current = current[part]
    return True, current


def _process_cached_evidence(  # noqa: C901 - validates and processes bounded JSON filters
    state: dict,
    evidence_id: str,
    collection_path: str,
    filters: list[dict],
    fields: list[str],
    limit: int,
) -> str:
    raw = state.get("_evidence_outputs", {}).get(evidence_id)
    if raw is None:
        return evidence_miss_message(state, evidence_id)
    ok, document = _extract_json_document(raw)
    if not ok:
        return "Error: cached evidence is not parseable JSON; use read_investigation_evidence or run_local_python."

    def _coerce_record_list(candidate: object) -> list | None:
        if isinstance(candidate, list):
            return candidate
        if not isinstance(candidate, str):
            return None
        stripped = candidate.strip()
        if not stripped or not stripped.startswith(("{", "[")):
            return None
        # Require the whole string to parse as JSON (not a random `[0]` inside a jq filter)
        # or as clean NDJSON lines.
        try:
            parsed_val = json.loads(stripped)
            if isinstance(parsed_val, list):
                return parsed_val
            if isinstance(parsed_val, dict):
                return [parsed_val]
            return None
        except (TypeError, ValueError):
            pass
        if stripped.startswith("{") and "\n" in stripped:
            ndjson_items: list[object] = []
            for raw_line in stripped.splitlines():
                line = raw_line.strip()
                if not line:
                    continue
                if not line.startswith(("{", "[")):
                    return None
                try:
                    ndjson_items.append(json.loads(line))
                except (TypeError, ValueError):
                    return None
            if ndjson_items:
                return ndjson_items
        return None

    def _discover_array_paths(doc: dict) -> list[str]:
        discovered: list[str] = []
        for k, v in doc.items():
            if isinstance(v, list):
                discovered.append(str(k))
            elif isinstance(v, dict):
                for ck, cv in v.items():
                    if isinstance(cv, list):
                        discovered.append(f"{k}.{ck}")
            elif (
                isinstance(v, str) and len(v) >= 2 and v.lstrip().startswith(("{", "["))
            ):
                if _coerce_record_list(v) is not None:
                    discovered.append(str(k))
        return discovered[:12]

    if collection_path:
        found, raw_records = _path_value(document, collection_path)
        if not found:
            hint = ""
            if isinstance(document, dict):
                top_keys = [str(k) for k in list(document.keys())[:12]]
                arr_paths = _discover_array_paths(document)
                hint = f" Available keys: {top_keys}." + (
                    f" Candidate collection_path values: {arr_paths}."
                    if arr_paths
                    else ""
                )
            return f"Error: collection_path {collection_path!r} was not found in cached JSON.{hint}"
        coerced = _coerce_record_list(raw_records)
        if coerced is None:
            return f"Error: collection_path {collection_path!r} does not refer to an array."
        records = coerced
    elif isinstance(document, list):
        records = document
    elif isinstance(document, dict):
        # Discover an unambiguous collection across top-level lists, 1-level nested
        # envelope lists (e.g. data.content), or stringified JSON/NDJSON fields (e.g. output).
        arrays = [value for value in document.values() if isinstance(value, list)]
        if len(arrays) == 1:
            records = arrays[0]
        else:
            nested_arrays = [
                cv
                for v in document.values()
                if isinstance(v, dict)
                for cv in v.values()
                if isinstance(cv, list) and cv
            ]
            if len(nested_arrays) == 1:
                records = nested_arrays[0]
            else:
                string_arrays = [
                    coerced
                    for v in document.values()
                    if isinstance(v, str)
                    and len(v) >= 2
                    and v.lstrip().startswith(("{", "["))
                    if (coerced := _coerce_record_list(v)) is not None
                    and len(coerced) >= 2
                ]
                records = string_arrays[0] if len(string_arrays) == 1 else [document]
    else:
        return "Error: cached JSON root is not an object or array."

    def matches(record: object, condition: dict) -> bool:
        present, actual = _path_value(record, condition["field"])
        op = condition["op"]
        if op == "exists":
            return present and actual is not None
        if not present:
            return False
        expected = condition.get("value")
        if op == "eq":
            return actual == expected and (
                type(actual) is type(expected)
                or isinstance(actual, (int, float))
                and not isinstance(actual, bool)
                and isinstance(expected, (int, float))
                and not isinstance(expected, bool)
            )
        if op == "contains":
            return (
                expected is not None
                and str(expected).casefold() in str(actual).casefold()
            )
        if op == "starts_with":
            return expected is not None and str(actual).casefold().startswith(
                str(expected).casefold()
            )
        return False

    filtered = [
        record for record in records if all(matches(record, item) for item in filters)
    ]
    projected = []
    for record in filtered[:limit]:
        if not fields:
            projected.append(record)
            continue
        item = {}
        for path in fields:
            present, value = _path_value(record, path)
            if present:
                item[path] = value
        projected.append(item)

    total = len(filtered)
    payload = {
        "evidence_id": evidence_id,
        "matched_records": total,
        "returned_records": len(projected),
        "truncated": total > len(projected),
        "items": projected,
    }
    rendered = json.dumps(
        payload, ensure_ascii=False, separators=(",", ":"), default=str
    )
    while len(rendered) > _PROCESSED_EVIDENCE_MAX_CHARS and projected:
        projected.pop()
        payload["items"] = projected
        payload["returned_records"] = len(projected)
        payload["truncated"] = True
        rendered = json.dumps(
            payload, ensure_ascii=False, separators=(",", ":"), default=str
        )
    if len(rendered) > _PROCESSED_EVIDENCE_MAX_CHARS:
        return "Error: a single projected record exceeds the 20,000-character result limit; select fewer fields."
    return rendered


class EvidenceCoverage(BaseModel):
    dimension: str = Field(
        min_length=1,
        max_length=64,
        description=(
            "Evidence dimension, such as environment, time_window, rollout_stage, "
            "population, metric, aggregation, units, repository_revision, or request_context."
        ),
    )
    values: list[Annotated[str, Field(max_length=180)]] = Field(
        default_factory=list,
        max_length=12,
        description="Specific values or entities actually covered by the evidence.",
    )
    status: Literal["complete", "partial", "unknown"] = "unknown"
    notes: str = Field(default="", max_length=240)


class EvidenceCheck(BaseModel):
    id: str = Field(min_length=1, max_length=60)
    question: str = Field(min_length=1, max_length=300)
    status: Literal["open", "checked", "blocked", "needs_clarification"]
    outcome: Literal["supports", "contradicts", "inconclusive"] | None = Field(
        default=None,
        description=(
            "For a checked hypothesis, record what the evidence says. Use supports or "
            "contradicts only when the check's stated scope was actually covered; otherwise use inconclusive."
        ),
    )
    evidence_call_numbers: list[int] = Field(
        default_factory=list,
        max_length=8,
        description="Optional exact call numbers from shared evidence. Cite these when reusing another task's read.",
    )
    evidence_usefulness: Literal["useful", "not_useful", "unclear"] = Field(
        default="unclear",
        description=(
            "Whether the cited calls materially helped resolve this check. "
            "Use not_useful only when the result was explicitly irrelevant or redundant; "
            "use unclear when contribution cannot be judged."
        ),
    )
    evidence_tools: list[str] = Field(
        default_factory=list,
        max_length=8,
        description=(
            "Successful reads recorded in this investigation. Keep a check open when prior notes are the only support. "
            "User-provided service, "
            "environment, and date constraints are task inputs, not evidence tool names."
        ),
    )
    finding: str = Field(default="", max_length=700)
    next_check: str = Field(default="", max_length=400)
    coverage: list[EvidenceCoverage] = Field(
        default_factory=list,
        max_length=12,
        description=(
            "What this check actually covers, by dimension. Record values and whether "
            "coverage is complete, partial, or unknown; do not imply unqueried scope."
        ),
    )
    missing_capability: (
        Literal[
            "github_actions",
            "github_repository",
            "harness",
            "eks",
            "coralogix",
            "atlassian",
            "launchdarkly",
        ]
        | None
    ) = Field(
        default=None,
        description=(
            "For a blocked check only: capability genuinely absent from the tool catalog. "
            "The server verifies absence; do not cite unrelated file reads as capability evidence."
        ),
    )


class InvestigationInput(BaseModel):
    question_type: str = Field(
        default="",
        max_length=120,
        description="Optional task description; never a behavior gate.",
    )
    checks: list[EvidenceCheck] = Field(min_length=1, max_length=12)


class EvidenceReadInput(BaseModel):
    evidence_id: str = Field(
        description="Exact evidence_id from the older-result excerpt or large-result message."
    )
    pattern: str = Field(
        default="",
        max_length=200,
        description=(
            "Literal, case-insensitive text to locate; returns an excerpt "
            "around the match. A miss means no literal match in cached output; "
            "it does not prove the source lacks one."
        ),
    )
    offset: int = Field(
        default=0,
        ge=0,
        description="Nonnegative character offset; continue from the prior response's `next_offset`.",
    )
    batch: int | None = Field(
        default=None,
        ge=0,
        description=(
            "Zero-based relevance-ranked batch index for a large structured result; "
            "start at 0 and follow the response's `next_batch` until it is null."
        ),
    )


class EvidenceFilter(BaseModel):
    field: str = Field(
        min_length=1, max_length=200, description="Dot-separated record field path."
    )
    op: Literal["eq", "contains", "starts_with", "exists"] = Field(
        default="eq",
        description=(
            "eq compares JSON scalar values; contains performs case-insensitive "
            "substring matching; starts_with performs a case-insensitive prefix "
            "match; exists checks for a present non-null value."
        ),
    )
    value: str | int | float | bool | None = Field(
        default=None,
        description=(
            "Scalar JSON value to compare. Required for eq and contains; "
            "omitted for exists."
        ),
    )


class ProcessEvidenceInput(BaseModel):
    evidence_id: str = Field(
        description="Exact evidence_id from a compacted MCP tool response."
    )
    collection_path: str = Field(
        default="",
        max_length=200,
        description=(
            "Dot-separated path to an array in the cached JSON; leave empty when "
            "the cached JSON root is an array or object record."
        ),
    )
    filters: list[EvidenceFilter] = Field(
        default_factory=list,
        max_length=12,
        description="All filters must match. Use this to select records by fields such as namespace and workload name.",
    )
    fields: list[Annotated[str, Field(max_length=200)]] = Field(
        default_factory=list,
        max_length=30,
        description="Dot-separated fields to return from each matching record. Empty returns each matching record.",
    )
    limit: int = Field(
        default=25,
        ge=1,
        le=100,
        description="Maximum records returned (1–100). Results are truncated to fit the response budget.",
    )


class RunLocalPythonInput(BaseModel):
    code: str = Field(
        min_length=1,
        max_length=20_000,
        description=(
            "Python 3 script to run locally in an isolated subprocess. Pre-defined helpers: "
            "list_secret_keys(), get_secret('{{secret:key}}'), resolve_secrets(val), "
            "list_evidence_ids(), evidence_status(id), get_evidence(id), get_evidence_json(id), "
            "save_evidence(name, data, summary='', derived_from=None), SHARED_FINDINGS. "
            "Print only derived non-secret results (for example, equality booleans, JWT exp/iat/iss claims, "
            "decoded non-PII protobuf/JSON fields, or aggregations); stdout/stderr are automatically scrubbed."
        ),
    )
    packages: list[Annotated[str, Field(max_length=128)]] = Field(
        default_factory=list,
        max_length=8,
        description=(
            "Optional PyPI package specifiers (e.g. ['pyjwt', 'protobuf']) installed into an "
            "isolated cache before executing the script if not already available in the runtime."
        ),
    )
    timeout_seconds: int = Field(
        default=15,
        ge=1,
        le=30,
        description="Execution timeout in seconds (1–30). Default 15.",
    )


class SharedFindingInput(BaseModel):
    id: str = Field(
        min_length=1,
        max_length=80,
        description="Stable ID reused when updating this finding",
    )
    status: Literal[
        "supported", "inference", "conflict", "open", "unreviewed", "superseded"
    ]
    finding: str = Field(
        min_length=1,
        max_length=300,
        description="One concise conclusion or unresolved point",
    )
    reasoning_chain: list[Annotated[str, Field(max_length=180)]] = Field(
        default_factory=list,
        max_length=4,
        description="Short evidence-to-conclusion links",
    )
    evidence_tools: list[Annotated[str, Field(max_length=80)]] = Field(
        default_factory=list,
        max_length=6,
        description="Successful tool names supporting this item",
    )
    evidence_ids: list[Annotated[str, Field(max_length=120)]] = Field(
        default_factory=list,
        max_length=12,
        description="Optional live evidence_id keys backing this finding for deterministic lineage.",
    )
    supersedes: list[Annotated[str, Field(max_length=80)]] = Field(
        default_factory=list,
        max_length=8,
        description="Optional older finding IDs that this finding replaces or corrects.",
    )
    sources: list[Annotated[str, Field(max_length=180)]] = Field(
        default_factory=list,
        max_length=6,
        description="Short URLs, commit refs, or other source identifiers",
    )
    coverage: list[EvidenceCoverage] = Field(
        default_factory=list,
        max_length=12,
        description=(
            "Evidence scope and completeness for this finding. Record material dimensions "
            "such as time window, rollout milestone, population, metric, aggregation and units."
        ),
    )


class UpdateSharedFindingsInput(BaseModel):
    findings: list[SharedFindingInput] = Field(min_length=1, max_length=12)


class ReadSharedFindingsInput(BaseModel):
    offset: int = Field(default=0, ge=0)
    limit: int = Field(
        default=8,
        ge=1,
        le=32,
        description="Number of findings to read in this page, up to 32.",
    )


def successful_calls(calls: list[dict]) -> list[dict]:
    return [
        call
        for call in calls
        if not call.get("internal") and not call.get("dedup") and not failed_call(call)
    ]


def successful_evidence_tool_names(calls: list[dict]) -> set[str]:
    return {
        name
        for call in successful_calls(calls)
        if (name := str(call.get("tool", "")))
        and name not in _NON_EVIDENCE_TOOL_NAMES
        and not name.startswith("delegate_to_")
    }


def failed_call(call: dict) -> bool:
    output = str(call.get("output", "")).lstrip().lower()
    if output.startswith(
        (
            "error",
            "tool error",
            "mcp tool reported an error",
            "tool execution failed",
            "authentication required",
        )
    ):
        return True
    # Provider adapters may wrap the same failure in a source/snippet envelope or JSON.
    if re.match(
        r"^\[source: [^\]]+\]\s*(?:snippet:\s*)?mcp tool reported an error", output
    ):
        return True
    return bool(re.search(r'"error"\s*:\s*true', output[:1000]))


def investigation_summary(
    state: dict,
    *,
    role: str | None = None,
    omit_findings_for: set[tuple[str, str]] | None = None,
) -> str:
    investigations = state.get("_investigations", {})
    if role is not None:
        investigations = {role: investigations.get(role, {})}
    if omit_findings_for and isinstance(investigations, dict):
        investigations = {
            agent: {
                **ledger,
                "checks": [
                    {
                        key: value
                        for key, value in check.items()
                        if key != "finding"
                        or (agent, str(check.get("id", ""))) not in omit_findings_for
                    }
                    for check in ledger.get("checks", [])
                    if isinstance(check, dict)
                ],
            }
            for agent, ledger in investigations.items()
            if isinstance(ledger, dict)
        }
    return json.dumps(investigations, ensure_ascii=False)


def completed_investigation_findings(state: dict, *, max_chars: int = 12_000) -> str:
    """Put completed agent findings ahead of the raw checklist during collation."""
    investigations = state.get("_investigations", {})
    if not isinstance(investigations, dict):
        return "No completed agent findings are recorded."
    lines = [
        "Completed findings from this investigation (preserve these answers in the final response; "
        "an unresolved check does not erase a completed finding):"
    ]
    for role, ledger in investigations.items():
        if not isinstance(ledger, dict):
            continue
        for check in ledger.get("checks", []):
            if not isinstance(check, dict) or check.get("status") != "checked":
                continue
            finding = str(check.get("finding") or "").strip()
            if finding:
                coverage = check.get("coverage") or []
                coverage_text = " | coverage: not recorded"
                if coverage:
                    coverage_text = " | coverage: " + "; ".join(
                        f"{item.get('dimension')}={','.join(item.get('values', [])) or 'unspecified'} "
                        f"({item.get('status', 'unknown')})"
                        for item in coverage
                    )
                lines.append(
                    f"- [{role}/{check.get('id', 'check')}] {finding}{coverage_text}"
                )
    if len(lines) == 1:
        return "No completed agent findings are recorded."
    summary = "\n".join(lines)
    if len(summary) > max_chars:
        summary = summary[: max_chars - 32].rstrip() + "\n[additional findings omitted]"
    return summary


def completion_gap(ctx) -> dict | None:
    """Summarize explicit unresolved work for CORE's evidence reconciliation."""
    state = ctx.request_state
    ledger = state.get("_investigations", {}).get(ctx.agent_role, {})
    checks = ledger.get("checks", [])
    unresolved = [item for item in checks if item["status"] != "checked"]
    if unresolved:
        clarification = [
            item for item in unresolved if item["status"] == "needs_clarification"
        ]
        blocked = [item for item in unresolved if item["status"] == "blocked"]
        if len(clarification) + len(blocked) == len(unresolved):
            status = "needs_clarification" if clarification else "blocked"
            return {
                "is_correct": False,
                "status": status,
                "blocker": "; ".join(
                    item["finding"] or item["question"] for item in unresolved
                ),
                "issues": [item["question"] for item in unresolved],
                "next_investigations": [],
                "summary": "The original question has unresolved material checks.",
            }
        return {
            "is_correct": False,
            "status": "continue",
            "blocker": "",
            "issues": [item["question"] for item in unresolved],
            "next_investigations": [
                item["next_check"] or item["question"]
                for item in unresolved
                if item["status"] == "open"
            ][:2],
            "summary": "Resolve only these material checks; reuse the existing evidence.",
        }
    return None


def _carried_forward_evidence_tools(state: dict) -> set[str]:
    """Tool names already verified on carried-forward shared findings from earlier turns."""
    tools: set[str] = set()
    for item in shared_findings(state):
        if not isinstance(item, dict):
            continue
        if item.get("carried_forward") or item.get("status") == "supported":
            for name in item.get("evidence_tools", []) or []:
                if (
                    isinstance(name, str)
                    and name
                    and name not in _NON_EVIDENCE_TOOL_NAMES
                ):
                    tools.add(name)
    return tools


def create_investigation_tools() -> list[ToolDef]:  # noqa: C901 - builds related evidence tools
    def update(question_type, checks):
        run = current_request_context.get()
        current_names = successful_evidence_tool_names(run.tool_calls_log)
        prior_names = _carried_forward_evidence_tools(run.request_state)
        names = current_names | prior_names
        available = set(run.request_state.get("_available_tool_names", []))
        failed = {call.get("tool") for call in run.tool_calls_log if failed_call(call)}
        ids = [item["id"] for item in checks]
        if len(ids) != len(set(ids)):
            return "Error: check IDs must be unique."

        accepted_checks: list[dict] = []
        deferred_notes: list[str] = []
        for raw_item in checks:
            item = dict(raw_item)
            numbers = item.get("evidence_call_numbers", [])
            if any(n < 1 or n > len(run.tool_calls_log) for n in numbers):
                item["evidence_call_numbers"] = [
                    n for n in numbers if 1 <= n <= len(run.tool_calls_log)
                ]
                numbers = item["evidence_call_numbers"]
            if numbers and item["status"] == "checked":
                cited = [run.tool_calls_log[n - 1] for n in numbers]
                cited_ok = successful_evidence_tool_names(cited)
                if len(successful_calls(cited)) != len(cited) or not set(
                    item["evidence_tools"]
                ).issubset(cited_ok | prior_names):
                    item["evidence_call_numbers"] = [
                        n for n in numbers if not failed_call(run.tool_calls_log[n - 1])
                    ]
            if item["status"] == "checked":
                cleaned_tools = [
                    name
                    for name in item.get("evidence_tools", [])
                    if name.casefold() not in {"user", "user_request"} and name in names
                ]
                invalid_evidence = sorted(
                    set(item.get("evidence_tools", [])) - set(cleaned_tools)
                )
                if cleaned_tools:
                    item["evidence_tools"] = cleaned_tools
                else:
                    # Keep this single check open without rejecting the rest of the batch.
                    item["status"] = "open"
                    item["outcome"] = None
                    successful_names = ", ".join(sorted(names)) or "none yet"
                    if invalid_evidence:
                        deferred_notes.append(
                            f"{item['id']} kept open (unverified citations: {', '.join(invalid_evidence)}; "
                            f"available: {successful_names})"
                        )
                    else:
                        deferred_notes.append(
                            f"{item['id']} kept open (needs at least one successful source tool)"
                        )
            if (
                item["status"] in {"blocked", "needs_clarification"}
                and not item["finding"]
            ):
                item["status"] = "open"
                deferred_notes.append(
                    f"{item['id']} kept open (missing blocker/clarification explanation)"
                )
            capability = item.get("missing_capability")
            if capability and item["status"] == "blocked":
                matches = sorted(
                    name
                    for name in available
                    if name.startswith(CAPABILITY_PREFIXES[capability])
                )
                if matches:
                    item["status"] = "open"
                    deferred_notes.append(
                        f"{item['id']} kept open ({capability} is available via {matches})"
                    )
            elif item["status"] == "blocked" and (
                not item["evidence_tools"]
                or not any(
                    name in failed or name not in available
                    for name in item["evidence_tools"]
                )
            ):
                item["status"] = "open"
                deferred_notes.append(
                    f"{item['id']} kept open (blocker must cite a failed or unavailable tool)"
                )
            accepted_checks.append(item)

        role = (
            run.active_agents[-1]
            if run.active_agents
            else run.request_state.get("agent_role", "core")
        )
        ledger = run.request_state.setdefault("_investigations", {})
        previous = {item["id"]: item for item in ledger.get(role, {}).get("checks", [])}
        previous.update({item["id"]: item for item in accepted_checks})
        if len(previous) > 16:
            return (
                "Error: keep at most sixteen material checks per agent; update "
                "existing IDs rather than expanding the investigation."
            )
        ledger[role] = {
            "question_type": question_type,
            "checks": list(previous.values()),
        }
        payload: dict[str, object] = {
            "updated_checks": [item["id"] for item in accepted_checks],
            "checked_count": sum(
                1 for item in accepted_checks if item["status"] == "checked"
            ),
            "total_checks": len(previous),
            "question_type": question_type,
        }
        if deferred_notes:
            payload["notes"] = deferred_notes
        return json.dumps(payload, ensure_ascii=False)

    def update_shared(findings):
        run = current_request_context.get()
        successful = successful_evidence_tool_names(
            run.tool_calls_log
        ) | _carried_forward_evidence_tools(run.request_state)
        validated = [SharedFindingInput.model_validate(finding) for finding in findings]
        # Ancillary formatting and scoping tools are not primary evidence on their own,
        # but when cited alongside real successful evidence tools, strip them cleanly
        # rather than rejecting the whole finding update.
        _ANCILLARY_TOOLS = {
            "epoch_to_time",
            "time_to_epoch",
            "get_current_time",
            "resolve_runtime_scope",
        }
        for finding in validated:
            if successful.intersection(finding.evidence_tools):
                finding.evidence_tools = [
                    name
                    for name in finding.evidence_tools
                    if name not in _ANCILLARY_TOOLS
                ]
        identifiers = [finding.id for finding in validated]
        if len(identifiers) != len(set(identifiers)):
            return "Error: finding IDs must be unique within one update."
        for finding in validated:
            missing = sorted(set(finding.evidence_tools) - successful)
            if missing:
                successful_names = ", ".join(sorted(successful)) or "none yet"
                return (
                    f"Error: finding {finding.id} was not saved; these citations have no successful "
                    f"source result in this request: {', '.join(missing)}. Successful evidence "
                    f"tools available now: {successful_names}. Keep it open/unreviewed or cite "
                    "only successful reads."
                )
        updated_by = (
            run.active_agents[-1]
            if run.active_agents
            else run.request_state.get("agent_role", "core")
        )
        result = upsert_shared_findings(
            run.request_state,
            [finding.model_dump() for finding in validated],
            updated_by=updated_by,
        )
        if result.lstrip().startswith("Error:"):
            return result
        return json.dumps(
            {
                "updated_findings": identifiers,
                "total_findings": len(shared_findings(run.request_state)),
                "updated_by": updated_by,
            },
            ensure_ascii=False,
        )

    def read_shared(offset=0, limit=8):
        findings = sorted(
            shared_findings(current_request_context.get().request_state),
            key=lambda item: (item.get("updated_at", ""), item.get("id", "")),
            reverse=True,
        )
        end = min(len(findings), offset + limit)
        return json.dumps(
            {
                "offset": offset,
                "next_offset": end if end < len(findings) else None,
                "total_findings": len(findings),
                "items": [
                    {
                        **finding,
                        "historical": bool(finding.get("carried_forward")),
                    }
                    for finding in findings[offset:end]
                ],
            },
            ensure_ascii=False,
        )

    roles = [
        "core",
        "pcomp",
        "auth_services",
        "layout_service",
        "gql_router",
        "deployment",
        "launchdarkly",
        "atlassian",
        "coralogix",
    ]
    return [
        ToolDef(
            name="update_investigation",
            description=(
                "Track up to 12 material evidence checks for your "
                "task. Start with open checks; update the "
                "same IDs as evidence arrives or a "
                "dependency/override is discovered. Do not "
                "drop an unresolved check. Checked items cite "
                "successful tool names and exact evidence call numbers, then record whether the cited "
                "calls were useful, explicitly not useful, or unclear. Use not_useful only for "
                "irrelevant or redundant results; leave ambiguous contributions unclear. Also record "
                "actual coverage dimensions as complete, partial, or unknown. "
                "User-provided timeframe, service, and "
                "environment define the task scope; do not create a checked "
                "evidence item for them or list the user as an evidence tool. "
                "blocked/needs_clarification explain the "
                "precise gap. This is shared state, not "
                "another research step."
            ),
            func=update,
            args_schema=InvestigationInput,
            agent_roles=roles,
        ),
        ToolDef(
            name="read_investigation_evidence",
            description=(
                "Read exact cached evidence from an "
                "older-result excerpt or a large-result batch by "
                "evidence_id, literal pattern, character offset or zero-based batch. "
                "Large structured results are relevance-ranked and kept record-complete "
                "where possible; oversized entries are marked as fragments. Use next_batch "
                "to fetch more. Read every batch needed to establish completeness or absence. "
                "No external call or new investigation."
            ),
            func=lambda evidence_id, pattern="", offset=0, batch=None: evidence_slice(
                current_request_context.get().request_state,
                evidence_id,
                pattern,
                offset,
                batch,
            ),
            args_schema=EvidenceReadInput,
            agent_roles=roles,
        ),
        ToolDef(
            name="process_investigation_evidence",
            description=(
                "Process cached structured MCP evidence locally and return only selected records or fields. "
                "Pass evidence_id, optionally a dot-separated collection_path, filters (all must match), "
                "projected fields, and a row limit. Filters support exact JSON equality, case-insensitive "
                "substring contains, prefix starts_with, and exists. Example: collection_path='deployments', filter namespace "
                "eq 'prod' and name contains 'api', fields ['name','readyReplicas','replicas']. "
                "This does not make another MCP call. Prefer it over reading large JSON into the model; "
                "use read_investigation_evidence for unstructured text or when the cache is not JSON."
            ),
            func=lambda evidence_id, collection_path="", filters=None, fields=None, limit=25: (
                _process_cached_evidence(
                    current_request_context.get().request_state,
                    evidence_id,
                    collection_path,
                    filters or [],
                    fields or [],
                    limit,
                )
            ),
            args_schema=ProcessEvidenceInput,
            agent_roles=roles,
        ),
        ToolDef(
            name="run_local_python",
            description=(
                "Run a local Python 3 script in an isolated subprocess to analyze cached evidence "
                "and compare or inspect secret clipboard references without exposing raw secrets to the model. "
                "Use this to compare {{secret:...}} values (e.g. request vs response x-hs-usertoken), "
                "decode non-sensitive JWT claims (exp/iat/iss/aud), decode base64/protobuf payloads, "
                "or aggregate large cached evidence. Pre-defined helpers: list_secret_keys(), "
                "get_secret('{{secret:key}}'), resolve_secrets(val), list_evidence_ids(), "
                "evidence_status(id), get_evidence(id), get_evidence_json(id), "
                "save_evidence(name, data, summary='', derived_from=None), SHARED_FINDINGS. "
                "Use save_evidence() to persist reusable computed datasets/tables under a clean py:<name> key "
                "with automatic derived_from lineage. Optional `packages` installs "
                "PyPI dependencies into an isolated cache before running. Stdout/stderr are automatically "
                "scrubbed of raw secrets before returning."
            ),
            func=lambda code, packages=None, timeout_seconds=15: _run_local_python(
                current_request_context.get().request_state,
                code,
                packages or [],
                timeout_seconds,
            ),
            args_schema=RunLocalPythonInput,
            agent_roles=roles,
        ),
        ToolDef(
            name="read_shared_findings",
            description=(
                "Read the request-wide findings pad shared by CORE, service agents, "
                "and Knowledge. It stores concise conclusions, evidence links, sources, "
                "and unresolved points. Results are paged in groups of 8 by default; "
                "use next_offset as offset to read more when a needed finding is not "
                "on the current page. No new research call."
            ),
            func=read_shared,
            args_schema=ReadSharedFindingsInput,
            agent_roles=roles,
        ),
        ToolDef(
            name="update_shared_findings",
            description=(
                "Add or update concise request-wide findings for every agent to reuse. "
                "Include short evidence-to-conclusion links and successful source/tool names; "
                "record actual coverage dimensions and whether each is complete, partial, or unknown; "
                "use stable IDs to revise a finding as evidence changes. Do not write private "
                "chain-of-thought; write the checkable evidence links. Keep unresolved items "
                "as open and mark contradictions explicitly."
            ),
            func=update_shared,
            args_schema=UpdateSharedFindingsInput,
            agent_roles=roles,
        ),
    ]
