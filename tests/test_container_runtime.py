import io
import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError, URLError

from src.config import Config
from src.healthcheck import main
from tests.config_support import settings_env


class HealthcheckTests(unittest.TestCase):
    def test_custom_port_and_healthy_response(self):
        response = io.BytesIO(b'{"status":"ok"}')
        response.status = 200
        with (
            settings_env({"API_PORT": "18080"}, clear=True),
            patch("src.healthcheck.urlopen", return_value=response) as request,
        ):
            self.assertEqual(main(), 0)
        request.assert_called_once_with("http://127.0.0.1:18080/healthz", timeout=5)

    def test_http_network_and_response_failures_are_unhealthy(self):
        errors = [
            HTTPError("http://localhost", 503, "unavailable", {}, None),
            URLError("refused"),
        ]
        for error in errors:
            with (
                self.subTest(error=error),
                patch("src.healthcheck.urlopen", side_effect=error),
            ):
                self.assertEqual(main(), 1)
        for status, body in [
            (503, b'{"status":"ok"}'),
            (200, b'{"status":"error"}'),
            (200, b"invalid"),
            (200, b"[]"),
        ]:
            response = io.BytesIO(body)
            response.status = status
            with (
                self.subTest(status=status, body=body),
                patch("src.healthcheck.urlopen", return_value=response),
            ):
                self.assertEqual(main(), 1)

    def test_invalid_port_never_sends_request(self):
        for port in ["invalid", "0", "65536"]:
            with (
                self.subTest(port=port),
                settings_env({"API_PORT": port}),
                patch("src.healthcheck.urlopen") as request,
            ):
                self.assertEqual(main(), 1)
                request.assert_not_called()


class ContainerRuntimeTests(unittest.TestCase):
    def test_server_uses_injected_port_without_database_configuration(self):
        with settings_env({"API_PORT": "18080"}, clear=True):
            config = Config.load()
        self.assertEqual(config.api_port, 18080)
        self.assertFalse(config.database_enabled)

    def test_entrypoint_forwards_arguments_environment_and_exit_status(self):
        entrypoint = Path(__file__).resolve().parents[1] / "entrypoint.sh"
        result = subprocess.run(
            [
                "sh",
                str(entrypoint),
                sys.executable,
                "-c",
                "import os,sys; print(os.environ['RUNTIME_TEST_VALUE']); sys.exit(7)",
            ],
            env={**os.environ, "RUNTIME_TEST_VALUE": "injected-at-runtime"},
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.stdout.strip(), "injected-at-runtime")
        self.assertEqual(result.returncode, 7)
