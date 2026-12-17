"""Bounded, cross-team online guidance for MCP and local tools."""

from __future__ import annotations

import hashlib
import json
import logging
import queue
import re
import threading
import time
from collections import defaultdict
from typing import Any

from sqlalchemy import select

from src.agents.tool_selection import mcp_provider_for_tool
from src.db.models import ToolGuidance

logger = logging.getLogger(__name__)
_QUEUE_CAPACITY = 256
_OBSERVATIONS_PER_BATCH = 32
_MAX_GUIDANCE_CHARS = 2000
_MAX_PATTERNS = 12
_MAX_RESPONSE_KEYS = 16
_LARGE_OUTPUT_CHARS = 24_000  # Match the evidence-compaction trigger.
_EMA_ALPHA = 0.2
_SECRET = re.compile(
    r"(?i)(password|secret|credential|authorization|api[_-]?key|access[_-]?token|refresh[_-]?token)"
)
_UUID_RE = re.compile(
    r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
)
_ISO_TS_RE = re.compile(
    r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?\b"
)
_NUMBER_RE = re.compile(r"(?<![A-Za-z0-9_.-])-?\d+(?:\.\d+)?(?![A-Za-z0-9_.-])")
_CANONICAL_PAGING_KEYS = (
    "next_offset",
    "next_cursor",
    "next_page",
    "next_page_token",
    "next_batch",
    "nextPageToken",
    "nextToken",
    "page_token",
    "pageToken",
    "offset",
    "cursor",
    "has_more",
    "hasMore",
    "total",
    "total_count",
    "total_batches",
    "records_total",
)
_PAGING_KEY_RE = re.compile(
    r"(?i)^(?:next_?(?:page(?:_?token)?|offset|cursor|token|batch)|end_?cursor"
    r"|page_?(?:token|size|info)|has_?(?:more|next_?page)|complete"
    r"|total(?:_?(?:count|pages|elements|batches|records|items))?|records_total|offset|cursor)$"
)


def _shape(value: Any) -> str:
    if isinstance(value, dict):
        return "object"
    if isinstance(value, list):
        return "array"
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, (int, float)):
        return "number"
    return "string"


def input_contract_for_tool(tool: Any) -> dict[str, dict[str, Any]]:  # noqa: C901 - extracts bounded schema details
    """Extract bounded, value-free parameter guidance from a live tool schema."""
    schema: dict[str, Any] | None = None
    schema_factory = getattr(
        getattr(tool, "args_schema", None), "model_json_schema", None
    )
    if callable(schema_factory):
        try:
            candidate = schema_factory()
            if isinstance(candidate, dict):
                schema = candidate
        except Exception:
            schema = None
    if schema is None:
        raw_schema = getattr(tool, "params_json_schema", None)
        if isinstance(raw_schema, dict):
            schema = raw_schema
    if not isinstance(schema, dict):
        return {}
    properties = schema.get("properties")
    if not isinstance(properties, dict):
        return {}
    required = set(schema.get("required", []))
    contract: dict[str, dict[str, Any]] = {}
    for name, details in list(properties.items())[:32]:
        if not isinstance(details, dict) or _SECRET.search(str(name)):
            continue
        item: dict[str, Any] = {
            "type": details.get("type", "value"),
            "required": name in required,
        }
        description = details.get("description")
        if isinstance(description, str) and description.strip():
            item["description"] = description.strip()[:240]
        enum = details.get("enum")
        if isinstance(enum, list):
            item["choices"] = [
                value[:80] if isinstance(value, str) else value
                for value in enum[:6]
                if isinstance(value, (str, int, float, bool))
            ]
            item["choices_truncated"] = len(enum) > 6
        for constraint in (
            "minimum",
            "maximum",
            "exclusiveMinimum",
            "exclusiveMaximum",
            "minLength",
            "maxLength",
        ):
            value = details.get(constraint)
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                item[constraint] = value
        contract[str(name)[:100]] = item
    return contract


def _decode(value: Any) -> Any:
    decoded = value
    for _ in range(3):
        if not isinstance(decoded, str):
            break
        try:
            decoded = json.loads(decoded)
        except (TypeError, ValueError):
            break
    return decoded


def classify_failure(output: Any) -> str:
    """Classify common tool errors without retaining the response text."""
    decoded = _decode(output)
    result_text = (
        decoded
        if isinstance(decoded, str)
        else json.dumps(decoded, ensure_ascii=False, default=str)
    ).lower()
    markers = (
        ("authentication", "authentication"),
        ("unauthorized", "authentication"),
        ("unauthenticated", "authentication"),
        ("invalid credentials", "authentication"),
        ("expired token", "authentication"),
        ("permission denied", "authorization"),
        ("forbidden", "authorization"),
        ("access denied", "authorization"),
        ("timeout", "timeout"),
        ("timed out", "timeout"),
        ("rate limit", "rate limit"),
        ("validation error", "input validation"),
        ("validationerror", "input validation"),
        ("typeerror", "input validation"),
        ("type error", "input validation"),
        ("invalid type", "input validation"),
        ("type mismatch", "input validation"),
        ("input should be", "input validation"),
        ("should be a valid", "input validation"),
        ("must be one of", "input validation"),
        ("must be ", "input validation"),
        ("expected ", "input validation"),
        ("missing required", "input validation"),
        ("required", "input validation"),
        ("invalid", "input validation"),
        ("outside the available range", "input validation"),
        ("out of range", "input validation"),
        ("unknown evidence_id", "not found"),
        ("unknown evidence id", "not found"),
        ("not found", "not found"),
        ("does not exist", "not found"),
    )
    return next(
        (kind for marker, kind in markers if marker in result_text),
        "tool-reported error",
    )


