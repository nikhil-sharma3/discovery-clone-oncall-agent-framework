"""Persistence for shareable Playground conversation transcripts."""

from __future__ import annotations

import math
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import UUID

from sqlalchemy import String, Text, cast, delete, func, or_, select

from src.db.models import PlaygroundConversationRecord

_MAX_SEARCH_CHARS = 200
_DEFAULT_PAGE_SIZE = 20
_MAX_PAGE_SIZE = 100


def _collapse_whitespace(value: str, limit: int) -> str:
    compact = " ".join(value.split())
    if len(compact) <= limit:
        return compact
    return compact[: max(1, limit - 1)].rstrip() + "…"


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _summarize_conversation(
    conversation_id: str,
    messages: list[dict[str, Any]],
    created_at: datetime | None,
    updated_at: datetime | None,
    expires_at: datetime | None,
) -> dict[str, Any]:
    safe_messages = messages if isinstance(messages, list) else []
    first_user = next(
        (
            str(item.get("content") or "")
            for item in safe_messages
            if isinstance(item, dict) and item.get("role") == "user"
        ),
        "",
    )
    last_message = next(
        (
            str(item.get("content") or "")
            for item in reversed(safe_messages)
            if isinstance(item, dict) and str(item.get("content") or "").strip()
        ),
        "",
    )
    title = _collapse_whitespace(first_user, 140) or "Untitled conversation"
    preview = _collapse_whitespace(last_message, 220)
    return {
        "conversation_id": str(conversation_id),
        "title": title,
        "preview": preview,
        "message_count": len(safe_messages),
        "created_at": created_at.isoformat() if created_at else None,
        "updated_at": updated_at.isoformat() if updated_at else None,
        "expires_at": expires_at.isoformat() if expires_at else None,
    }


def _matches_query(
    conversation_id: str, messages: list[dict[str, Any]], needle: str
) -> bool:
    if not needle:
        return True
    if needle in conversation_id.lower():
        return True
    for item in messages if isinstance(messages, list) else []:
        if not isinstance(item, dict):
            continue
        content = item.get("content")
        if isinstance(content, str) and needle in content.lower():
            return True
    return False


