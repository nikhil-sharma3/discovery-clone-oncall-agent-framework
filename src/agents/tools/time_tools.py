from __future__ import annotations

from datetime import datetime, timezone, tzinfo
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, Field

from src.agents.tools.tool_def import ToolDef

_DEFAULT_TZ = "UTC"
_IST = ZoneInfo("Asia/Kolkata")
_MS_THRESHOLD = 10**12


def _resolve_tz(name: str | None) -> tzinfo | None:
    if not name:
        return timezone.utc
    lower = name.lower()
    if lower in ("ist", "asia/kolkata"):
        return _IST
    if lower == "utc":
        return timezone.utc
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return None


class EpochToTimeInput(BaseModel):
    epoch: int = Field(
        description="Single epoch value to convert (seconds or milliseconds)."
    )
    unit: str = Field(
        default="auto",
        description=(
            "Epoch unit: 'ms', 's', or 'auto'. In 'auto' mode values >= 1e12 are treated as ms, smaller values as seconds."
        ),
    )
    tz: str = Field(
        default=_DEFAULT_TZ,
        description="IANA timezone (e.g. 'UTC', 'Asia/Kolkata'). Defaults to UTC.",
    )


class TimeToEpochInput(BaseModel):
    timestamp: str = Field(
        description=(
            "Single ISO-8601 / RFC-3339 timestamp to convert (e.g. '2026-05-12T09:39:24+05:30' or '2026-05-12 09:39:24')."
        )
    )
    output_unit: str = Field(
        default="ms",
        description="Output unit: 'ms' or 's'. Defaults to 'ms'.",
    )
    tz: str = Field(
        default=_DEFAULT_TZ,
        description=(
            "Timezone assumed for naive timestamps (those without an offset). "
            "Ignored when the timestamp already carries a zone. Defaults to UTC."
        ),
    )


class GetCurrentTimeInput(BaseModel):
    tz: str = Field(
        default=_DEFAULT_TZ,
        description="IANA timezone name. Defaults to UTC.",
    )


def _get_current_time(tz: str = _DEFAULT_TZ) -> dict:
    zone = _resolve_tz(tz)
    if zone is None:
        return {"tz": tz, "error": f"unknown timezone: {tz}"}
    now = datetime.now(zone)
    epoch_s = now.timestamp()
    return {
        "tz": tz,
        "iso": now.isoformat(),
        "human": now.strftime("%Y-%m-%d %H:%M:%S %Z"),
        "epoch_ms": int(epoch_s * 1000),
        "epoch_s": int(epoch_s),
    }


def _epoch_to_time(epoch: int, unit: str = "auto", tz: str = _DEFAULT_TZ) -> dict:
    zone = _resolve_tz(tz)
    if zone is None:
        return {"input": epoch, "tz": tz, "error": f"unknown timezone: {tz}"}
    resolved_unit = (
        unit if unit in ("ms", "s") else "ms" if abs(epoch) >= _MS_THRESHOLD else "s"
    )
    seconds = epoch / 1000.0 if resolved_unit == "ms" else float(epoch)
    try:
        dt = datetime.fromtimestamp(seconds, tz=zone)
    except (OverflowError, OSError, ValueError) as exc:
        return {"input": epoch, "error": str(exc)}
    return {
        "input": epoch,
        "unit": resolved_unit,
        "tz": tz,
        "iso": dt.isoformat(),
        "human": dt.strftime("%Y-%m-%d %H:%M:%S %Z"),
    }


def _time_to_epoch(
    timestamp: str, output_unit: str = "ms", tz: str = _DEFAULT_TZ
) -> dict:
    unit = output_unit if output_unit in ("ms", "s") else "ms"
    normalized = timestamp.strip().replace(" ", "T", 1)
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError as exc:
        return {"input": timestamp, "error": f"parse failed: {exc}"}
    if dt.tzinfo is None:
        zone = _resolve_tz(tz)
        if zone is None:
            return {
                "input": timestamp,
                "tz": tz,
                "error": f"unknown timezone: {tz}",
            }
        dt = dt.replace(tzinfo=zone)
    epoch_s = dt.timestamp()
    value = int(epoch_s * 1000) if unit == "ms" else int(epoch_s)
    return {"input": timestamp, "epoch": value, "unit": unit}


def create_time_tools() -> list:
    shared = [
        "pcomp",
        "gql_router",
        "layout_service",
        "auth_services",
        "deployment",
        "launchdarkly",
        "atlassian",
        "coralogix",
        "core",
        "discovery_binders",
        "binder_runtime",
    ]
    return [
        ToolDef(
            name="get_current_time",
            description=(
                "Return the current wall-clock time in the requested timezone. "
                "Output includes ISO string, human-readable string, and epoch in "
                "both ms and s. Call this whenever you need 'now' — never guess."
            ),
            func=_get_current_time,
            args_schema=GetCurrentTimeInput,
            agent_roles=shared,
        ),
        ToolDef(
            name="epoch_to_time",
            description=(
                "Convert ONE epoch value (ms or s, auto-detected by magnitude) "
                "to a human-readable timestamp. Required whenever you need to "
                "report or reason about a timestamp field from another tool — "
                "do not convert epochs by hand. "
                "PARALLEL: when you have multiple epochs to convert, emit one "
                "epoch_to_time tool_use block per value in the SAME turn so "
                "they run in parallel. Do not wait for one result before "
                "calling the next."
            ),
            func=_epoch_to_time,
            args_schema=EpochToTimeInput,
            agent_roles=shared,
        ),
        ToolDef(
            name="time_to_epoch",
            description=(
                "Convert ONE ISO-8601 / RFC-3339 timestamp to epoch (ms or s). "
                "Use this whenever you need an epoch for a query parameter or "
                "comparison — do not compute it by hand. "
                "PARALLEL: when you have multiple timestamps, emit one "
                "time_to_epoch tool_use block per value in the same turn."
            ),
            func=_time_to_epoch,
            args_schema=TimeToEpochInput,
            agent_roles=shared,
        ),
    ]