def _safe_failure_detail(output: Any, arguments: dict[str, Any]) -> str:
    """Keep a short error template, redacting supplied values and secret-like text."""
    decoded = _decode(output)
    if isinstance(decoded, dict):
        message = next(
            (
                decoded[key]
                for key in ("error", "message", "detail", "reason")
                if isinstance(decoded.get(key), str) and decoded[key].strip()
            ),
            decoded,
        )
    else:
        message = decoded
    text = str(message).replace("\n", " ").replace("\r", " ")
    text = re.sub(r"(?i)^tool error \([^)]*\):\s*", "", text)
    for value in sorted(
        arguments.values(), key=lambda item: len(str(item)), reverse=True
    ):
        if isinstance(value, str) and len(value) >= 3:
            text = text.replace(value, "<input>")
        elif isinstance(value, (int, float)) and not isinstance(value, bool):
            encoded_value = str(value)
            if len(encoded_value) >= 4:
                text = text.replace(encoded_value, "<input>")
    text = re.sub(
        r"(?i)\b(password|secret|credential|authorization|api[_-]?key|access[_-]?token|refresh[_-]?token)\b\s*[:=]\s*[^\s,;]+",
        r"\1=<redacted>",
        text,
    )
    text = re.sub(
        (
            r"(?i)[\"']?(password|secret|credential|authorization|api[_-]?key|"
            r"access[_-]?token|refresh[_-]?token)[\"']?\s*:\s*[\"']?[^\"'`,} ]+"
        ),
        r"\1=<redacted>",
        text,
    )
    text = re.sub(r'"[^"\n]{1,120}"', '"<value>"', text)
    text = re.sub(r"'[^'\n]{1,120}'", "'<value>'", text)
    text = re.sub(r"https?://\S+", "<url>", text)
    text = re.sub(r"\b[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}\b", "<email>", text)
    text = re.sub(r"\b(?:\d{1,3}\.){3}\d{1,3}\b", "<ip>", text)
    text = _UUID_RE.sub("<uuid>", text)
    text = _ISO_TS_RE.sub("<timestamp>", text)
    text = re.sub(r"\b[0-9a-fA-F]{24,}\b", "<id>", text)
    text = _NUMBER_RE.sub("<num>", text)
    text = re.sub(r"\s+", " ", text).strip().lower()
    return text[:160]


def _input_validation_issues(  # noqa: C901 - compares runtime values against schema constraints
    arguments: dict[str, Any], contract: dict[str, dict[str, Any]]
) -> list[dict[str, str]]:
    """Describe schema mismatches without retaining supplied values."""
    issues: list[dict[str, str]] = []
    for name, spec in contract.items():
        if spec.get("required") and name not in arguments:
            issues.append({"field": name, "issue": "missing_required"})
            continue
        if name not in arguments:
            continue
        value = arguments[name]
        expected = spec.get("type")
        expected_types = expected if isinstance(expected, list) else [expected]
        expected_types = [item for item in expected_types if isinstance(item, str)]
        actual = _shape(value)
        type_matches = (
            actual in expected_types
            or ("number" in expected_types and actual == "number")
            or (
                "integer" in expected_types
                and isinstance(value, int)
                and not isinstance(value, bool)
            )
        )
        if expected_types and not type_matches:
            issues.append(
                {
                    "field": name,
                    "issue": "wrong_type",
                    "expected": "/".join(expected_types),
                    "actual": actual,
                }
            )
            continue
        choices = spec.get("choices")
        if (
            isinstance(choices, list)
            and not spec.get("choices_truncated")
            and value not in choices
        ):
            issues.append({"field": name, "issue": "invalid_choice"})
            continue
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            if value < spec.get("minimum", float("-inf")) or value <= spec.get(
                "exclusiveMinimum", float("-inf")
            ):
                issues.append({"field": name, "issue": "below_minimum"})
            elif value > spec.get("maximum", float("inf")) or value >= spec.get(
                "exclusiveMaximum", float("inf")
            ):
                issues.append({"field": name, "issue": "above_maximum"})
        if isinstance(value, str):
            if len(value) < spec.get("minLength", 0):
                issues.append({"field": name, "issue": "too_short"})
            elif len(value) > spec.get("maxLength", float("inf")):
                issues.append({"field": name, "issue": "too_long"})
    return issues


def _input_shape(arguments: Any) -> dict[str, str]:
    if not isinstance(arguments, dict):
        return {}
    return {
        str(key)[:100]: _shape(value)
        for key, value in sorted(arguments.items(), key=lambda item: str(item[0]))[:32]
        if not _SECRET.search(str(key))
    }


