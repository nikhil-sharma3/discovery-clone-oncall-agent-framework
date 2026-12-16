"""Typed Flask application extensions used by the API package."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from flask import Flask

if TYPE_CHECKING:
    from src.services.service_container import ServiceContainer


class AgentFlask(Flask):
    """Flask app with project-specific attributes attached at startup."""

    services: ServiceContainer

    def __init__(self, import_name: str, **kwargs) -> None:
        kwargs.setdefault("template_folder", str(Path(__file__).with_name("templates")))
        super().__init__(import_name, **kwargs)
