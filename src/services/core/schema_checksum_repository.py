"""Persist schema-source checksums used to decide whether reseeding is needed."""

import hashlib
import logging
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from src.db.models import SchemaFileChecksum

logger = logging.getLogger(__name__)


def _checksum(content: str) -> str:
    return hashlib.sha256(content.encode()).hexdigest()


def file_needs_seeding(
    session_factory,
    db_key: str,
    file_type: str,
    content: str,
) -> bool:
    """Return whether persisted content differs from the current source."""
    if not content.strip():
        return False

    current_checksum = _checksum(content)
    try:
        with session_factory() as session:
            stored_checksum = session.scalar(
                select(SchemaFileChecksum.checksum).where(
                    SchemaFileChecksum.database_key == db_key,
                    SchemaFileChecksum.file_type == file_type,
                )
            )
    except Exception as exc:
        logger.warning(
            "[native_sql] failed to read %s checksum; reseeding: %s",
            file_type,
            exc,
        )
        return True

    if stored_checksum is None:
        logger.info("[native_sql] %s checksum not found, needs seeding", file_type)
        return True
    if stored_checksum != current_checksum:
        logger.info(
            "[native_sql] %s changed (old: %s, new: %s)",
            file_type,
            stored_checksum[:8],
            current_checksum[:8],
        )
        return True

    logger.debug(
        "[native_sql] %s unchanged (checksum: %s)",
        file_type,
        current_checksum[:8],
    )
    return False


def update_file_checksum(
    session_factory,
    db_key: str,
    file_type: str,
    content: str,
    file_path: str = "",
) -> None:
    """Insert or update a checksum after successful schema seeding."""
    if not content.strip():
        return

    checksum = _checksum(content)
    now = datetime.now(timezone.utc)
    statement = (
        insert(SchemaFileChecksum)
        .values(
            database_key=db_key,
            file_type=file_type,
            file_path=file_path,
            checksum=checksum,
            last_loaded=now,
        )
        .on_conflict_do_update(
            index_elements=[
                SchemaFileChecksum.database_key,
                SchemaFileChecksum.file_type,
            ],
            set_={"checksum": checksum, "last_loaded": now},
        )
    )
    try:
        with session_factory() as session, session.begin():
            session.execute(statement)
    except Exception:
        logger.exception("[native_sql] failed to update %s checksum", file_type)
        return

    logger.debug("[native_sql] updated %s checksum: %s", file_type, checksum[:8])
