import logging
import os
from typing import Any

logger = logging.getLogger(__name__)


class SchemaContext:
    """Schema context loader for databases with organized directory structure."""

    SCHEMA_BASE_DIR = os.path.join(os.path.dirname(__file__), "definitions")

    def __init__(
        self,
        db_key: str = "ad_model",
    ):
        self._db_key = db_key
        self._db_dir = os.path.join(self.SCHEMA_BASE_DIR, db_key)
        self._cache: dict[str, Any] = {}

    def get_consolidated_memory(self) -> str:
        if "consolidated_memory" not in self._cache:
            path = os.path.join(self._db_dir, "consolidated_memory.md")
            if not os.path.exists(path):
                logger.warning("Consolidated memory file not found: %s", path)
                return ""
            with open(path, "r") as f:
                self._cache["consolidated_memory"] = f.read()
        return self._cache["consolidated_memory"]

    def get_query_playbook(self) -> str:
        if "playbook" not in self._cache:
            path = os.path.join(self._db_dir, "playbook.yaml")
            if not os.path.exists(path):
                logger.warning("Playbook file not found: %s", path)
                return ""
            with open(path, "r") as f:
                self._cache["playbook"] = f.read()
        return self._cache["playbook"]
