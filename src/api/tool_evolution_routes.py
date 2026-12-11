"""Workbench controls for online tool model evolution."""

import logging

from flask import jsonify, request

from src.api.types import AgentFlask
from src.services.online_learning_control import OnlineLearningControlService

logger = logging.getLogger(__name__)


def register_tool_evolution_routes(app: AgentFlask) -> None:
    @app.get("/tool-evolution")
    def tool_evolution_status():
        session_factory = getattr(app.services, "session_factory", None)
        if session_factory is None:
            return jsonify({"error": "Database persistence is disabled."}), 503
        try:
            return jsonify(OnlineLearningControlService(session_factory).get_status())
        except Exception:
            logger.exception("[tool_evolution] status read failed")
            return jsonify({"error": "Could not read tool evolution status."}), 500

    @app.post("/tool-evolution")
    def set_tool_evolution_status():
        session_factory = getattr(app.services, "session_factory", None)
        if session_factory is None:
            return jsonify({"error": "Database persistence is disabled."}), 503
        body = request.get_json(silent=True) or {}
        enabled = body.get("enabled")
        if not isinstance(enabled, bool):
            return jsonify({"error": "enabled must be a boolean."}), 400
        try:
            return jsonify(
                OnlineLearningControlService(session_factory).set_enabled(enabled)
            )
        except Exception:
            logger.exception("[tool_evolution] status update failed")
            return jsonify({"error": "Could not update tool evolution status."}), 500
