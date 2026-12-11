"""Shared controls for online tool learning across service pods."""

from sqlalchemy import select

from src.db.models import OnlineLearningControl

TOOL_EVOLUTION_KEY = "tool_evolution"
HISTORICAL_PREFILL_KEY = "historical_prefill"


class OnlineLearningControlService:
    def __init__(self, session_factory):
        self._session_factory = session_factory

    @staticmethod
    def enabled_in_session(
        session, *, lock: bool = False, control_key: str = TOOL_EVOLUTION_KEY
    ) -> bool:
        query = select(OnlineLearningControl.enabled).where(
            OnlineLearningControl.control_key == control_key
        )
        if lock:
            query = query.with_for_update(read=True)
        value = session.scalar(query)
        # Missing rows occur only before the additive schema seed runs; preserve
        # the existing always-on behavior until then.
        return True if value is None else bool(value)

    def is_enabled(self, control_key: str = TOOL_EVOLUTION_KEY) -> bool:
        with self._session_factory() as session:
            return self.enabled_in_session(session, control_key=control_key)

    def get_status(self, control_key: str = TOOL_EVOLUTION_KEY) -> dict:
        with self._session_factory() as session:
            record = session.execute(
                select(OnlineLearningControl).where(
                    OnlineLearningControl.control_key == control_key
                )
            ).scalar_one_or_none()
            return {
                "enabled": True if record is None else bool(record.enabled),
                "updated_at": record.updated_at.isoformat() if record else None,
            }

    def set_enabled(self, enabled: bool, control_key: str = TOOL_EVOLUTION_KEY) -> dict:
        with self._session_factory() as session:
            record = session.execute(
                select(OnlineLearningControl)
                .where(OnlineLearningControl.control_key == control_key)
                .with_for_update()
            ).scalar_one_or_none()
            if record is None:
                record = OnlineLearningControl(
                    control_key=control_key,
                    enabled=enabled,
                )
                session.add(record)
            else:
                record.enabled = enabled
            session.commit()
            session.refresh(record)
            return {
                "enabled": bool(record.enabled),
                "updated_at": record.updated_at.isoformat(),
            }
