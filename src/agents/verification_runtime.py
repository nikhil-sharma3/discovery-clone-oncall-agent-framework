import json
import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, field_validator

from src.agents.harness_evidence import compact_harness_evidence


class VerificationVerdict(BaseModel):
    model_config = ConfigDict(extra="ignore")

    is_correct: bool = False
    confidence: float | None = Field(default=None, ge=0, le=1)
    status: Literal["continue", "complete", "blocked", "needs_clarification"] | None = (
        None
    )
    blocker: str = ""
    issues: list[str] = Field(default_factory=list)
    next_investigations: list[str] = Field(default_factory=list)
    summary: str = ""

    @field_validator("issues", "next_investigations", mode="before")
    @classmethod
    def normalize_items(cls, value: Any, info: ValidationInfo) -> list[str]:
        items = value if isinstance(value, list) else [] if value is None else [value]
        cleaned = [str(item).strip() for item in items if str(item).strip()]
        return cleaned[:2] if info.field_name == "next_investigations" else cleaned


def accepted_verdict(
    summary: str, *, confidence: float | None = None
) -> dict[str, Any]:
    verdict = VerificationVerdict(
        is_correct=True, status="complete", confidence=confidence, summary=summary
    )
    return verdict.model_dump(exclude_none=True)


def parse_verdict(text: str) -> dict[str, Any]:
    decoder = json.JSONDecoder()
    for index, character in enumerate(text):
        if character != "{":
            continue
        try:
            value, _ = decoder.raw_decode(text[index:])
            return VerificationVerdict.model_validate(value).model_dump(
                exclude_none=True
            )
        except (json.JSONDecodeError, ValueError):
            continue
    return {
        "is_correct": False,
        "status": "blocked",
        "blocker": "Verification returned invalid JSON.",
        "issues": ["Verification returned invalid JSON."],
        "next_investigations": [],
        "summary": "Verification could not be completed.",
    }


def _repository_evidence(tool_calls: list[dict], budget: int = 64_000) -> str:
    """Union already-bounded code excerpts by file/revision, without cutting batches."""
    files: dict[tuple[str, str, str], dict] = {}
    other = []
    for call in tool_calls:
        if (
            call.get("tool") != "repository_read_files"
            or call.get("dedup")
            or call.get("internal")
        ):
            continue
        for block in str(call.get("output", "")).split("\n\n---\n\n"):
            match = re.match(
                r"Repo: ([^\n]+)\nPath: ([^\n]+)\nRef: ([^\n;]+); file SHA: ([^;\n]*)",
                block,
            )
            lines = re.findall(r"^(\d+): ?(.*)$", block, re.MULTILINE)
            if not match or not lines:
                other.append(block[:1200])
                continue
            repo, path, ref, sha = match.groups()
            key = (repo, path, ref + ":" + sha)
            item = files.setdefault(key, {"ref": ref, "sha": sha, "lines": {}})
            item["lines"].update({int(number): text for number, text in lines})
    sections = []
    remaining = budget
    for (repo, path, _), item in files.items():
        header = (
            f"Repo: {repo}\nPath: {path}\nRef: {item['ref']}; file SHA: {item['sha']}\n"
            f"URL: https://github.com/{repo}/blob/{item['ref']}/{path}\n"
        )
        numbered = []
        previous = None
        for number, text in sorted(item["lines"].items()):
            if previous is not None and number != previous + 1:
                numbered.append(
                    "… [non-contiguous excerpts; intervening lines not read] …"
                )
            numbered.append(f"{number}: {text}")
            previous = number
        section = header + "\n".join(numbered)
        if len(section) > remaining:
            sections.append(
                header
                + (
                    "[Not included: evidence budget reached. Read "
                    "the needed range from the request cache; do "
                    "not treat omitted source as disproven.]"
                )
            )
        else:
            sections.append(section)
            remaining -= len(section)
    return "\n\n---\n\n".join(sections + other)


def format_evidence(tool_calls: list[dict]) -> str:  # noqa: C901
    # Keep evidence from every repository/provider instead of losing an earlier
    # service whenever the latest calls focus on its caller.
    groups: dict[str, list[dict]] = {}
    seen = set()
    for call in reversed(tool_calls):
        if call.get("dedup") or call.get("internal"):
            continue
        if call.get("tool") == "repository_read_files":
            continue  # Merged per file below, rather than sliced across a batch.
        args = call.get("input") or {}
        identity = (call.get("tool"), json.dumps(args, sort_keys=True, default=str))
        if identity in seen:
            continue
        seen.add(identity)
        group = str(
            args.get("repo") or args.get("repository") or call.get("tool", "unknown")
        )
        group = (
            group.removeprefix("https://")
            .removeprefix("github.com/")
            .removeprefix("hotstar/")
        )
        groups.setdefault(group, []).append(call)
    selected = []
    for index in range(12):
        for calls in groups.values():
            if index < len(calls) and len(selected) < 12:
                selected.append(calls[index])
    # Environment findings from older reads remain relevant while other targets
    # are still being searched. Preserve compact execution facts beyond the
    # generic sample rather than silently dropping a previously resolved target.
    for calls in groups.values():
        for call in calls:
            if (
                call not in selected
                and compact_harness_evidence(
                    str(call.get("tool", "")), call.get("output", "")
                )
                is not None
            ):
                selected.append(call)
    repository_evidence = _repository_evidence(tool_calls)
    summaries = [repository_evidence] if repository_evidence else []
    for call in selected:
        output = str(call.get("output", ""))
        harness_facts = compact_harness_evidence(
            str(call.get("tool", "")), call.get("output", "")
        )
        if harness_facts is not None:
            output = harness_facts
        elif str(call.get("tool", "")).startswith("ld_"):
            # LD tools already return bounded selected rules/config subtrees.
            # Cutting their middle can hide the clause/value being verified.
            try:
                snapshot = json.loads(output)
                output = json.dumps(
                    {
                        key: value
                        for key, value in snapshot.items()
                        if key not in {"scope", "source", "cache_ttl_seconds"}
                    },
                    ensure_ascii=False,
                )
            except (ValueError, AttributeError):
                output = output[:1200]
        elif len(output) > 1_200:
            output = output[:650] + "\n… [middle omitted] …\n" + output[-500:]
        tool_input = json.dumps(call.get("input", {}), ensure_ascii=False, default=str)
        summaries.append(
            f"Tool: {call.get('tool', '?')}\nInput: {tool_input[:300]}\nOutput:\n{output}"
        )
    return "\n\n---\n\n".join(summaries) or "No tools were called."