def _observation(call: dict[str, Any], usefulness: float | None) -> dict[str, Any]:
    raw_args = (
        call.get("input") if call.get("input") is not None else call.get("arguments")
    )
    if isinstance(raw_args, str):
        raw_args = _decode(raw_args)
    arguments = raw_args if isinstance(raw_args, dict) else {}
    input_shape = _input_shape(arguments)
    raw_contract = call.get("input_contract")
    input_contract = {}
    if isinstance(raw_contract, dict):
        input_contract = {
            str(key)[:100]: value
            for key, value in list(raw_contract.items())[:32]
            if not _SECRET.search(str(key)) and isinstance(value, dict)
        }
    output = _decode(call.get("output", ""))
    output_mapping = output if isinstance(output, dict) else {}
    output_keys = sorted(
        str(key)[:100] for key in output_mapping if not _SECRET.search(str(key))
    )[:_MAX_RESPONSE_KEYS]
    output_shapes = {
        str(key)[:100]: _shape(value)
        for key, value in list(output_mapping.items())[:_MAX_RESPONSE_KEYS]
        if not _SECRET.search(str(key))
    }
    collection_sizes = {
        str(key)[:100]: len(value)
        for key, value in list(output_mapping.items())[:_MAX_RESPONSE_KEYS]
        if isinstance(value, (list, dict)) and not _SECRET.search(str(key))
    }
    # Preserve exact ordering for canonical top-level keys, then append extra/nested paging fields.
    pagination = [key for key in _CANONICAL_PAGING_KEYS if key in output_mapping]
    seen_paging = set(pagination)
    extra_paging: list[str] = []
    for key in list(output_mapping.keys())[:_MAX_RESPONSE_KEYS]:
        key_str = str(key)[:100]
        if (
            key_str not in seen_paging
            and not _SECRET.search(key_str)
            and _PAGING_KEY_RE.match(key_str)
        ):
            extra_paging.append(key_str)
            seen_paging.add(key_str)
    for parent_key, parent_val in list(output_mapping.items())[:_MAX_RESPONSE_KEYS]:
        if not isinstance(parent_val, dict) or _SECRET.search(str(parent_key)):
            continue
        for child_key, child_val in list(parent_val.items())[:_MAX_RESPONSE_KEYS]:
            if _SECRET.search(str(child_key)):
                continue
            if (
                isinstance(child_val, list)
                and len(collection_sizes) < _MAX_RESPONSE_KEYS
            ):
                collection_sizes[f"{str(parent_key)[:48]}.{str(child_key)[:48]}"] = len(
                    child_val
                )
            if _PAGING_KEY_RE.match(str(child_key)):
                nested_name = f"{str(parent_key)[:48]}.{str(child_key)[:48]}"
                if nested_name not in seen_paging:
                    extra_paging.append(nested_name)
                    seen_paging.add(nested_name)
    pagination.extend(sorted(extra_paging))
    pagination = pagination[:24]
    output_text = call.get("output", "")
    output_chars = (
        len(output_text)
        if isinstance(output_text, str)
        else len(json.dumps(output, default=str))
    )
    status = str(call.get("status") or "").strip().lower()
    if status not in {"success", "failure"}:
        if call.get("success") is False:
            status = "failure"
        elif call.get("success") is True:
            status = "success"
        else:
            status = "unknown"
    if status == "failure":
        error_kind = classify_failure(output)
    else:
        error_kind = ""
    input_issues = (
        _input_validation_issues(arguments, input_contract)
        if error_kind == "input validation"
        else []
    )
    failure_detail = (
        _safe_failure_detail(output, arguments)
        if error_kind in {"tool-reported error", "not found"}
        or (error_kind == "input validation" and not input_issues)
        else ""
    )
    return {
        "input_shape": input_shape,
        "input_contract": input_contract,
        "output_keys": output_keys,
        "output_shapes": output_shapes,
        "response_shape": _shape(output),
        "collection_sizes": collection_sizes,
        "pagination": pagination,
        "large_output": output_chars > _LARGE_OUTPUT_CHARS,
        "status": status,
        "error_kind": error_kind,
        "failure_detail": failure_detail,
        "input_issues": input_issues,
        "usefulness": usefulness,
        "retry_input": call.get("_retry_input", ""),
        "retry_outcome": call.get("_retry_outcome", ""),
        **(
            {"efficiency_issue": str(call.get("_efficiency_issue"))[:64]}
            if call.get("_efficiency_issue")
            else {}
        ),
    }


def _pattern_key(observation: dict[str, Any]) -> str:
    return json.dumps(
        observation["input_shape"], sort_keys=True, separators=(",", ":")
    )[:500]


