"""Typed Flask application extensions used by the API package."""

from __future__ import annotations

from typing import TYPE_CHECKING

from flask import Flask

if TYPE_CHECKING:
    from src.services.service_container import ServiceContainer


class AgentFlask(Flask):
    """Flask app with project-specific attributes attached at startup."""

    services: ServiceContainer
