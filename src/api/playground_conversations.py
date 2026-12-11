"""Persistence for shareable Playground conversation transcripts."""

import threading
import time
from datetime import datetime, timedelta, timezone
from uuid import UUID

from sqlalchemy import delete, select

from src.db.models import PlaygroundConversationRecord


class PlaygroundConversations:
    def __init__(self, session_factory=None, ttl_seconds=30 * 24 * 60 * 60):
        self._session_factory = session_factory
        self._ttl_seconds = max(60, int(ttl_seconds))
        self._local: dict[str, tuple[float, list[dict]]] = {}
        self._lock = threading.Lock()
        self._last_cleanup = 0.0

    def save(self, conversation_id: str, messages: list[dict]) -> None:
        key = UUID(conversation_id)
        expires_at = datetime.now(timezone.utc) + timedelta(seconds=self._ttl_seconds)
        if self._session_factory is None:
            with self._lock:
                self._local[str(key)] = (expires_at.timestamp(), messages)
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
                record.updated_at = datetime.now(timezone.utc)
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
            return record.messages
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
                self._local = {
                    key: entry for key, entry in self._local.items() if entry[0] > now
                }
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
