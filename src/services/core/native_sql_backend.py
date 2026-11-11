"""Orchestrate schema-aware SQL generation, execution, and repair."""

import logging

from src.config import Config, DbConfig
from src.schema.schema_context import SchemaContext
from src.services.memory.agent_memory_postgres import AgentMemoryPostgres
from src.services.sql.sql_executor import SQLExecutor

from .native_sql_chunker import create_chunk_summary_func, split_schema_chunks
from .native_sql_generator import GeneratedSql, find_similar_sqls, generate_sql
from .native_sql_init import seed_schema_memory
from .native_sql_trace import NativeSqlTrace
from .schema_context_retriever import build_schema_context
from .sql_repair_executor import execute_with_repair, is_missing_table_error
from .sql_response_parser import is_schema_refusal_sql

logger = logging.getLogger(__name__)


class NativeSqlBackend:
    """Coordinate the native SQL pipeline for one configured database."""

    def __init__(
        self,
        config: Config,
        db_config: DbConfig,
        llm,
        memory_db: AgentMemoryPostgres | None,
        schema_context: SchemaContext | None = None,
        sql_executor: SQLExecutor | None = None,
    ) -> None:
        self._config = config
        self._db_config = db_config
        self._llm_service = llm
        self._memory_db = memory_db
        self._schema_context = schema_context or SchemaContext()
        self._sql_executor = sql_executor
        logger.info("✅ Native SQL Backend initialized (db=%s)", db_config.key)

    def warmup(self) -> None:
        logger.info("[native_sql] starting warmup for db=%s", self._db_config.key)
        summary_function = create_chunk_summary_func(
            llm_service=self._llm_service,
            model_id=self._config.llm.sql_model_id,
        )
        seed_schema_memory(
            config=self._config,
            db_config=self._db_config,
            schema_context=self._schema_context,
            memory_db=self._memory_db,
            split_consolidated_memory_func=split_schema_chunks,
            extract_chunk_summary_func=summary_function,
        )
        logger.info("[native_sql] warmup complete for db=%s", self._db_config.key)

    def generate(self, user_question: str) -> tuple[str, str, dict]:
        trace = NativeSqlTrace()
        try:
            similar_sqls, best_similarity = find_similar_sqls(
                self._memory_db,
                self._db_config.key,
                user_question,
            )
            trace.memory_search = bool(similar_sqls)
            trace.llm_calls += 1
            generated = self._generate_sql(
                user_question,
                similar_sqls=similar_sqls,
            )
            trace.prompt = generated.prompt

            if not generated.sql:
                logger.warning("[native_sql] LLM failed to generate SQL")
                return self._failure_result(trace)
            if is_schema_refusal_sql(generated.sql):
                trace.error = generated.sql
                logger.warning(
                    "[native_sql] schema refusal: %s",
                    generated.sql,
                )
                return self._failure_result(trace)

            outcome = execute_with_repair(
                sql_executor=self._sql_executor,
                repair_generator=self._generate_sql,
                memory_db=self._memory_db,
                db_key=self._db_config.key,
                sql=generated.sql,
                user_question=user_question,
                trace=trace,
                similar_sqls=similar_sqls,
            )
            if outcome:
                sql, explanation = outcome
                if trace.memory_search:
                    explanation = (
                        "Generated using similar-query memory "
                        f"(similarity: {best_similarity:.2f})"
                    )
                logger.info(
                    "[NATIVE SQL] llm_calls=%d repair_attempts=%d",
                    trace.llm_calls,
                    trace.repair_attempts,
                )
                return sql, explanation, trace.to_dict()

            logger.warning(
                "[NATIVE SQL] failed after %d LLM calls",
                trace.llm_calls,
            )
            return self._failure_result(trace)
        except Exception as exc:
            trace.error = str(exc)
            logger.exception("[native_sql] generation failed")
            return "", str(exc), trace.to_dict()

    def _generate_sql(
        self,
        user_question: str,
        *,
        previous_sql: str | None = None,
        error_message: str | None = None,
        similar_sqls: list[str] | None = None,
    ) -> GeneratedSql:
        schema_context = build_schema_context(
            schema_context=self._schema_context,
            memory_db=self._memory_db,
            db_key=self._db_config.key,
            user_question=user_question,
        )
        return generate_sql(
            llm_service=self._llm_service,
            model_id=self._config.llm.sql_model_id,
            user_question=user_question,
            schema_context=schema_context,
            previous_sql=previous_sql,
            error_message=error_message,
            similar_sqls=similar_sqls,
            db_type=self._db_config.db_type,
        )

    def _failure_result(
        self,
        trace: NativeSqlTrace,
    ) -> tuple[str, str, dict]:
        if trace.error and (
            is_schema_refusal_sql(trace.error) or is_missing_table_error(trace.error)
        ):
            message = trace.error
            logger.info(
                "[native_sql] stopping after schema/table miss for db=%s: %s",
                self._db_config.key,
                message,
            )
        elif trace.memory_search:
            message = "Failed after memory-guided attempts with similar queries"
            trace.error = message
        else:
            message = "Failed after schema-retrieval attempts"
            trace.error = message
        return "", message, trace.to_dict()
