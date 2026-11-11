"""LLM-backed native SQL generation and repair prompting."""

import logging
import re
from dataclasses import dataclass

from src.llm.openai_client import extract_response_text
from src.services.memory.agent_memory_postgres import AgentMemoryPostgres

from .native_sql_prompts import (
    SQL_SYSTEM_INSTRUCTIONS,
    build_generation_prompt,
    build_repair_prompt,
)
from .sql_response_parser import extract_sql_from_response

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class GeneratedSql:
    sql: str
    prompt: str


def find_similar_sqls(
    memory_db: AgentMemoryPostgres | None,
    db_key: str,
    user_question: str,
) -> tuple[list[str] | None, float]:
    """Load successful SQL examples without making generation depend on memory."""
    if not memory_db:
        return None, 0.0
    try:
        matches = memory_db.search_similar_usage(
            question=user_question,
            limit=5,
            tool_name_filter="run_sql",
            db_key=db_key,
        )
    except Exception as exc:
        logger.warning(
            "[native_sql] tool-memory search failed; continuing without examples: %s",
            exc,
        )
        return None, 0.0

    sqls = [match.args["sql"] for match in matches if match.args.get("sql")]
    if not sqls:
        return None, 0.0
    logger.info(
        "[native_sql] found %d similar queries in memory for db=%s",
        len(sqls),
        db_key,
    )
    return sqls, matches[0].similarity_score


def normalize_sql_for_comparison(sql: str | None) -> str:
    """Normalize only for duplicate detection; never execute this value."""
    return re.sub(r"\s+", " ", (sql or "").strip().lower())


def generate_sql(
    llm_service,
    model_id: str,
    user_question: str,
    schema_context: str,
    *,
    previous_sql: str | None = None,
    error_message: str | None = None,
    similar_sqls: list[str] | None = None,
    db_type: str = "mysql",
) -> GeneratedSql:
    similar_sqls = _deduplicate_similar_sqls(similar_sqls, previous_sql)
    is_repair = bool(previous_sql and error_message)
    prompt = (
        build_repair_prompt(
            user_question=user_question,
            previous_sql=previous_sql or "",
            error_message=error_message or "",
            schema_context=schema_context,
            similar_sqls=similar_sqls,
            db_type=db_type,
        )
        if is_repair
        else build_generation_prompt(
            user_question=user_question,
            schema_context=schema_context,
            similar_sqls=similar_sqls,
            db_type=db_type,
        )
    )

    logger.info("[NATIVE SQL PROMPT]\n%s", prompt)
    response = llm_service.create_response(
        model=model_id,
        service="native_sql",
        max_output_tokens=32768,
        instructions=SQL_SYSTEM_INSTRUCTIONS,
        input=prompt,
        top_p=0.1,
        reasoning={"effort": "high"},
    )
    logger.info(
        "[NATIVE SQL] call_type=%s prompt_len=%d",
        "repair" if is_repair else "initial",
        len(prompt),
    )
    return GeneratedSql(
        sql=extract_sql_from_response(extract_response_text(response)),
        prompt=prompt,
    )


def _deduplicate_similar_sqls(
    similar_sqls: list[str] | None,
    exclude_sql: str | None,
) -> list[str] | None:
    excluded = normalize_sql_for_comparison(exclude_sql)
    seen = set()
    unique = []
    for sql in similar_sqls or []:
        normalized = normalize_sql_for_comparison(sql)
        if normalized and normalized != excluded and normalized not in seen:
            seen.add(normalized)
            unique.append(sql)
    return unique or None
