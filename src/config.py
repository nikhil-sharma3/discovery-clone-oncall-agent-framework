import logging
import re
from dataclasses import dataclass, field
from typing import Any, Protocol

from src.agents.team_config import team_config_value
from src.settings import setting

logger = logging.getLogger(__name__)

DEFAULT_MODEL_ID = "openai/gpt-6-luna"
DEFAULT_EMBEDDING_MODEL_ID = "amazon.titan-embed-text-v2:0"
DEFAULT_BIFROST_BASE_URL = "https://bifrost-llm-proxy-alb-0.cmd.hotstar-prod.com/v1"
DEFAULT_BIFROST_EMBEDDING_BASE_URL = (
    "https://origin-bifrost-llm-proxy.cmd.hotstar-prod.com/v1/embeddings"
)
DEFAULT_KNOWLEDGE_SEARCH_MODE = "hybrid"


@dataclass
class DbConfig:
    key: str
    name: str
    description: str
    host: str
    port: int
    db: str
    user: str
    password: str
    db_type: str = "mysql"
    query_timeout_seconds: int = 30
    max_result_rows: int = 50
    agent_roles: list[str] = field(default_factory=list)


@dataclass
class RovoMcpConfig:
    base_url: str
    api_key: str
    confluence_base_url: str = ""
    confluence_api_key: str = ""


@dataclass
class CoralogixMcpConfig:
    """One environment-specific, read-only Coralogix MCP connection."""

    base_url: str
    api_key: str
    environment: str = "nonprod"
    environment_names: list[str] = field(default_factory=list)
    api_key_header: str = "x-bf-vk"
    tool_name: str = "query_dataprime"
    promql_instant_tool_name: str = "query_promql_instant"
    promql_range_tool_name: str = "query_promql_range"


@dataclass
class HiveCdnTarget:
    url: str
    token: str = field(repr=False)


@dataclass
class RemoteReadOnlyMcpConfig:
    """Read-only MCP endpoint exposed to the on-call agents."""

    server: str
    base_url: str
    api_key: str
    api_key_header: str = "x-bf-vk"
    allowed_tools: list[str] = field(default_factory=list)


@dataclass
class PostgresConfig:
    host: str
    port: int
    database: str
    user: str
    password: str
    ssl_mode: str = "prefer"


@dataclass
class SlackConfig:
    app_token: str = field(repr=False)
    bot_token: str = field(repr=False)
    denied_channel_ids: list[str] = field(default_factory=list)
    identity_oncall_bot_user_id: str = ""


LLM_MODEL_ID_FIELDS: tuple[str, ...] = (
    "model_id",
    "knowledge_model_id",
    "sql_model_id",
    "verification_model_id",
)
_LLM_MODEL_ID_FIELD_SET = frozenset(LLM_MODEL_ID_FIELDS)
_MODEL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,254}$")


@dataclass
class LLMConfig:
    model_id: str = DEFAULT_MODEL_ID
    knowledge_model_id: str = DEFAULT_MODEL_ID
    sql_model_id: str = DEFAULT_MODEL_ID
    verification_model_id: str = DEFAULT_MODEL_ID
    base_url: str = DEFAULT_BIFROST_BASE_URL
    api_key: str = ""
    api_key_header: str = "x-bf-vk"
    timeout_seconds: float = 600
    embedding_base_url: str = DEFAULT_BIFROST_EMBEDDING_BASE_URL
    embedding_model_id: str = DEFAULT_EMBEDDING_MODEL_ID
    embedding_dimensions: int = 1024
    embedding_timeout_seconds: float = 60
    reasoning_effort: str | None = "medium"


LD_LLM_OVERRIDES_FLAG = "SERVING_AGENT_MODEL_IDS"


class EnvReader(Protocol):
    def __call__(self, key: str, default: str = "") -> str: ...


