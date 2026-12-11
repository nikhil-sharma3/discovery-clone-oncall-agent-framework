from src.api.db_stats_routes import register_db_stats_routes
from src.api.feedback_routes import register_feedback_routes
from src.api.learning_routes import register_learning_routes
from src.api.query_routes import register_query_routes
from src.api.tool_evolution_routes import register_tool_evolution_routes
from src.api.types import AgentFlask


def register_routes(app: AgentFlask) -> None:
    register_query_routes(app)
    register_feedback_routes(app)
    register_learning_routes(app)
    register_db_stats_routes(app)
    register_tool_evolution_routes(app)
