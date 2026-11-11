"""LaunchDarkly feature flag service for dynamic configuration."""

import json
import logging
from typing import Any

try:
    import ldclient
    from ldclient.config import Config as LDConfig
    from ldclient.context import Context
except ImportError:
    ldclient: Any = None
    LDConfig: Any = None
    Context: Any = None

logger = logging.getLogger(__name__)


class LaunchDarklyService:
    """LaunchDarkly v6 integration that fetches fresh flag values on each evaluation."""

    def __init__(self, sdk_key: str = "", enabled: bool = True):
        self.enabled = enabled and bool(sdk_key)
        self.ld_client = None

        if self.enabled:
            if ldclient is None or LDConfig is None:
                logger.warning(
                    "[launchdarkly] ldclient not installed. "
                    "Install with: pip install launchdarkly-server-sdk"
                )
                self.enabled = False
                return
            try:
                ld_config = LDConfig(sdk_key)
                ldclient.set_config(ld_config)
                self.ld_client = ldclient.get()
                logger.info("✅ LaunchDarkly initialized")
            except Exception as e:
                logger.warning("[launchdarkly] failed to initialize: %s", e)
                self.enabled = False

    def _get_flag(self, flag_name: str, default):
        if not self.enabled or not self.ld_client:
            return default

        try:
            context = Context.create("global")
            return self.ld_client.variation(flag_name, context, default)
        except Exception as e:
            logger.warning("[launchdarkly] failed to get flag %s: %s", flag_name, e)
            return default

    def get_token_limit(self, default: int = 2_000_000) -> int:
        value = self._get_flag("SERVING_AGENT_TOKEN_LIMIT_HOURLY", default)
        if isinstance(value, int) and value > 0:
            return value
        return default

    def get_model_ids_json(self, flag_name: str, default: dict | None = None) -> dict:
        """Return a JSON-object-valued flag, falling back to ``default``."""
        raw = self._get_flag(flag_name, default if default is not None else {})
        if isinstance(raw, dict):
            return raw
        if isinstance(raw, str) and raw.strip():
            try:
                parsed = json.loads(raw)
                return parsed if isinstance(parsed, dict) else (default or {})
            except (json.JSONDecodeError, TypeError):
                logger.warning("[launchdarkly] flag %s is not valid JSON", flag_name)
                return default or {}
        return default or {}

    def get_enabled_channel_ids(self) -> list[str]:
        return self._get_flag("SERVING_AGENT_CHANNEL_IDS", [])