def _load_databases(get: EnvReader) -> list[DbConfig]:
    """Load an optional, generic read-only SQL source for configured services."""
    host, user, password = (
        get("NATIVE_SQL_HOST"),
        get("NATIVE_SQL_USER"),
        get("NATIVE_SQL_PASSWORD"),
    )
    if not all((host, get("NATIVE_SQL_DATABASE"), user, password)):
        return []
    timeout = int(get("QUERY_TIMEOUT_SECONDS", "30"))
    max_rows = int(get("MAX_RESULT_ROWS", "50"))
    agent_roles = [
        "pcomp",
        "gql_router",
        "layout_service",
        "auth_services",
        "deployment",
        "launchdarkly",
        "atlassian",
        "coralogix",
        "core",
    ]
    return [
        DbConfig(
            key=get("NATIVE_SQL_KEY", "platform"),
            name=get("NATIVE_SQL_NAME", "Platform SQL source"),
            description=get(
                "NATIVE_SQL_DESCRIPTION",
                "Read-only SQL source. Add service-specific schema documentation before use.",
            ),
            host=host,
            port=int(get("NATIVE_SQL_PORT", "5432")),
            db=get("NATIVE_SQL_DATABASE", ""),
            user=user,
            password=password,
            db_type=get("NATIVE_SQL_TYPE", "postgresql"),
            query_timeout_seconds=timeout,
            max_result_rows=max_rows,
            agent_roles=agent_roles,
        )
    ]


_LLM_MODEL_ENV_KEYS: dict[str, str] = {
    "model_id": "BIFROST_LLM_MODEL_ID",
    "knowledge_model_id": "BIFROST_LLM_KNOWLEDGE_MODEL_ID",
    "sql_model_id": "BIFROST_LLM_SQL_MODEL_ID",
    "verification_model_id": "BIFROST_LLM_VERIFICATION_MODEL_ID",
}


def _load_llm(get: EnvReader) -> LLMConfig:
    model = get("BIFROST_LLM_MODEL_ID", DEFAULT_MODEL_ID)
    model_ids = {
        field_name: get(_LLM_MODEL_ENV_KEYS[field_name], model) or model
        for field_name in LLM_MODEL_ID_FIELDS
    }
    return LLMConfig(
        **model_ids,
        base_url=get("BIFROST_LLM_BASE_URL", DEFAULT_BIFROST_BASE_URL),
        api_key=get("BIFROST_LLM_API_KEY", ""),
        api_key_header=get("BIFROST_LLM_API_KEY_HEADER", "x-bf-vk"),
        timeout_seconds=float(get("BIFROST_LLM_TIMEOUT_SECONDS", "600")),
        embedding_base_url=get(
            "BIFROST_EMBEDDING_BASE_URL", DEFAULT_BIFROST_EMBEDDING_BASE_URL
        ),
        embedding_model_id=get(
            "BIFROST_EMBEDDING_MODEL_ID", DEFAULT_EMBEDDING_MODEL_ID
        ),
        embedding_dimensions=int(get("BIFROST_EMBEDDING_DIMENSIONS", "1024")),
        embedding_timeout_seconds=float(get("BIFROST_EMBEDDING_TIMEOUT_SECONDS", "60")),
        reasoning_effort=get("BIFROST_LLM_REASONING_EFFORT", "medium").lower(),
    )


