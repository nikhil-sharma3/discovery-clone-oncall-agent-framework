import re

import sqlparse


class UnsafeQueryError(Exception):
    pass


class SQLValidator:
    """SQL validator that enforces security constraints on SELECT queries."""

    BLOCKED_KEYWORDS = [
        "INSERT",
        "UPDATE",
        "DELETE",
        "DROP",
        "ALTER",
        "TRUNCATE",
        "CREATE",
        "GRANT",
        "REVOKE",
        "EXECUTE",
        "COPY",
        "VACUUM",
        "REINDEX",
        "CLUSTER",
        "COMMENT",
        "LOCK",
        "SET",
        "RESET",
        "BEGIN",
        "COMMIT",
        "ROLLBACK",
        "SAVEPOINT",
        "SHOW",
        "DESCRIBE",
        "EXPLAIN",
    ]

    @staticmethod
    def strip_comments(sql: str) -> str:
        """Remove -- line comments and /* block comments */ from SQL."""
        if sql is None:
            return ""
        sql = re.sub(r"/\*.*?\*/", " ", sql, flags=re.DOTALL)
        sql = re.sub(r"--[^\n]*", " ", sql)
        return sql.strip()

    @staticmethod
    def validate(sql: str) -> str:
        """Validate a single read-only statement and return comment-free SQL."""
        sql = SQLValidator.strip_comments(sql)
        if not sql or not sql.strip():
            raise UnsafeQueryError("Empty query")

        parsed = sqlparse.parse(sql)
        if not parsed:
            raise UnsafeQueryError("Could not parse SQL")

        for statement in parsed:
            stmt_type = statement.get_type()
            if stmt_type and stmt_type.upper() not in ("SELECT", "UNKNOWN"):
                raise UnsafeQueryError(
                    f"Only SELECT queries are allowed. Detected: {stmt_type}"
                )

        normalized = sql.upper().strip()
        for keyword in SQLValidator.BLOCKED_KEYWORDS:
            pattern = rf"(^|;\s*){keyword}\b"
            if re.search(pattern, normalized):
                raise UnsafeQueryError(f"Blocked keyword detected: {keyword}")

        statements = [s for s in parsed if s.get_type() is not None]
        if len(statements) > 1:
            raise UnsafeQueryError("Multiple statements are not allowed")

        return sql