def _merge_stats(  # noqa: C901 - merges bounded observation aggregates
    stats: dict[str, Any], observations: list[dict[str, Any]]
) -> dict[str, Any]:
    patterns = stats.get("patterns") if isinstance(stats.get("patterns"), dict) else {}
    input_contract = (
        stats.get("input_contract")
        if isinstance(stats.get("input_contract"), dict)
        else {}
    )
    for observation in observations:
        input_contract.update(observation["input_contract"])
        key = _pattern_key(observation)
        item = patterns.setdefault(
            key,
            {
                "input_shape": observation["input_shape"],
                "calls": 0,
                "useful": 0,
                "not_useful": 0,
                "unclear": 0,
                "unreviewed": 0,
                "failures": 0,
                "output_keys": {},
                "output_shapes": {},
                "collection_sizes": {},
                "response_shapes": {},
                "pagination": {},
                "large_outputs": 0,
                "errors": {},
                "failure_signatures": {},
                "retries": {},
            },
        )
        for name, default in (
            ("output_keys", {}),
            ("output_shapes", {}),
            ("collection_sizes", {}),
            ("response_shapes", {}),
            ("pagination", {}),
            ("errors", {}),
            ("failure_signatures", {}),
            ("retries", {}),
        ):
            item.setdefault(name, default)
        item["calls"] += 1
        failed = observation["status"] == "failure"
        old_failure_rate = item.get("failure_rate", 0.0)
        item["failure_rate"] = (1 - _EMA_ALPHA) * old_failure_rate + _EMA_ALPHA * float(
            failed
        )
        if not failed and observation["usefulness"] is not None:
            label = observation["usefulness"]
            usefulness_value = max(0.0, min(1.0, label))
            old_usefulness = item.get("usefulness_score")
            item["usefulness_score"] = (
                usefulness_value
                if old_usefulness is None
                else (1 - _EMA_ALPHA) * old_usefulness + _EMA_ALPHA * usefulness_value
            )
        if observation["status"] == "failure":
            item["failures"] += 1
            kind = observation["error_kind"] or "tool-reported error"
            item["errors"][kind] = item["errors"].get(kind, 0) + 1
            signature = json.dumps(
                {
                    "kind": kind,
                    "issues": observation.get("input_issues", []),
                    "detail": observation.get("failure_detail", ""),
                },
                sort_keys=True,
                separators=(",", ":"),
            )
            item["failure_signatures"][signature] = (
                item["failure_signatures"].get(signature, 0) + 1
            )
            if len(item["failure_signatures"]) > 32:
                item["failure_signatures"] = dict(
                    sorted(
                        item["failure_signatures"].items(),
                        key=lambda pair: pair[1],
                        reverse=True,
                    )[:32]
                )
        else:
            label = observation["usefulness"]
            label_name = (
                "unreviewed"
                if label is None
                else "useful"
                if label >= 0.75
                else "not_useful"
                if label <= 0.25
                else "unclear"
            )
            item[label_name] += 1
        for name in observation["output_keys"]:
            item["output_keys"][name] = item["output_keys"].get(name, 0) + 1
        item["output_shapes"].update(observation["output_shapes"])
        item["response_shapes"][observation["response_shape"]] = (
            item["response_shapes"].get(observation["response_shape"], 0) + 1
        )
        for name, size in observation["collection_sizes"].items():
            item["collection_sizes"][name] = (
                item["collection_sizes"].get(name, 0) + size
            )
        for name in observation["pagination"]:
            item["pagination"][name] = item["pagination"].get(name, 0) + 1
        item["large_outputs"] += int(observation["large_output"])
        if observation["retry_input"] and observation["retry_outcome"]:
            retry_key = f"{observation['retry_input']}_{observation['retry_outcome']}"
            item["retries"][retry_key] = item["retries"].get(retry_key, 0) + 1
        eff_issue = observation.get("efficiency_issue")
        if isinstance(eff_issue, str) and eff_issue:
            eff_bucket = item.setdefault("efficiency_issues", {})
            eff_bucket[eff_issue] = eff_bucket.get(eff_issue, 0) + 1
        for field_name in ("output_keys", "output_shapes"):
            fields = item[field_name]
            if len(fields) > 32:
                item[field_name] = dict(
                    sorted(
                        fields.items(),
                        key=lambda pair: pair[1] if isinstance(pair[1], int) else 0,
                        reverse=True,
                    )[:32]
                )
    ranked = sorted(
        patterns.items(),
        key=lambda pair: (pair[1]["calls"], pair[1]["failures"]),
        reverse=True,
    )[:_MAX_PATTERNS]
    return {"patterns": dict(ranked), "input_contract": input_contract}


_EFFICIENCY_GUIDANCE = {
    "duplicate_call": (
        "Identical calls were repeated {count} time(s) in the same run; reuse prior "
        "results instead of repeating unchanged arguments."
    ),
    "overlapping_pagination": (
        "Overlapping page or slice ranges occurred {count} time(s); check completion/cursor "
        "fields and advance strictly from the returned next-page, offset, or cursor value."
    ),
    "fragmented_pagination": (
        "Repeated small-page or multi-slice scans occurred {count} time(s); request a larger "
        "supported page size or narrower server-side filters, or process cached JSON in one pass."
    ),
    "uncited_large_output": (
        "Oversized responses went unused {count} time(s); narrow filters, project fewer fields, "
        "or bound item limits before fetching broad collections."
    ),
}


