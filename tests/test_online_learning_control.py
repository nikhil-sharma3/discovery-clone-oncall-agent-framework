import unittest
from datetime import datetime, timezone
import threading
from types import SimpleNamespace

from flask import Flask
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker

from src.agents.tool_guidance import OnlineToolGuidance
from src.agents.tool_recommender import OnlineToolRecommender
from src.api.tool_evolution_routes import register_tool_evolution_routes
from src.db.models import OnlineLearningControl, ToolRecommendationWeight
from src.services.online_learning_control import OnlineLearningControlService


class OnlineLearningControlTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite:///:memory:")
        OnlineLearningControl.__table__.create(self.engine)
        self.sessions = sessionmaker(bind=self.engine)
        self.control = OnlineLearningControlService(self.sessions)

    def tearDown(self):
        self.engine.dispose()

    def test_control_routes_toggle_shared_database_state(self):
        app = Flask(__name__)
        app.services = SimpleNamespace(session_factory=self.sessions)
        register_tool_evolution_routes(app)
        client = app.test_client()

        initial = client.get("/tool-evolution")
        self.assertEqual(initial.status_code, 200)
        self.assertTrue(initial.json["enabled"])

        paused = client.post("/tool-evolution", json={"enabled": False})
        self.assertEqual(paused.status_code, 200)
        self.assertFalse(paused.json["enabled"])
        self.assertFalse(client.get("/tool-evolution").json["enabled"])
        self.assertEqual(
            client.post("/tool-evolution", json={"enabled": "false"}).status_code,
            400,
        )

    def test_paused_ranker_drops_pending_updates_but_reads_persisted_weights(self):
        ToolRecommendationWeight.__table__.create(self.engine)
        with self.sessions() as session:
            session.add(
                ToolRecommendationWeight(
                    tool_name="github_read",
                    feature_key="abcdef12",
                    weight=0.7,
                    updates=3,
                    updated_at=datetime.now(timezone.utc),
                )
            )
            session.commit()
        self.control.set_enabled(False)

        ranker = OnlineToolRecommender.__new__(OnlineToolRecommender)
        ranker._session_factory = self.sessions
        ranker._evolution_control = self.control
        ranker._local_weights = {}
        ranker._pending_weights = {("github_read", "abcdef12"): (0.25, 1)}
        ranker._weight_lock = threading.Lock()
        loaded = ranker._load_weights(["github_read"], {"abcdef12"})
        self.assertEqual(loaded[("github_read", "abcdef12")], (0.7, 3))

        ranker._apply_deltas({("github_read", "abcdef12"): 0.5})
        self.assertEqual(
            ranker._pending_weights[("github_read", "abcdef12")], (0.25, 1)
        )

    def test_paused_ranker_writer_does_not_write(self):
        ToolRecommendationWeight.__table__.create(self.engine)
        self.control.set_enabled(False)
        ranker = OnlineToolRecommender.__new__(OnlineToolRecommender)
        ranker._session_factory = self.sessions
        ranker._evolution_control = self.control
        ranker._weight_lock = threading.Lock()
        ranker._pending_weights = {("github_read", "abcdef12"): (0.5, 1)}

        persisted = ranker._persist_deltas({("github_read", "abcdef12"): (0.5, 1)})
        self.assertFalse(persisted)
        with self.sessions() as session:
            count = session.scalar(
                select(func.count()).select_from(ToolRecommendationWeight)
            )
        self.assertEqual(count, 0)

    def test_paused_guidance_writer_skips_queued_observations(self):
        self.control.set_enabled(False)
        guidance = OnlineToolGuidance.__new__(OnlineToolGuidance)
        guidance._session_factory = self.sessions
        guidance._evolution_control = self.control

        guidance._persist(
            {
                "provider": "github",
                "tool_name": "github_read",
                "observations": [
                    {
                        "status": "failure",
                        "usefulness": None,
                        "input_shape": {},
                    }
                ],
            }
        )


if __name__ == "__main__":
    unittest.main()
