# pyright: reportUnusedFunction=false

import logging

from flask import jsonify, render_template, request

from src.api.types import AgentFlask

logger = logging.getLogger(__name__)

_LIST_STATUSES = frozenset({"pending", "approved", "rejected"})
_UPDATE_STATUSES = frozenset({"approved", "rejected"})


def _pagination() -> tuple[int, int] | None:
    try:
        limit = min(max(int(request.args.get("limit", "50")), 1), 200)
        offset = max(int(request.args.get("offset", "0")), 0)
        return limit, offset
    except ValueError:
        return None


def register_learning_routes(app: AgentFlask) -> None:  # noqa: C901
    @app.get("/learnings/review")
    def learning_review():
        return render_template("learnings.html")

    memory_db = app.services.memory_db_manager.get()
    if memory_db is None:

        def unavailable(**_params):
            return jsonify({"error": "Database is disabled; learning storage and approval are unavailable."}), 503

        app.add_url_rule("/learnings", "learnings_disabled", unavailable, methods=["GET", "POST"])
        app.add_url_rule("/learnings/<learning_id>", "learning_disabled", unavailable, methods=["PATCH", "DELETE"])
        return

    @app.post("/learnings")
    def create_learning():
        return jsonify(
            {
                "error": (
                    "Free-form learning creation is disabled. Propose cited reusable knowledge through an "
                    "investigation; user-provided statements may be submitted as pending inferences. Use this API "
                    "to review and approve them."
                )
            }
        ), 400

    @app.get("/learnings")
    def list_learnings():
        status = request.args.get("status", "").strip() or None
        db_key = request.args.get("db_key", "").strip() or None
        if status and status not in _LIST_STATUSES:
            return jsonify({"error": "status must be 'pending', 'approved', or 'rejected'"}), 400
        pagination = _pagination()
        if pagination is None:
            return jsonify({"error": "limit and offset must be integers"}), 400
        limit, offset = pagination

        try:
            learnings, total = memory_db.list_learnings(
                status=status,
                db_key=db_key,
                limit=limit,
                offset=offset,
            )
            return jsonify(
                {
                    "status": status,
                    "db_key": db_key,
                    "limit": limit,
                    "offset": offset,
                    "total": total,
                    "count": len(learnings),
                    "learnings": learnings,
                }
            )
        except Exception:
            logger.exception("[learnings] failed to list learnings")
            return jsonify({"error": "Internal error"}), 500

    @app.patch("/learnings/<learning_id>")
    def update_learning(learning_id: str):
        status = ((request.get_json(silent=True) or {}).get("status") or "").strip()
        if not status:
            return jsonify({"error": "status is required"}), 400
        if status not in _UPDATE_STATUSES:
            return jsonify({"error": "status must be 'approved' or 'rejected'"}), 400

        try:
            if not memory_db.update_learning_status(learning_id, status):
                return jsonify({"error": f"Learning not found: {learning_id}"}), 404
            logger.info("[learnings] updated: id=%s status=%s", learning_id, status)
            return jsonify(
                {
                    "memory_id": learning_id,
                    "status": status,
                    "message": f"Learning {status}",
                }
            )
        except ValueError as error:
            return jsonify({"error": str(error)}), 400
        except Exception:
            logger.exception("[learnings] failed to update learning %s", learning_id)
            return jsonify({"error": "Internal error"}), 500

    @app.delete("/learnings/<learning_id>")
    def delete_learning(learning_id: str):
        try:
            if not memory_db.delete_learning(learning_id):
                return jsonify({"error": f"Learning not found: {learning_id}"}), 404
            logger.info("[learnings] deleted: id=%s", learning_id)
            return jsonify({"message": "Learning deleted", "memory_id": learning_id})
        except Exception:
            logger.exception("[learnings] failed to delete learning %s", learning_id)
            return jsonify({"error": "Internal error"}), 500