def guidance_from_stats(  # noqa: C901 - renders the compact procedural guide
    stats: dict[str, Any],
    *,
    useful: int | None = None,
    not_useful: int | None = None,
    input_contract: dict[str, dict[str, Any]] | None = None,
) -> str:
    raw_patterns = stats.get("patterns") if isinstance(stats, dict) else None
    patterns = list(raw_patterns.values()) if isinstance(raw_patterns, dict) else []
    raw_contract = stats.get("input_contract") if isinstance(stats, dict) else None
    if input_contract is None:
        input_contract = dict(raw_contract) if isinstance(raw_contract, dict) else {}
    else:
        input_contract = dict(input_contract)
    useful_total = not_useful_total = unclear_total = unreviewed_total = 0
    observed_outputs: dict[str, int] = {}
    output_shapes: dict[str, int] = {}
    collection_sizes: dict[str, int] = {}
    paging: dict[str, int] = {}
    large_outputs = 0
    failures: dict[str, int] = {}
    retry_totals: dict[str, int] = {}
    efficiency_totals: dict[str, int] = {}
    for item in patterns:
        # Read early versions that kept the schema summary inside each pattern.
        input_contract.update(item.get("input_contract") or {})
        useful_total += int(item.get("useful", 0))
        not_useful_total += int(item.get("not_useful", 0))
        unclear_total += int(item.get("unclear", 0))
        unreviewed_total += int(item.get("unreviewed", 0))
        for name, count in item.get("errors", {}).items():
            failures[name] = failures.get(name, 0) + int(count)
        for name, count in item.get("output_keys", {}).items():
            observed_outputs[name] = observed_outputs.get(name, 0) + int(count)
        for name, count in item.get("response_shapes", {}).items():
            output_shapes[name] = output_shapes.get(name, 0) + int(count)
        for name, count in item.get("collection_sizes", {}).items():
            collection_sizes[name] = collection_sizes.get(name, 0) + int(count)
        for name, count in item.get("pagination", {}).items():
            paging[name] = paging.get(name, 0) + int(count)
        large_outputs += int(item.get("large_outputs", 0))
        for name, count in item.get("retries", {}).items():
            retry_totals[name] = retry_totals.get(name, 0) + int(count)
        for name, count in (item.get("efficiency_issues") or {}).items():
            efficiency_totals[name] = efficiency_totals.get(name, 0) + int(count)
    if useful is not None:
        useful_total = useful
    if not_useful is not None:
        not_useful_total = not_useful
    # Put learned failure and retry signals first so _MAX_GUIDANCE_CHARS never
    # truncates them behind verbose parameter descriptions.
    priority_parts: list[str] = []
    parts: list[str] = []

    failure_signals: list[tuple[int, str]] = []
    for item in patterns:
        errors = item.get("errors") if isinstance(item.get("errors"), dict) else {}
        if not errors:
            continue
        shape = (
            item.get("input_shape") if isinstance(item.get("input_shape"), dict) else {}
        )
        fields = sorted(str(name) for name in shape if not _SECRET.search(str(name)))
        input_label = (
            " + ".join(f"`{name}`" for name in fields[:6]) or "unrecorded inputs"
        )
        shape_calls = int(item.get("calls", 0))
        recent_failure_rate = float(item.get("failure_rate", 0.0) or 0.0)
        raw_signatures = item.get("failure_signatures")
        signatures: list[tuple[str, int, list[dict[str, Any]], str]] = []
        if isinstance(raw_signatures, dict) and raw_signatures:
            for raw_signature, count in raw_signatures.items():
                try:
                    decoded_signature = json.loads(raw_signature)
                except (TypeError, ValueError):
                    continue
                if not isinstance(decoded_signature, dict):
                    continue
                issues = decoded_signature.get("issues")
                signatures.append(
                    (
                        str(decoded_signature.get("kind") or "tool-reported error"),
                        int(count),
                        issues if isinstance(issues, list) else [],
                        str(decoded_signature.get("detail") or ""),
                    )
                )
        else:
            # Older records grouped error counts by the same value-free input shape.
            signatures.extend(
                (str(kind), int(count), [], "") for kind, count in errors.items()
            )
        for kind, count, issues, detail in signatures:
            if (
                not isinstance(count, int)
                or count < 2
                or shape_calls <= 0
                or (
                    count / shape_calls <= 0.5
                    and recent_failure_rate < 0.35
                    and not (count >= 5 and recent_failure_rate >= 0.15)
                )
            ):
                continue
            # Access/setup failures are diagnostic, not evidence about tool-use quality.
            if kind in {"authentication", "authorization"}:
                continue
            if kind == "input validation":
                issue_guidance = []
                for issue in issues[:3]:
                    field = str(issue.get("field") or "input")
                    issue_kind = issue.get("issue")
                    field_contract = input_contract.get(field, {})
                    if issue_kind == "wrong_type":
                        issue_guidance.append(
                            f"`{field}` expected {issue.get('expected')} but received {issue.get('actual')}"
                        )
                    elif issue_kind == "missing_required":
                        issue_guidance.append(f"required `{field}` was missing")
                    elif issue_kind == "invalid_choice":
                        choices = field_contract.get("choices", [])
                        allowed = f"; allowed choices: {choices}" if choices else ""
                        issue_guidance.append(
                            f"`{field}` did not match an allowed choice{allowed}"
                        )
                    elif issue_kind == "below_minimum":
                        exclusive = "exclusiveMinimum" in field_contract
                        minimum = field_contract.get(
                            "exclusiveMinimum" if exclusive else "minimum"
                        )
                        relation = "greater than" if exclusive else "at least"
                        issue_guidance.append(f"`{field}` must be {relation} {minimum}")
                    elif issue_kind == "above_maximum":
                        exclusive = "exclusiveMaximum" in field_contract
                        maximum = field_contract.get(
                            "exclusiveMaximum" if exclusive else "maximum"
                        )
                        relation = "less than" if exclusive else "at most"
                        issue_guidance.append(f"`{field}` must be {relation} {maximum}")
                    elif issue_kind == "too_short":
                        issue_guidance.append(
                            f"`{field}` was shorter than {field_contract.get('minLength')} characters"
                        )
                    elif issue_kind == "too_long":
                        issue_guidance.append(
                            f"`{field}` exceeded {field_contract.get('maxLength')} characters"
                        )
                action = (
                    "correct " + "; ".join(issue_guidance) + " before retrying"
                    if issue_guidance
                    else "check those fields and values against the live schema before retrying"
                )
            elif kind == "not found":
                action = (
                    "verify the identifiers and scope against discovery before retrying"
                )
            elif kind in {"timeout", "rate limit"}:
                action = "wait or back off before one safe retry"
            else:
                action = "inspect the exact error and correct its cause before retrying"
            error_label = (
                f"tool error ({detail})"
                if kind == "tool-reported error" and detail
                else "unclassified tool error"
                if kind == "tool-reported error"
                else f"not found ({detail})"
                if kind == "not found" and detail
                else f"input validation ({detail})"
                if kind == "input validation" and detail and not issues
                else str(kind)
            )
            signal = (
                f"Repeated {error_label} occurred {count} times in {shape_calls} "
                f"calls with input fields "
                f"{input_label}; {action}. Values are not retained, so treat this as a "
                "recurrent correlation, not proof that the fields caused the error."
            )
            failure_signals.append((count, signal))
    if failure_signals:
        failure_signals.sort(key=lambda pair: pair[0], reverse=True)
        priority_parts.append(
            "Failure/input signals: "
            + " ".join(signal for _, signal in failure_signals[:2])
        )
    if retry_totals:
        recovered = retry_totals.get("same_input_recovered", 0)
        repeated_failure = retry_totals.get("same_input_still_failed", 0)
        if recovered or repeated_failure:
            priority_parts.append(
                f"Same-input retries recovered {recovered} time(s) and failed "
                f"again {repeated_failure} time(s); this is a small-sample signal, "
                "not a guarantee."
            )
        changed_recovered = retry_totals.get("changed_input_recovered", 0)
        changed_failed = retry_totals.get("changed_input_still_failed", 0)
        if changed_failed >= 2:
            priority_parts.append(
                f"Retrying with changed inputs recovered {changed_recovered} time(s) "
                f"and still failed {changed_failed} time(s); switch to an alternate "
                "tool when the same capability or revision error repeats."
            )

    if efficiency_totals:
        eff_msgs = [
            _EFFICIENCY_GUIDANCE[kind].format(count=count)
            for kind, count in sorted(
                efficiency_totals.items(), key=lambda pair: pair[1], reverse=True
            )
            if count >= 1 and kind in _EFFICIENCY_GUIDANCE
        ]
        if eff_msgs:
            priority_parts.append("Efficiency signals: " + " ".join(eff_msgs[:2]))

    required = [name for name, spec in input_contract.items() if spec.get("required")]
    optional = [
        name for name, spec in input_contract.items() if not spec.get("required")
    ]
    if required:
        required_descriptions = []
        for name in required[:6]:
            description = input_contract[name].get("description", "")
            description = (
                description.strip().rstrip(".") if isinstance(description, str) else ""
            )
            required_descriptions.append(
                f"`{name}`"
                + (
                    f" ({description[0].lower() + description[1:]})"
                    if description
                    else ""
                )
            )
        parts.append("Call with " + ", ".join(required_descriptions) + ".")
    if optional:
        optional_descriptions = []
        for name in optional[:6]:
            description = input_contract[name].get("description", "")
            is_ranked_batch = (
                name == "batch"
                and isinstance(description, str)
                and "relevance-ranked" in description.lower()
            )
            if is_ranked_batch:
                continue
            description = (
                description.strip().rstrip(".") if isinstance(description, str) else ""
            )
            optional_descriptions.append(
                f"`{name}`"
                + (
                    f" ({description[0].lower() + description[1:]})"
                    if description
                    else ""
                )
            )
        if optional_descriptions:
            parts.append("Optional inputs: " + "; ".join(optional_descriptions) + ".")

    output_fields = [
        name
        for name, _ in sorted(
            observed_outputs.items(), key=lambda pair: pair[1], reverse=True
        )[:8]
    ]
    if output_fields and not input_contract:
        parts.append(
            "The response commonly includes "
            + ", ".join(f"`{name}`" for name in output_fields)
            + "."
        )
    elif output_shapes and not input_contract:
        common_shape = max(output_shapes.items(), key=lambda pair: pair[1])[0]
        parts.append(f"Responses are usually {common_shape} values.")
    if {"content", "total_characters"}.issubset(observed_outputs):
        parts.append(
            "Use `content` as the current excerpt and `total_characters` to "
            "gauge the full result size."
        )
    if "next_offset" in paging and "offset" in input_contract:
        parts.append(
            "If more text is needed, pass `next_offset` as the next `offset` and "
            "stop once you have the relevant passage; read to the end only to "
            "verify completeness or absence."
        )
    elif paging:
        parts.append(
            "Check the paging fields `"
            + "`, `".join(sorted(paging))
            + "` before treating the first response as complete."
        )
    batch_description = str(
        input_contract.get("batch", {}).get("description", "")
    ).lower()
    if "batch" in input_contract and "relevance-ranked" in batch_description:
        parts.append(
            "For structured results, start at `batch=0` (highest-ranked); use "
            "`next_batch` to fetch more only as needed. Inspect every batch before "
            "claiming completeness or absence."
        )
    if large_outputs:
        pattern_description = str(
            input_contract.get("pattern", {}).get("description", "")
        ).lower()
        if "pattern" in input_contract and any(
            word in pattern_description
            for word in ("filter", "match", "narrow", "search")
        ):
            parts.append(
                "Large results have occurred; narrow them with `pattern` when "
                "useful, then extract only relevant `content` locally."
            )
        elif "batch" in input_contract and "offset" in input_contract:
            parts.append(
                "Large results have occurred; read only relevant batches and pages, then extract the needed portion locally."
            )
        else:
            parts.append(
                "Large results have occurred; filter or page when supported, then "
                "extract only relevant fields or records locally."
            )
        parts.append(
            "When the framework stores or compacts structured JSON to an `evidence_id`, use "
            "`process_investigation_evidence` to filter records and project only needed fields "
            "locally, or `run_local_python` (`get_evidence_json(id)` / `get_secret(ref)`) for "
            "custom analysis. For unstructured text or non-JSON cached output, use "
            "`read_investigation_evidence` to fetch only the needed excerpt or batch. "
            "`run_python` processes raw attachments; use `run_local_python` for the conversation KV evidence store."
        )
    elif collection_sizes:
        parts.append(
            "When a response contains many records, filter or extract only relevant "
            "items locally before passing evidence onward; avoid forwarding the full collection."
        )

    if useful_total:
        if useful_total < 3:
            parts.append(
                "A useful-evidence signal is linked to a completed finding, but it is still an early pattern."
            )
        else:
            parts.append(
                "This tool has repeatedly supplied evidence linked to completed findings."
            )
        if not_useful_total:
            parts.append(
                "Some calls did not help; adapt the scope to the current evidence "
                "gap instead of treating this pattern as a rule."
            )
    elif unclear_total:
        parts.append(
            "The tool was cited in completed checks, but its contribution is still unclear."
        )
    elif not_useful_total:
        parts.append(
            "Some calls did not support a finding; adjust the scope or arguments before repeating an unchanged request."
        )
    elif unreviewed_total:
        parts.append(
            "Usefulness has not been judged yet, so these observations describe "
            "the schema and response rather than proven effectiveness."
        )

    combined = [*priority_parts, *parts]
    if not combined:
        return (
            "No procedural pattern is established yet. Use the live tool schema, "
            "inspect the returned evidence, and avoid repeating a call without a "
            "new reason."
        )
    return " ".join(combined)[:_MAX_GUIDANCE_CHARS]


