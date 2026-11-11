Configuration selection and effective behavior

Sources: Dockerfile; boot.sh; config/config.yaml, config-prod-sgp.yaml,
config-dev.yaml, config-qa.yaml, config-pp.yaml and config-load.yaml.
Docker APOLLO_ROUTER_CONFIG_PATH defaults to /dist/config/config.yaml. boot.sh
overrides it only when /dist/config/config-${APP_ENV}.yaml exists. Inventory's
PComp SGP/eu/develop overrides set APP_ENV to prod-sgp/prod-mena/dev. With the
reviewed file set, prod-mena falls back to config.yaml. Verify env/mounts at the
deployed revision; explicit config-path overrides and future files can change this.

Inspect only relevant sections: supergraph path/listen/introspection; health and
telemetry; headers; plugins; traffic_shaping all/subgraphs; fleet_override_url.
New main spells health_check where the older local source used health-check;
use the actual revision's config/schema instead of applying a new example to an
old binary. Health/readiness, GraphQL and metrics endpoints are separate concerns.

traffic_shaping all supplies defaults; subgraphs entries override named DDS
settings such as timeout, deduplicate_query, compression, rate limiting and custom
circuit_breaker. Effective CB fields merge with fallback fields in Shaping::merge
and CircuitBreakerConfig::merge. Do not infer a DDS's timeout from another env or
only the global default. Distinguish incoming supergraph timeout from DDS timeouts
and caller-side PComp deadlines; the shortest relevant deadline may dominate.

This service's reviewed settings are YAML/env based, not an assumed LD flag.
For example newer subquery cache enablement interpolates RESPONSE_CACHING.
Configuration files, environment substitutions, schema and request-header routing
are separate inputs; source defaults alone are not live values.
