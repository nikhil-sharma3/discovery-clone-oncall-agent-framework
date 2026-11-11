"""Prompt builders and system instructions for native SQL generation."""

SQL_SYSTEM_INSTRUCTIONS = (
    "Generate SQL for the user's question using only the supplied schema and "
    "playbook. Follow the output requirements in the request."
)

_SCHEMA_RULES = """- Use only supplied tables and columns; do not infer schema.
- Never query system catalogs or use schema-discovery statements such as `SHOW TABLES`, `SHOW COLUMNS`, or `information_schema`; the supplied schema is authoritative.
- If no schema was supplied or no listed table can answer the question, return `-- ERROR: no matching table in schema context for: <brief reason>`.
- If no listed column is valid, return `-- ERROR: no matching column in schema context for: <brief reason>`.
- Include required business filters only when specified by the schema or playbook.
- Prefer one query with joins over multiple separate queries.
- Format SQL clearly with proper indentation.
- Return only bare SQL or one `-- ERROR: ...` line; do not use Markdown fences."""

_GENERATION_RULES = """- Generate a query that answers the current question.
- Always include `LIMIT 50`."""

_REPAIR_RULES = """- Analyze the database error and make a concrete schema-grounded correction.
- Do not return the same failed SQL; return an `-- ERROR: ...` line when no valid correction exists.
- Ensure the corrected query follows all supplied schema and playbook rules.
- Maintain the original intent of the question.
- Include `LIMIT 50` unless the question explicitly requests more data."""

_POSTGRES_TYPES = frozenset({"postgresql", "postgres", "pg"})


def _dialect_rules(db_type: str) -> str:
    if (db_type or "").lower() in _POSTGRES_TYPES:
        return (
            "- Use PostgreSQL syntax and follow only filters documented in the "
            "supplied schema or playbook. Quote reserved identifiers as needed."
        )
    return (
        "- Use MySQL syntax and follow only filters documented in the supplied "
        "schema or playbook."
    )


def _format_similar_sqls(similar_sqls: list[str] | None) -> str:
    if not similar_sqls:
        return ""

    examples = "\n\n".join(
        f"### Similar Query {index}\n{sql.strip()}"
        for index, sql in enumerate(similar_sqls, 1)
    )
    return f"""\n## Similar Queries from Memory
These may be wrong or from another context; verify schema and intent before reuse.

{examples}
"""


def build_generation_prompt(
    user_question: str,
    schema_context: str,
    similar_sqls: list[str] | None = None,
    db_type: str = "mysql",
) -> str:
    memory_context = _format_similar_sqls(similar_sqls)
    return f"""Generate SQL that answers the user question.

## Schema and Playbook
{schema_context}

## User Question
{user_question}
{memory_context}
## Requirements
{_SCHEMA_RULES}
{_dialect_rules(db_type)}
{_GENERATION_RULES}

Generate the SQL:"""


def build_repair_prompt(
    user_question: str,
    previous_sql: str,
    error_message: str,
    schema_context: str,
    similar_sqls: list[str] | None = None,
    db_type: str = "mysql",
) -> str:
    memory_context = _format_similar_sqls(similar_sqls)
    return f"""Repair the failed SQL while preserving the user's intent.

## Schema and Playbook
{schema_context}

## User Question
{user_question}
{memory_context}
## Failed SQL
{previous_sql}

## Database Error
{error_message}

## Requirements
{_SCHEMA_RULES}
{_dialect_rules(db_type)}
{_REPAIR_RULES}

Generate the corrected SQL:"""


def build_chunk_summary_prompt(chunk: str) -> str:
    return f"""Summarize this schema chunk in 3-5 bullets: table purposes, relationships, query/filter columns, and business rules.

## Schema Chunk
{chunk}
Return only the bullets."""
