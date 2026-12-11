"""Set both test configuration and credential environment without changing production precedence."""

import os
from contextlib import contextmanager
from unittest.mock import patch

from src import settings


@contextmanager
def settings_env(values, clear=False):
    base = {} if clear else dict(settings.read_config())
    base.update(
        {key: value for key, value in values.items() if not settings.is_secret(key)}
    )
    with (
        patch.dict(os.environ, values, clear=clear),
        patch.object(settings, "read_config", return_value=base),
    ):
        yield
