import logging
import os

from src.api.app import create_app
from src.config import Config
from src.integrations.slack.client import SlackClient
from src.log.logger import configure_logging

configure_logging()
logger = logging.getLogger(__name__)


def _start_with_slack(config: Config):
    api = create_app(config)
    logger.info("Starting Core On-call Agent API...")

    if config.slack and os.getenv("ENABLE_SLACK", "false").lower() == "true":
        if config.slack.app_token and config.slack.bot_token:
            slack_client = SlackClient(services=api.services)
            slack_client.start()
            logger.info("Slack Socket Mode connection starting")
        else:
            logger.error("Slack not started: ENABLE_SLACK=true requires SLACK_APP_TOKEN and SLACK_BOT_TOKEN")
    else:
        logger.info("Slack disabled (set ENABLE_SLACK=true to start the Socket Mode client)")

    api.run(host="0.0.0.0", port=config.api_port)


def main():
    config = Config.load()
    logger.info("Starting Core On-call Agent")

    try:
        _start_with_slack(config)
    except Exception as exc:
        logger.exception("Failed to start Core On-call Agent: %s", exc)
        raise


if __name__ == "__main__":
    main()
