"""Typed execution trace for native SQL generation."""

from dataclasses import dataclass
from typing import Any


@dataclass
class NativeSqlTrace:
    generation_ms: int = 0
    memory_search: bool = False
    llm_calls: int = 0
    repair_attempts: int = 0
    error: str | None = None
    prompt: str | None = None
    repair_prompt: str | None = None
    columns: list[str] | None = None
    rows: list[tuple[Any, ...]] | None = None
    row_count: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            name: value
            for name, value in vars(self).items()
            if value is not None or name == "error"
        }
