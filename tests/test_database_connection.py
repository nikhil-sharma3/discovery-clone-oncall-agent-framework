import unittest
from unittest.mock import Mock, patch

from src.db.database import create_postgres_engine


class DatabaseConnectionTests(unittest.TestCase):
    def test_password_delimiters_do_not_change_connection_target(self):
        password = "fixture@:/?#% password"
        with patch("src.db.database.create_engine", return_value=Mock()) as create:
            create_postgres_engine(
                "db.example.invalid",
                5432,
                "agent",
                "agent",
                password,
                ssl_mode="require",
            )
        url = create.call_args.args[0]
        self.assertEqual(url.password, password)
        self.assertEqual(url.host, "db.example.invalid")
        self.assertEqual(url.database, "agent")
        self.assertEqual(create.call_args.kwargs["connect_args"]["sslmode"], "require")
        self.assertNotIn(password, str(url))
