import logging
from typing import Any

from pydantic import BaseModel, Field

from src.agents.db_registry import DBRegistry
from src.agents.tools.tool_def import ToolDef
from src.config import Config
from src.schema.schema_context import SchemaContext
from src.services.core.native_sql_backend import NativeSqlBackend

logger = logging.getLogger(__name__)


def _render_result(sql: str, explanation: str, trace: dict[str, Any]) -> str:
    result = f"## SQL Query\n```sql\n{sql}\n```\n\n## Explanation\n{explanation}\n\n"
    columns = trace.get("columns") or []
    if columns:
        result += (
            f"## Query Results ({trace.get('row_count', 0)} rows)\n"
            + " | ".join(columns)
            + "\n"
            + " | ".join(["---"] * len(columns))
            + "\n"
        )
        result += "".join(
            " | ".join(str(value) for value in row) + "\n"
            for row in (trace.get("rows") or [])
        )
        result += "\n"
    else:
        result += "## Query Results\nNo rows returned.\n\n"

    result += "## Execution Details\n"
    if trace.get("memory_search"):
        result += "- Used similar-query memory\n"
    result += f"- Generation time: {trace.get('generation_ms', 0)}ms\n"
    if trace.get("llm_calls", 0) > 0:
        result += f"- LLM calls: {trace['llm_calls']}\n"
    if trace.get("repair_attempts", 0) > 0:
        result += f"- Repair attempts: {trace['repair_attempts']}\n"
    return result


def create_native_sql_tools(
    registry: DBRegistry,
    llm: Any,
    memory_db: Any,
    config: Config,
    *,
    agent_role: str | None = None,
) -> list[ToolDef]:
    databases = {}
    for key in registry.keys():
        database = registry.get(key)
        if agent_role is None or agent_role in (database.db_config.agent_roles or []):
            databases[key] = database
    valid_dbs = list(databases)
    if not valid_dbs:
        return []
    db_descriptions = ", ".join(
        f"{key} ({database.db_config.description})"
        for key, database in databases.items()
    )

    backends = {}
    for db_key, database in databases.items():
        backend = NativeSqlBackend(
            config=config,
            db_config=database.db_config,
            llm=llm,
            memory_db=memory_db,
            sql_executor=database.executor,
            schema_context=SchemaContext(db_key=db_key),
        )
        backends[db_key] = backend
        try:
            backend.warmup()
        except Exception as exc:
            logger.warning("NativeSqlBackend warmup failed for db=%s: %s", db_key, exc)

    class RunNativeSqlInput(BaseModel):
        db_key: str = Field(
            description=f"Database to query. Must be one of: {valid_dbs}"
        )
        question: str = Field(
            description="Natural language question to answer with SQL"
        )

    def run_native_sql(db_key: str, question: str) -> str:
        if db_key not in valid_dbs:
            return f"Error: unknown db_key '{db_key}'. Valid options: {valid_dbs}"

        sql, explanation, trace = backends[db_key].generate(question)

        if not sql:
            error_msg = trace.get("error", "Unknown error")
            return f"Error: Failed to generate SQL. {error_msg}"
        return _render_result(sql, explanation, trace)

    tool_agent_roles = sorted(
        set().union(
            *(database.db_config.agent_roles or [] for database in databases.values())
        )
    )

    return [
        ToolDef(
            name="run_native_sql",
            description=(
                f"Query databases using native SQL with memory DB and LLM: {db_descriptions}. "
                "First checks memory for similar queries, then generates SQL using LLM. "
                "Repairs failed queries a few times then stops — never invents tables/columns. "
                "Always use LIMIT and follow the selected database's dialect and playbook."
            ),
            func=run_native_sql,
            args_schema=RunNativeSqlInput,
            agent_roles=tool_agent_roles,
        )
    ]