def _safe_input_fingerprint(arguments: Any) -> str:
    if not isinstance(arguments, dict):
        return ""
    safe = {
        str(key): value
        for key, value in arguments.items()
        if not _SECRET.search(str(key))
    }
    try:
        payload = json.dumps(safe, sort_keys=True, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return ""
    if len(payload) > 32_000:
        return ""
    return hashlib.sha256(payload.encode("utf-8", errors="replace")).hexdigest()


class OnlineToolGuidance:
    """Evolve a compact MCP/tool guide from useful evidence and failure observations."""

    def __init__(self, session_factory=None, *, evolution_control=None) -> None:
        self._session_factory = session_factory
        self._evolution_control = evolution_control
        self._queue: queue.Queue[dict[str, Any]] | None = None
        if session_factory is not None:
            self._queue = queue.Queue(maxsize=_QUEUE_CAPACITY)
            threading.Thread(
                target=self._worker, name="tool-guidance-writer", daemon=True
            ).start()

    def guidance_for(self, provider: str, tool_name: str, tool: Any = None) -> str:
        if self._session_factory is None:
            return ""
        with self._session_factory() as session:
            record = session.execute(
                select(ToolGuidance).where(
                    ToolGuidance.provider == provider,
                    ToolGuidance.tool_name == tool_name,
                )
            ).scalar_one_or_none()
            stats = record.stats if record and isinstance(record.stats, dict) else {}
            return (
                guidance_from_stats(
                    stats,
                    useful=record.useful,
                    not_useful=record.not_useful,
                    input_contract=input_contract_for_tool(tool) or None,
                )
                if record
                else ""
            )

    def observe_run(  # noqa: C901 - groups and bounds one request's observations
        self, calls: list[dict[str, Any]], usefulness: dict[int, float]
    ) -> dict[str, int]:
        if self._queue is None:
            return {
                "tools": 0,
                "calls": 0,
                "useful": 0,
                "failed": 0,
                "dropped_calls": 0,
            }
        if (
            self._evolution_control is not None
            and not self._evolution_control.is_enabled()
        ):
            return {
                "tools": 0,
                "calls": 0,
                "useful": 0,
                "failed": 0,
                "dropped_calls": 0,
            }
        grouped: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
        previous_failures: dict[tuple[str, str], tuple[str, str]] = {}
        for index, call in enumerate(calls, start=1):
            if not isinstance(call, dict) or call.get("dedup"):
                continue
            tool_name = str(call.get("tool") or "")
            if (
                not tool_name
                or tool_name.startswith("delegate_to_")
                or tool_name in {"save_learning", "search_knowledge"}
                or (call.get("internal") and tool_name != "discover_tools")
            ):
                continue
            provider = mcp_provider_for_tool(tool_name) or "local"
            try:
                observation = _observation(call, usefulness.get(index))
                identity = (provider, tool_name)
                prior = previous_failures.get(identity)
                fingerprint = _safe_input_fingerprint(
                    call.get("input") or call.get("arguments") or {}
                )
                if prior and observation["status"] in {"success", "failure"}:
                    observation["retry_input"] = (
                        "same_input"
                        if fingerprint and fingerprint == prior[0]
                        else "changed_input"
                    )
                    observation["retry_outcome"] = (
                        "recovered"
                        if observation["status"] == "success"
                        else "still_failed"
                    )
                if observation["status"] == "failure":
                    previous_failures[identity] = (
                        fingerprint,
                        observation["error_kind"],
                    )
                else:
                    previous_failures.pop(identity, None)
            except Exception:
                logger.exception(
                    "[tool_guidance] skipped malformed observation for %s/%s",
                    provider,
                    tool_name,
                )
                continue
            grouped[(provider, tool_name)].append(observation)
        queued_tools = 0
        queued_calls = 0
        dropped_calls = 0
        dropped_tools = 0
        queued_observations = []
        for (provider, tool_name), observations in grouped.items():
            queued_for_tool = 0
            for start in range(0, len(observations), _OBSERVATIONS_PER_BATCH):
                batch = observations[start : start + _OBSERVATIONS_PER_BATCH]
                try:
                    self._queue.put_nowait(
                        {
                            "provider": provider,
                            "tool_name": tool_name,
                            "observations": batch,
                        }
                    )
                except queue.Full:
                    dropped_calls += len(observations) - queued_for_tool
                    dropped_tools += 1
                    break
                queued_for_tool += len(batch)
                queued_calls += len(batch)
                queued_observations.extend(batch)
            if queued_for_tool:
                queued_tools += 1
        if dropped_calls:
            logger.warning(
                "[tool_guidance] queue full; dropped %d observations across %d tools",
                dropped_calls,
                dropped_tools,
            )
        return {
            "tools": queued_tools,
            "calls": queued_calls,
            "useful": sum(
                item["usefulness"] is not None and item["usefulness"] >= 0.75
                for item in queued_observations
            ),
            "failed": sum(item["status"] == "failure" for item in queued_observations),
            "dropped_calls": dropped_calls,
        }

    def _worker(self) -> None:
        assert self._queue is not None
        while True:
            payload = self._queue.get()
            try:
                delay = 0.25
                while True:
                    try:
                        self._persist(payload)
                        break
                    except Exception:
                        logger.exception("[tool_guidance] update failed; retrying")
                        time.sleep(delay)
                        delay = min(30.0, delay * 2)
            finally:
                self._queue.task_done()

    def _persist(self, payload: dict[str, Any]) -> None:
        assert self._session_factory is not None
        provider = payload["provider"]
        tool_name = payload["tool_name"]
        with self._session_factory() as session:
            if (
                self._evolution_control is not None
                and not self._evolution_control.enabled_in_session(session, lock=True)
            ):
                session.rollback()
                return
            lock_key = f"tool-guidance:{provider}:{tool_name}"
            from sqlalchemy import func

            session.execute(select(func.pg_advisory_xact_lock(func.hashtext(lock_key))))
            record = session.execute(
                select(ToolGuidance)
                .where(
                    ToolGuidance.provider == provider,
                    ToolGuidance.tool_name == tool_name,
                )
                .with_for_update()
            ).scalar_one_or_none()
            old_stats = (
                record.stats if record and isinstance(record.stats, dict) else {}
            )
            stats = _merge_stats(old_stats, payload["observations"])
            if record is None:
                record = ToolGuidance(
                    provider=provider,
                    tool_name=tool_name,
                    stats=stats,
                    observations=0,
                    useful=0,
                    not_useful=0,
                    failures=0,
                )
                session.add(record)
            else:
                record.stats = stats
            for observation in payload["observations"]:
                record.observations += 1
                record.failures += int(observation["status"] == "failure")
                record.useful += int(
                    observation["usefulness"] is not None
                    and observation["usefulness"] >= 0.75
                )
                record.not_useful += int(
                    observation["usefulness"] is not None
                    and observation["usefulness"] <= 0.25
                )
            record.guidance = guidance_from_stats(
                stats,
                useful=record.useful,
                not_useful=record.not_useful,
            )
            session.commit()
