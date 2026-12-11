import unittest
from contextlib import nullcontext
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import Mock

from src.services.memory.learning_repository import LearningRepository


class LearningGraphTests(unittest.TestCase):
    def test_approved_learning_has_graph_node_even_without_extracted_entities(self):
        session = Mock()
        session.scalar.return_value = 1
        session.execute.return_value.all.return_value = [
            SimpleNamespace(
                memory_id="learning-1",
                question="Auth token routing",
                created_at=datetime(2026, 12, 1),
                metadata_json={
                    "status": "approved",
                    "evidence_checked": True,
                    "facts": [
                        {
                            "statement": "Auth requests use the shared identity gateway for token checks.",
                            "evidence": [],
                            "entities": [],
                            "relations": [],
                        },
                        {
                            "statement": "The identity gateway owns token validation.",
                            "evidence": [],
                            "entities": [
                                {"name": "Identity Gateway", "kind": "service"}
                            ],
                            "relations": [],
                        },
                    ],
                },
            )
        ]
        repository = LearningRepository.__new__(LearningRepository)
        repository._session = lambda: nullcontext(session)

        graph = repository.knowledge_graph_snapshot(max_nodes=10)

        self.assertEqual(graph["approved_learnings"], 1)
        nodes = {node["id"]: node for node in graph["nodes"]}
        learning = nodes["learning:learning-1"]
        self.assertEqual(learning["kind"], "learning")
        self.assertEqual(learning["count"], 2)
        self.assertEqual(nodes["service:identity gateway"]["kind"], "service")
        self.assertEqual(len(graph["edges"]), 1)
        self.assertEqual(graph["edges"][0]["predicate"], "includes")
        self.assertEqual(
            learning["facts"][0]["statement"],
            "Auth requests use the shared identity gateway for token checks.",
        )


if __name__ == "__main__":
    unittest.main()
