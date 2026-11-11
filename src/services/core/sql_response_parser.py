"""Extract executable SQL or schema-refusal sentinels from LLM responses."""

import re

_SQL_FENCE_RE = re.compile(r"```sql\s*(.*?)\s*```", re.DOTALL | re.IGNORECASE)
_SCHEMA_REFUSAL_RE = re.compile(
    r"--\s*ERROR:\s*no matching (table|column) in schema context",
    re.IGNORECASE,
)


def is_schema_refusal_sql(sql: str) -> bool:
    """Return whether SQL contains the model's schema-refusal sentinel."""
    return bool(sql and _SCHEMA_REFUSAL_RE.search(sql))


def extract_sql_from_response(response: str) -> str:
    """Extract SQL without rewriting whitespace or string literals."""
    if not response:
        return ""

    match = _SQL_FENCE_RE.search(response)
    sql = (match.group(1) if match else response).strip()
    if is_schema_refusal_sql(sql):
        return next(
            line.strip()
            for line in sql.splitlines()
            if _SCHEMA_REFUSAL_RE.search(line)
        )
    return sql if not sql or sql.endswith(";") else f"{sql};"