@dataclass
class Config:
    databases: list[DbConfig]
    api_port: int
    postgres: PostgresConfig | None = None
    database_enabled: bool = False
    llm: LLMConfig = field(default_factory=LLMConfig)
    launchdarkly_sdk_key: str = ""
    launchdarkly_service_token: str = field(default="", repr=False)
    github_pat: str = field(default="", repr=False)
    harness_api_key: str = field(default="", repr=False)
    harness_base_url: str = "https://app.harness.io"
    harness_account_id: str = ""
    repository_cache_enabled: bool = False
    repository_cache_dir: str = "/tmp/core-oncall-repositories"
    repository_cache_refresh_seconds: int = 300
    repository_cache_warm_enabled: bool = True
    repository_cache_warm_max_per_query: int = 3
    repository_cache_warm_max_mib: int = 3072
    rovo_mcp: RovoMcpConfig | None = None
    coralogix_nonprod_mcp: CoralogixMcpConfig | None = None
    coralogix_prod_mcp: CoralogixMcpConfig | None = None
    # Compatibility alias: legacy CORALOGIX_MCP_* settings map to nonprod.
    coralogix_mcp: CoralogixMcpConfig | None = None
    github_mcp: RemoteReadOnlyMcpConfig | None = None
    sourcebot_mcp: RemoteReadOnlyMcpConfig | None = None
    harness_mcp: RemoteReadOnlyMcpConfig | None = None
    eks_mcp: RemoteReadOnlyMcpConfig | None = None
    slack_mcp: RemoteReadOnlyMcpConfig | None = None
    slack: SlackConfig | None = None
    knowledge_search_mode: str = DEFAULT_KNOWLEDGE_SEARCH_MODE
    token_rate_limit_enabled: bool = False
    rovo_max_calls: int = 0
    sql_max_calls: int = 0
    url_fetch_max_calls: int = 0
    agent_max_turns: int = 24
    investigation_max_input_tokens: int = 1_200_000
    collaboration_max_rounds: int = 3
    core_max_tasks: int = 4
    core_max_parallel_agents: int = 3
    hive_cdn: dict[str, HiveCdnTarget] = field(default_factory=dict)
    hive_cdn_ca_bundle: str = ""
    metrics_port: int = 9090

    @classmethod
    def load(cls) -> "Config":
        def get(key: str, default: str = "") -> str:
            return setting(key, default)

        postgres_host = get("POSTGRES_HOST")
        database_enabled = get("DATABASE_ENABLED", "false").lower() in {
            "true",
            "1",
            "yes",
        }
        postgres = (
            PostgresConfig(
                host=postgres_host,
                port=int(get("POSTGRES_PORT", "5432")),
                database=get("POSTGRES_DB", "agent"),
                user=get("POSTGRES_USER", "agent"),
                password=get("CORE_ONCALL_AGENT_DB_PASSWORD", ""),
                ssl_mode=get("POSTGRES_SSL_MODE", "prefer"),
            )
            if postgres_host and database_enabled
            else None
        )
        rovo_url = "https://origin-bifrost-llm-proxy.cmd.hotstar-prod.com/mcp"
        default_coralogix_url = (
            "https://bifrost-llm-proxy-alb-0.cmd.hotstar-prod.com/mcp"
        )

        def coralogix_mcp_config(
            environment: str, default_environments: str
        ) -> CoralogixMcpConfig | None:
            prefix = f"CORALOGIX_{environment.upper()}_MCP"
            legacy_nonprod = environment == "nonprod"
            api_key = get(
                f"{prefix}_API_KEY",
                get("CORALOGIX_MCP_API_KEY") if legacy_nonprod else "",
            )
            if not api_key:
                return None
            fallback_base_url = (
                get("CORALOGIX_MCP_BASE_URL", default_coralogix_url)
                if legacy_nonprod
                else get("BIFROST_REMOTE_MCP_BASE_URL", default_coralogix_url)
            )
            fallback_header = (
                get("CORALOGIX_MCP_API_KEY_HEADER", "x-bf-vk")
                if legacy_nonprod
                else "x-bf-vk"
            )
            return CoralogixMcpConfig(
                base_url=get(f"{prefix}_BASE_URL", fallback_base_url),
                api_key=api_key,
                environment=environment,
                environment_names=[
                    item.strip()
                    for item in get(
                        f"{prefix}_ENVIRONMENTS",
                        default_environments,
                    ).split(",")
                    if item.strip()
                ],
                api_key_header=get(f"{prefix}_API_KEY_HEADER", fallback_header),
                tool_name=get(
                    f"{prefix}_TOOL_NAME",
                    get("CORALOGIX_MCP_TOOL_NAME", "query_dataprime")
                    if legacy_nonprod
                    else "query_dataprime",
                ),
                promql_instant_tool_name=get(
                    f"{prefix}_PROMQL_INSTANT_TOOL_NAME", "query_promql_instant"
                ),
                promql_range_tool_name=get(
                    f"{prefix}_PROMQL_RANGE_TOOL_NAME", "query_promql_range"
                ),
            )

        coralogix_nonprod_mcp = coralogix_mcp_config(
            "nonprod", "dev,qa,pp,preprod,load"
        )
        coralogix_prod_mcp = coralogix_mcp_config("prod", "prod-sgp,prod-mena")

        remote_mcp_url = get(
            "BIFROST_REMOTE_MCP_BASE_URL",
            "https://bifrost-llm-proxy-alb-0.cmd.hotstar-prod.com/mcp",
        )

        def remote_mcp_config(
            server: str, secret_key: str | None = None
        ) -> RemoteReadOnlyMcpConfig | None:
            prefix = f"BIFROST_{server.upper()}_MCP"
            api_key = get(secret_key or f"{prefix}_API_KEY")
            if not api_key:
                return None
            allowed_tools = get(f"{prefix}_ALLOWED_TOOLS")
            return RemoteReadOnlyMcpConfig(
                server=server,
                base_url=get(f"{prefix}_BASE_URL", remote_mcp_url),
                api_key=api_key,
                api_key_header=get(f"{prefix}_API_KEY_HEADER", "x-bf-vk"),
                allowed_tools=[
                    item.strip() for item in allowed_tools.split(",") if item.strip()
                ],
            )

        github_mcp = remote_mcp_config("github")
        sourcebot_mcp = remote_mcp_config("sourcebot")
        harness_mcp = remote_mcp_config("harness")
        eks_mcp = remote_mcp_config("eks")
        slack_mcp = remote_mcp_config("slack", "SLACK_MCP_TOKEN")
        return cls(
            databases=_load_databases(get) if database_enabled else [],
            database_enabled=database_enabled,
            github_pat=get("GITHUB_PAT"),
            harness_api_key=get("HARNESS_API_KEY"),
            harness_base_url=get("HARNESS_BASE_URL", "https://app.harness.io"),
            harness_account_id=get("HARNESS_ACCOUNT_ID"),
            repository_cache_enabled=get(
                "REPOSITORY_CACHE_ENABLED", "true" if get("GITHUB_PAT") else "false"
            ).lower()
            in {"true", "1", "yes"},
            repository_cache_warm_enabled=get(
                "REPOSITORY_CACHE_WARM_ENABLED", "true"
            ).lower()
            in {"true", "1", "yes"},
            repository_cache_warm_max_per_query=_bounded_int(
                get("REPOSITORY_CACHE_WARM_MAX_PER_QUERY", "3"),
                default=3,
                minimum=1,
                maximum=8,
                setting="REPOSITORY_CACHE_WARM_MAX_PER_QUERY",
            ),
            repository_cache_warm_max_mib=_bounded_int(
                get("REPOSITORY_CACHE_WARM_MAX_MIB", "3072"),
                default=3072,
                minimum=256,
                maximum=65536,
                setting="REPOSITORY_CACHE_WARM_MAX_MIB",
            ),
            repository_cache_dir=get(
                "REPOSITORY_CACHE_DIR", "/tmp/core-oncall-repositories"
            ),
            repository_cache_refresh_seconds=_bounded_int(
                get("REPOSITORY_CACHE_REFRESH_SECONDS", "300"),
                default=300,
                minimum=30,
                maximum=86400,
                setting="REPOSITORY_CACHE_REFRESH_SECONDS",
            ),
            api_port=_bounded_int(
                get("API_PORT", "8080"),
                default=8080,
                minimum=1,
                maximum=65535,
                setting="API_PORT",
            ),
            metrics_port=_bounded_int(
                get("METRICS_PORT", "9090"),
                default=9090,
                minimum=1,
                maximum=65535,
                setting="METRICS_PORT",
            ),
            postgres=postgres,
            llm=_load_llm(get),
            launchdarkly_sdk_key=get("LAUNCHDARKLY_SDK_KEY", ""),
            launchdarkly_service_token=get(
                "LAUNCHDARKLY_SERVICE_TOKEN",
                get("LAUNCHDARKLY_PCOMP_SERVICE_TOKEN", ""),
            ),
            rovo_mcp=RovoMcpConfig(
                base_url=get(
                    "BIFROST_ROVO_MCP_JIRA_BASE_URL",
                    get("BIFROST_ROVO_MCP_BASE_URL", rovo_url),
                ),
                api_key=get(
                    "BIFROST_ROVO_MCP_JIRA_API_KEY",
                    get("BIFROST_ROVO_MCP_API_KEY"),
                ),
                confluence_base_url=get(
                    "BIFROST_ROVO_MCP_CONFLUENCE_BASE_URL", rovo_url
                ),
                confluence_api_key=get("BIFROST_ROVO_MCP_CONFLUENCE_API_KEY", ""),
            ),
            coralogix_nonprod_mcp=coralogix_nonprod_mcp,
            coralogix_prod_mcp=coralogix_prod_mcp,
            coralogix_mcp=coralogix_nonprod_mcp,
            github_mcp=github_mcp,
            sourcebot_mcp=sourcebot_mcp,
            harness_mcp=harness_mcp,
            eks_mcp=eks_mcp,
            slack_mcp=slack_mcp,
            hive_cdn={
                environment: HiveCdnTarget(
                    url=get(f"HIVE_CDN_{suffix}_URL"),
                    token=get(f"HIVE_CDN_{suffix}"),
                )
                for environment, suffix in {
                    "prod-sgp": "PROD_SGP",
                    "prod-mena": "PROD_MENA",
                    "dev": "DEV",
                    "qa": "QA",
                    "pp": "PP",
                    "load": "LOAD",
                }.items()
            },
            hive_cdn_ca_bundle=get("HIVE_CDN_CA_BUNDLE"),
            slack=SlackConfig(
                app_token=get("SLACK_APP_TOKEN", ""),
                bot_token=get("SLACK_BOT_TOKEN", ""),
                denied_channel_ids=[
                    value.strip()
                    for value in get("SLACK_DENIED_CHANNEL_IDS", "").split(",")
                    if value.strip()
                ],
                identity_oncall_bot_user_id=str(
                    team_config_value("identity", "slack.oncall_bot_user_id")
                ),
            ),
            knowledge_search_mode=get(
                "KNOWLEDGE_SEARCH_MODE", DEFAULT_KNOWLEDGE_SEARCH_MODE
            ).lower(),
            token_rate_limit_enabled=get("TOKEN_RATE_LIMIT_ENABLED", "false").lower()
            in {"true", "1", "yes"},
            rovo_max_calls=_bounded_int(
                get("ROVO_MAX_CALLS", "0"),
                default=0,
                minimum=0,
                maximum=10000,
                setting="ROVO_MAX_CALLS",
            ),
            sql_max_calls=_bounded_int(
                get("SQL_MAX_CALLS", "0"),
                default=0,
                minimum=0,
                maximum=10000,
                setting="SQL_MAX_CALLS",
            ),
            url_fetch_max_calls=_bounded_int(
                get("URL_FETCH_MAX_CALLS", "0"),
                default=0,
                minimum=0,
                maximum=10000,
                setting="URL_FETCH_MAX_CALLS",
            ),
            agent_max_turns=_bounded_int(
                get("AGENT_MAX_TURNS", "24"),
                default=24,
                minimum=4,
                maximum=64,
                setting="AGENT_MAX_TURNS",
            ),
            investigation_max_input_tokens=_bounded_int(
                get("INVESTIGATION_MAX_INPUT_TOKENS", "1200000"),
                default=1_200_000,
                minimum=1,
                maximum=1_200_000,
                setting="INVESTIGATION_MAX_INPUT_TOKENS",
            ),
            collaboration_max_rounds=_bounded_int(
                get("COLLABORATION_MAX_ROUNDS", "3"),
                default=3,
                minimum=0,
                maximum=50,
                setting="COLLABORATION_MAX_ROUNDS",
            ),
            core_max_tasks=_bounded_int(
                get("CORE_MAX_TASKS", "4"),
                default=4,
                minimum=1,
                maximum=9,
                setting="CORE_MAX_TASKS",
            ),
            core_max_parallel_agents=_bounded_int(
                get("CORE_MAX_PARALLEL_AGENTS", "3"),
                default=3,
                minimum=1,
                maximum=9,
                setting="CORE_MAX_PARALLEL_AGENTS",
            ),
        )

    def apply_llm_overrides(self, ld_service: Any) -> None:
        get_json = getattr(ld_service, "get_model_ids_json", None)
        if not callable(get_json):
            return
        overrides = get_json(LD_LLM_OVERRIDES_FLAG, {})
        if not isinstance(overrides, dict):
            logger.warning(
                "[config] %s returned %s, expected a JSON object; ignoring",
                LD_LLM_OVERRIDES_FLAG,
                type(overrides).__name__,
            )
            return

        applied = 0
        for attr_name, value in overrides.items():
            if (
                not isinstance(attr_name, str)
                or attr_name not in _LLM_MODEL_ID_FIELD_SET
            ):
                logger.warning(
                    "[config] rejected LaunchDarkly LLM override key=%s: not allowlisted",
                    repr(attr_name)[:80],
                )
                continue
            if not isinstance(value, str):
                logger.warning(
                    "[config] rejected LaunchDarkly LLM override key=%s: expected string, got %s",
                    attr_name,
                    type(value).__name__,
                )
                continue
            model_id = value.strip()
            if not _MODEL_ID_RE.fullmatch(model_id) or "://" in model_id:
                logger.warning(
                    "[config] rejected LaunchDarkly LLM override key=%s: invalid model ID",
                    attr_name,
                )
                continue
            setattr(self.llm, attr_name, model_id)
            applied += 1
        logger.info(
            "Applied %d LLM attribute override(s) from LaunchDarkly flag %s",
            applied,
            LD_LLM_OVERRIDES_FLAG,
        )


def _bounded_int(
    value: str,
    *,
    default: int,
    minimum: int,
    maximum: int,
    setting: str,
) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        logger.warning("Invalid %s=%r; using %d", setting, value, default)
        return default
    if not minimum <= parsed <= maximum:
        logger.warning(
            "%s must be between %d and %d; using %d",
            setting,
            minimum,
            maximum,
            default,
        )
        return default
    return parsed
