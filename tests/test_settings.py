import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from dotenv import dotenv_values

from src import settings
from src.config import Config


class SettingsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.patcher = patch.object(settings, "CONFIG_DIR", self.root)
        self.patcher.start()
        self.addCleanup(self.patcher.stop)
        settings.read_config.cache_clear()
        self.addCleanup(settings.read_config.cache_clear)

    def test_default_yaml_wins_over_nonsecret_environment(self):
        (self.root / "default.yaml").write_text(
            "API_PORT: 8181\nDATABASE_ENABLED: false\nAGENT_MAX_TURNS: 32\n"
        )
        with patch.dict(
            os.environ,
            {
                "API_PORT": "9999",
                "DATABASE_ENABLED": "true",
                "GITHUB_PAT": "secret-from-env",
            },
            clear=True,
        ):
            config = Config.load()
        self.assertEqual(config.api_port, 8181)
        self.assertFalse(config.database_enabled)
        self.assertEqual(config.agent_max_turns, 32)
        self.assertEqual(config.github_pat, "secret-from-env")

    def test_investigation_budgets_use_requested_defaults(self):
        (self.root / "default.yaml").write_text("")
        with patch.dict(os.environ, {}, clear=True):
            config = Config.load()
        self.assertEqual(config.investigation_max_input_tokens, 1_000_000)
        self.assertEqual(config.core_collation_max_input_tokens, 500_000)

    def test_secret_keys_are_rejected_even_when_empty(self):
        for key in [
            "GITHUB_PAT",
            "BIFROST_LLM_API_KEY",
            "SLACK_BOT_TOKEN",
            "HIVE_CDN_DEV",
        ]:
            with self.subTest(key=key):
                settings.read_config.cache_clear()
                (self.root / "default.yaml").write_text(f'{key}: ""\n')
                with self.assertRaisesRegex(ValueError, "credential"):
                    settings.read_config()

    def test_invalid_file_does_not_silently_disable_configuration(self):
        (self.root / "default.yaml").write_text("- invalid mapping\n")
        with self.assertRaises(ValueError):
            settings.read_config()

    def test_env_template_only_contains_secret_names(self):
        template = Path(__file__).resolve().parents[1] / ".env.example"
        self.assertTrue(all(settings.is_secret(key) for key in dotenv_values(template)))
