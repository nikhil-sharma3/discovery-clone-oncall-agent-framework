"""Retrieve schema context for native SQL generation."""

import logging

from src.schema.schema_context import SchemaContext
from src.services.memory.agent_memory_postgres import AgentMemoryPostgres

logger = logging.getLogger(__name__)


def build_schema_context(
    schema_context: SchemaContext,
    memory_db: AgentMemoryPostgres | None,
    db_key: str,
    user_question: str,
) -> str:
    """Prefer relevant vector chunks and fall back to the complete schema."""
    chunks = None
    if memory_db:
        try:
            chunks = memory_db.search_by_context_type(
                query=user_question,
                context_type="consolidated",
                limit=3,
                db_key=db_key,
            )
        except Exception as exc:
            logger.warning(
                "[native_sql] schema-memory retrieval failed; "
                "using complete schema: %s",
                exc,
            )

    sections = []
    if chunks:
        logger.info(
            "[native_sql] retrieved %d chunks via vector search",
            len(chunks),
        )
        sections.append("## Relevant Database Schema\n\n" + "\n\n".join(chunks))
    else:
        if memory_db:
            logger.info(
                "[native_sql] no related schema chunks found; using complete schema"
            )
        full_schema = schema_context.get_consolidated_memory()
        if full_schema.strip():
            sections.append(f"## Database Schema\n\n{full_schema}")

    playbook = schema_context.get_query_playbook()
    if playbook.strip():
        sections.append(f"## Query Playbook\n\n{playbook}")

    context = "\n\n".join(sections)
    if not context:
        logger.warning("[native_sql] no schema context available for query")
    elif len(context) // 4 > 15_000:
        logger.warning(
            "[native_sql] schema context very large (~%d tokens)",
            len(context) // 4,
        )
    return context
