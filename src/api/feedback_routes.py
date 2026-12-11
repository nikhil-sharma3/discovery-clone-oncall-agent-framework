# pyright: reportUnusedFunction=false

import logging

from flask import jsonify, request

from src.api.types import AgentFlask

logger = logging.getLogger(__name__)


def register_feedback_routes(app: AgentFlask) -> None:
    @app.post("/feedback")
    def submit_feedback():
        if getattr(app.services.audit_log, "enabled", True) is False:
            return jsonify(
                {"error": "Database is disabled; feedback storage is unavailable."}
            ), 503
        body = request.get_json(silent=True) or {}
        query_id = str(body.get("query_id") or "").strip()
        rating = body.get("rating")
        if not query_id or rating is None:
            return jsonify({"error": "query_id and rating are required"}), 400
        if not isinstance(rating, bool):
            return jsonify({"error": "rating must be a boolean (true/false)"}), 400

        email = request.headers.get("X-User-Email", "").strip() or None
        try:
            app.services.audit_log.record_feedback(query_id, rating, email)
            return jsonify(
                {"status": "ok", "query_id": query_id, "rating": rating}
            ), 201
        except Exception:
            logger.exception("[feedback] failed to record feedback")
            return jsonify({"error": "Failed to record feedback"}), 500