class PlaygroundConversations:
    def __init__(self, session_factory=None, ttl_seconds=30 * 24 * 60 * 60):
        self._session_factory = session_factory
        self._ttl_seconds = max(60, int(ttl_seconds))
        self._local: dict[str, tuple[float, list[dict]]] = {}
        self._local_timestamps: dict[str, tuple[datetime, datetime]] = {}
        self._lock = threading.Lock()
        self._last_cleanup = 0.0

    def save(self, conversation_id: str, messages: list[dict]) -> None:
        key = UUID(conversation_id)
        now = datetime.now(timezone.utc)
        expires_at = now + timedelta(seconds=self._ttl_seconds)
        if self._session_factory is None:
            with self._lock:
                key_str = str(key)
                existing_ts = self._local_timestamps.get(key_str)
                created_at = existing_ts[0] if existing_ts else now
                self._local[key_str] = (expires_at.timestamp(), messages)
                self._local_timestamps[key_str] = (created_at, now)
            self.cleanup_expired()
            return

        session = self._session_factory()
        try:
            record = session.get(PlaygroundConversationRecord, key)
            if record is None:
                record = PlaygroundConversationRecord(
                    conversation_id=key,
                    messages=messages,
                    expires_at=expires_at,
                )
                session.add(record)
            else:
                record.messages = messages
                record.updated_at = now
                record.expires_at = expires_at
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()
        self.cleanup_expired()

    def load(self, conversation_id: str) -> list[dict] | None:
        key = UUID(conversation_id)
        if self._session_factory is None:
            with self._lock:
                entry = self._local.get(str(key))
                if entry is None:
                    return None
                expires_at, messages = entry
                if expires_at <= time.time():
                    self._local.pop(str(key), None)
                    self._local_timestamps.pop(str(key), None)
                    return None
                if not messages:
                    return None
                return messages

        session = self._session_factory()
        try:
            record = session.get(PlaygroundConversationRecord, key)
            if record is None or record.expires_at <= datetime.now(timezone.utc):
                if record is not None:
                    session.delete(record)
                    session.commit()
                return None
            if not record.messages:
                return None
            return record.messages
        finally:
            session.close()

    def list_conversations(  # noqa: C901
        self,
        *,
        query: str = "",
        sort: str = "desc",
        page: int = 1,
        page_size: int = _DEFAULT_PAGE_SIZE,
    ) -> dict[str, Any]:
        normalized_query = str(query or "").strip()[:_MAX_SEARCH_CHARS]
        normalized_sort = "asc" if str(sort or "").strip().lower() == "asc" else "desc"
        normalized_page = max(1, int(page))
        normalized_size = max(1, min(int(page_size), _MAX_PAGE_SIZE))
        offset = (normalized_page - 1) * normalized_size
        now = datetime.now(timezone.utc)

        if self._session_factory is None:
            now_ts = time.time()
            needle = normalized_query.lower()
            with self._lock:
                active_rows = []
                for key_str, (expires_ts, messages) in list(self._local.items()):
                    if expires_ts <= now_ts:
                        self._local.pop(key_str, None)
                        self._local_timestamps.pop(key_str, None)
                        continue
                    if not messages:
                        continue
                    if not _matches_query(key_str, messages, needle):
                        continue
                    created_at, updated_at = self._local_timestamps.get(
                        key_str, (now, now)
                    )
                    expires_at = datetime.fromtimestamp(expires_ts, tz=timezone.utc)
                    active_rows.append(
                        (
                            updated_at,
                            key_str,
                            _summarize_conversation(
                                key_str, messages, created_at, updated_at, expires_at
                            ),
                        )
                    )
            active_rows.sort(
                key=lambda row: (row[0], row[1]),
                reverse=(normalized_sort == "desc"),
            )
            total = len(active_rows)
            items = [row[2] for row in active_rows[offset : offset + normalized_size]]
            return {
                "items": items,
                "total": total,
                "page": normalized_page,
                "page_size": normalized_size,
                "total_pages": math.ceil(total / normalized_size) if total else 0,
                "query": normalized_query,
                "sort": normalized_sort,
            }

        session = self._session_factory()
        try:
            filters: list[Any] = [
                PlaygroundConversationRecord.expires_at > now,
                func.jsonb_array_length(PlaygroundConversationRecord.messages) > 0,
            ]
            if normalized_query:
                pattern = f"%{_escape_like(normalized_query)}%"
                filters.append(
                    or_(
                        cast(
                            PlaygroundConversationRecord.conversation_id, String
                        ).ilike(pattern, escape="\\"),
                        cast(PlaygroundConversationRecord.messages, Text).ilike(
                            pattern, escape="\\"
                        ),
                    )
                )
            total = (
                session.execute(
                    select(func.count())
                    .select_from(PlaygroundConversationRecord)
                    .where(*filters)
                ).scalar_one()
                or 0
            )
            order_by = (
                (
                    PlaygroundConversationRecord.updated_at.asc(),
                    PlaygroundConversationRecord.conversation_id.asc(),
                )
                if normalized_sort == "asc"
                else (
                    PlaygroundConversationRecord.updated_at.desc(),
                    PlaygroundConversationRecord.conversation_id.desc(),
                )
            )
            records = session.scalars(
                select(PlaygroundConversationRecord)
                .where(*filters)
                .order_by(*order_by)
                .offset(offset)
                .limit(normalized_size)
            ).all()
            items = [
                _summarize_conversation(
                    str(record.conversation_id),
                    record.messages,
                    record.created_at,
                    record.updated_at,
                    record.expires_at,
                )
                for record in records
            ]
            return {
                "items": items,
                "total": int(total),
                "page": normalized_page,
                "page_size": normalized_size,
                "total_pages": math.ceil(total / normalized_size) if total else 0,
                "query": normalized_query,
                "sort": normalized_sort,
            }
        finally:
            session.close()

    def cleanup_expired(self) -> None:
        now_monotonic = time.monotonic()
        if now_monotonic - self._last_cleanup < 300:
            return
        self._last_cleanup = now_monotonic
        if self._session_factory is None:
            now = time.time()
            with self._lock:
                expired_keys = [
                    key for key, entry in self._local.items() if entry[0] <= now
                ]
                for key in expired_keys:
                    self._local.pop(key, None)
                    self._local_timestamps.pop(key, None)
            return

        session = self._session_factory()
        try:
            expired = (
                select(PlaygroundConversationRecord.conversation_id)
                .where(
                    PlaygroundConversationRecord.expires_at
                    <= datetime.now(timezone.utc)
                )
                .order_by(PlaygroundConversationRecord.expires_at)
                .limit(500)
                .with_for_update(skip_locked=True)
            )
            session.execute(
                delete(PlaygroundConversationRecord).where(
                    PlaygroundConversationRecord.conversation_id.in_(expired)
                )
            )
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()
