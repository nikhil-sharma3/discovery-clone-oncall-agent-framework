import logging

from src.api.app import create_app
from src.config import Config
from src.integrations.slack.client import SlackClient
from src.log.logger import configure_logging
from src.services.metrics import start_metrics_server
from src.settings import setting

configure_logging()
logger = logging.getLogger(__name__)


def _start_with_slack(config: Config):
    api = create_app(config)
    logger.info("Starting Core On-call Agent API...")

    if config.slack and setting("ENABLE_SLACK", "false").lower() == "true":
        if config.slack.app_token and config.slack.bot_token:
            slack_client = SlackClient(services=api.services)
            slack_client.start()
            logger.info("Slack Socket Mode connection starting")
        else:
            logger.error(
                "Slack not started: ENABLE_SLACK=true requires SLACK_APP_TOKEN and SLACK_BOT_TOKEN"
            )
    else:
        logger.info(
            "Slack disabled (set ENABLE_SLACK=true to start the Socket Mode client)"
        )

    api.run(host="0.0.0.0", port=config.api_port)


def main():
    config = Config.load()
    if config.metrics_port == config.api_port:
        raise ValueError("METRICS_PORT must differ from API_PORT")
    logger.info("Starting Core On-call Agent")

    metrics_server, metrics_thread = start_metrics_server(config.metrics_port)
    logger.info("Prometheus metrics listening on port %d", config.metrics_port)
    try:
        _start_with_slack(config)
    except Exception as exc:
        logger.exception("Failed to start Core On-call Agent: %s", exc)
        raise
    finally:
        metrics_server.shutdown()
        metrics_server.server_close()
        metrics_thread.join(timeout=2)


if __name__ == "__main__":
    main()
