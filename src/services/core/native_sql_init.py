"""Initialization utilities for Native SQL Backend."""

import logging
import os

from src.config import Config, DbConfig
from src.schema.schema_context import SchemaContext
from src.services.memory.agent_memory_postgres import AgentMemoryPostgres

from .schema_checksum_repository import file_needs_seeding, update_file_checksum

logger = logging.getLogger(__name__)


def seed_schema_memory(
    config: Config,
    db_config: DbConfig,
    schema_context: SchemaContext,
    memory_db: AgentMemoryPostgres | None,
    split_consolidated_memory_func,
    extract_chunk_summary_func,
) -> None:
    if not memory_db:
        logger.warning(
            "[native_sql] Memory DB not initialized, cannot seed schema memory"
        )
        return

    consolidated_memory = schema_context.get_consolidated_memory()
    consolidated_path = os.path.join(schema_context._db_dir, "consolidated_memory.md")
    checksum_content = (
        f"embedding_provider={config.llm.embedding_model_id}\n\n{consolidated_memory}"
    )

    if not consolidated_memory.strip():
        logger.info("[native_sql] consolidated memory empty, skipping seeding")
        return

    if file_needs_seeding(
        memory_db.session_factory,
        db_config.key,
        "consolidated",
        checksum_content,
    ):
        consolidated_chunks = split_consolidated_memory_func(consolidated_memory)
        logger.info(
            "[native_sql] seeding %d consolidated chunk(s) to memory (db=%s)",
            len(consolidated_chunks),
            db_config.key,
        )

        entries = [
            (chunk, extract_chunk_summary_func(chunk)) for chunk in consolidated_chunks
        ]
        memory_db.replace_text_memories_with_type(
            entries=entries,
            context_type="consolidated",
            db_key=db_config.key,
        )

        logger.info(
            "[native_sql] seeded consolidated memory (%d chars)",
            len(consolidated_memory),
        )

        update_file_checksum(
            memory_db.session_factory,
            db_config.key,
            "consolidated",
            checksum_content,
            str(consolidated_path),
        )
    else:
        logger.info("[native_sql] consolidated memory unchanged, skipping seeding")
