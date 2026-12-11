"""Database size and maintenance views for the local workbench."""

import logging

from flask import current_app, jsonify, render_template
from sqlalchemy import func, select, text

from src.api.types import AgentFlask

logger = logging.getLogger(__name__)

_DUPLICATE_COUNTS = text(
    "WITH duplicate_groups AS ("
    " SELECT count(*) AS copies FROM agent_memories"
    " WHERE memory_type = 'knowledge'"
    " AND metadata_json->>'status' IN ('approved', 'pending')"
    " GROUP BY database_key, context_type, embedding_query::text, question,"
    " tool_name, args_json, content, success, metadata_json"
    " HAVING count(*) > 1"
    ") SELECT count(*)::bigint AS groups,"
    " COALESCE(sum(copies - 1), 0)::bigint AS rows FROM duplicate_groups"
)

_DELETE_EXACT_DUPLICATES = text(
    "WITH ranked AS ("
    " SELECT memory_id, row_number() OVER ("
    "  PARTITION BY database_key, context_type, embedding_query::text, question,"
    "   tool_name, args_json, content, success, metadata_json"
    "  ORDER BY created_at, memory_id"
    " ) AS duplicate_rank"
    " FROM agent_memories WHERE memory_type = 'knowledge'"
    " AND metadata_json->>'status' IN ('approved', 'pending')"
    ") DELETE FROM agent_memories AS memory USING ranked"
    " WHERE memory.memory_id = ranked.memory_id"
    " AND ranked.duplicate_rank > 1 RETURNING memory.memory_id"
)

_TRY_COMPACTION_LOCK = 33954005
_TRY_VACUUM_LOCK = 33954006


def _database_stats_page():
    available = getattr(current_app.services, "session_factory", None) is not None
    return render_template("db_stats.html", available=available)


def _database_stats_data():
    session_factory = getattr(current_app.services, "session_factory", None)
    if session_factory is None:
        return jsonify({"error": "Database persistence is disabled."}), 503

    session = session_factory()
    try:
        database_url = session.get_bind().url
        database = (
            session.execute(
                text(
                    "SELECT current_database() AS name, "
                    "pg_database_size(current_database())::bigint AS total_bytes"
                )
            )
            .mappings()
            .one()
        )
        tables = (
            session.execute(
                text(
                    "SELECT n.nspname AS schema, c.relname AS table_name, "
                    "pg_total_relation_size(c.oid)::bigint AS total_bytes, "
                    "pg_relation_size(c.oid)::bigint AS table_bytes, "
                    "pg_indexes_size(c.oid)::bigint AS index_bytes, "
                    "s.n_live_tup::bigint AS live_rows, "
                    "s.n_dead_tup::bigint AS dead_rows "
                    "FROM pg_stat_user_tables s "
                    "JOIN pg_class c ON c.oid = s.relid "
                    "JOIN pg_namespace n ON n.oid = c.relnamespace "
                    "ORDER BY pg_total_relation_size(c.oid) DESC, n.nspname, c.relname"
                )
            )
            .mappings()
            .all()
        )
        learning_types = (
            session.execute(
                text(
                    "SELECT memory_type AS type, count(*)::bigint AS records, "
                    "COALESCE(sum(pg_column_size(agent_memories)), 0)::bigint AS row_payload_bytes "
                    "FROM agent_memories GROUP BY memory_type ORDER BY memory_type"
                )
            )
            .mappings()
            .all()
        )
        duplicates = session.execute(_DUPLICATE_COUNTS).mappings().one()
        return jsonify(
            {
                "database": {
                    **dict(database),
                    "host": database_url.host,
                    "port": database_url.port,
                },
                "tables": [dict(row) for row in tables],
                "table_bytes_total": sum(int(row["total_bytes"]) for row in tables),
                "memory_types": [dict(row) for row in learning_types],
                "exact_learning_duplicates": dict(duplicates),
            }
        )
    except Exception:
        logger.exception("[db_stats] failed to collect database size statistics")
        return jsonify({"error": "Could not read PostgreSQL size statistics."}), 500
    finally:
        session.close()


def _compact_exact_duplicate_learnings():
    session_factory = getattr(current_app.services, "session_factory", None)
    if session_factory is None:
        return jsonify({"error": "Database persistence is disabled."}), 503

    session = session_factory()
    try:
        locked = session.scalar(
            select(func.pg_try_advisory_xact_lock(_TRY_COMPACTION_LOCK))
        )
        if not locked:
            session.rollback()
            return jsonify({"error": "Learning compaction is already running."}), 409
        removed = session.execute(_DELETE_EXACT_DUPLICATES).scalars().all()
        session.commit()
        return jsonify({"removed_records": len(removed)})
    except Exception:
        session.rollback()
        logger.exception("[db_stats] exact learning deduplication failed")
        return jsonify({"error": "Could not compact exact duplicate learnings."}), 500
    finally:
        session.close()


def _vacuum_learning_storage():
    session_factory = getattr(current_app.services, "session_factory", None)
    if session_factory is None:
        return jsonify({"error": "Database persistence is disabled."}), 503

    session = session_factory()
    engine = session.get_bind()
    session.close()
    try:
        with engine.connect().execution_options(
            isolation_level="AUTOCOMMIT"
        ) as connection:
            locked = connection.scalar(
                text("SELECT pg_try_advisory_lock(:lock_key)"),
                {"lock_key": _TRY_VACUUM_LOCK},
            )
            if not locked:
                return jsonify(
                    {"error": "Learning storage maintenance is already running."}
                ), 409
            try:
                before = connection.scalar(
                    text("SELECT pg_total_relation_size('agent_memories'::regclass)")
                )
                connection.exec_driver_sql("VACUUM (ANALYZE) agent_memories")
                after = connection.scalar(
                    text("SELECT pg_total_relation_size('agent_memories'::regclass)")
                )
                return jsonify(
                    {
                        "table_bytes_before": int(before or 0),
                        "table_bytes_after": int(after or 0),
                        "message": (
                            "Dead row space is available for reuse; PostgreSQL may keep "
                            "the table's allocated size."
                        ),
                    }
                )
            finally:
                connection.execute(
                    text("SELECT pg_advisory_unlock(:lock_key)"),
                    {"lock_key": _TRY_VACUUM_LOCK},
                )
    except Exception:
        logger.exception("[db_stats] learning storage vacuum failed")
        return jsonify({"error": "Could not vacuum the learning storage table."}), 500


def register_db_stats_routes(app: AgentFlask) -> None:
    app.add_url_rule("/db-stats", view_func=_database_stats_page, methods=["GET"])
    app.add_url_rule("/db-stats/data", view_func=_database_stats_data, methods=["GET"])
    app.add_url_rule(
        "/db-stats/compact-learnings",
        view_func=_compact_exact_duplicate_learnings,
        methods=["POST"],
    )
    app.add_url_rule(
        "/db-stats/vacuum-learning-storage",
        view_func=_vacuum_learning_storage,
        methods=["POST"],
    )
