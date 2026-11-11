# GQL context evidence — 2026-11-10

Scope: operational architecture and customizations, not a complete upstream Apollo
Router analysis. No source repositories were modified. No token values were copied
into context, tool parameters, tracked configuration or this evidence record.

## Source revisions and ownership

- Local hs-core-rust-gql-gateway: `768641c4f6848bfc9e7ef3b6ced0ef7ff23c993f`.
- GitHub `main`, verified with GitHub MCP file reads:
  `0861f94383f2d28ff51d5472011d6f20046b328f`.
- [PR #203](https://github.com/hotstar/hs-core-rust-gql-gateway/pull/203)
  “Feature/gql subgraph response caching”: closed and merged; head
  `68ec8f3186bc6f30eb9373e43300ec8ce126dd98`. The local checkout lacks this plugin.
- Owner identifies the repo as the team fork of Apollo Router, DDS as subgraphs
  owned by the corresponding backend teams, and `config.yaml` as MENA config.
  Reviewed boot selection and inventory `APP_ENV=prod-mena` support the fallback
  filename mapping. Source labels do not establish effective live config values.

## Source locators

Router paths below are relative to hs-core-rust-gql-gateway:

| Concern | Reviewed source |
|---|---|
| Config selection, boot schema | `Dockerfile`, `boot.sh:4`, `boot-download-supergraph.sh` |
| Schema refresh and hot reload | `fetch-supergraph.sh`, `supervisord.conf`, Docker command |
| Environment settings | `config/config.yaml`, `config/config-prod-sgp.yaml`, `config/config-{dev,qa,pp,load}.yaml` |
| CB config merge | `src/apollo-router/src/plugins/traffic_shaping/mod.rs`, `Shaping::merge`, `CircuitBreakerConfig::merge`, `get_cb_config` |
| CB wrapping/enablement | `src/apollo-router/src/router_factory.rs`, CBService construction |
| CB policy, state, instrumentation | `src/apollo-router/src/services/cb_service.rs`; `src/apollo-router/Cargo.toml` failsafe dependency |
| Header-to-context mapping | `src/apollo-router/src/plugins/context_enrichment.rs` |
| DDS fleet routing | `src/apollo-router/src/plugins/fleet_override_url.rs`, `X-Hs-DDS-Fleet` |
| New subgraph cache | Main `src/apollo-router/src/plugins/subquery_cache.rs:33`; config `config-prod-sgp.yaml:122`; PR #203 file diff |
| New cache admission/metrics | Main `subquery_cache.rs:238` successful/error-free condition; `:251` instrument; metadata/passport helper functions |
| Version-sensitive CB accounting | Main `cb_service.rs:254` non-2xx conversion/recovery, also verified at `3aba782`, compared with local future wrapper |

Query ownership evidence: hs-core-widget-binder-query
`domains/foundations/plugins/PlayerInfoWidgetInstance/SportsPlayerInfoWidget/`
contains `query/query.gql`, `query_mapper/mapper.go`, `binder/binder.go`.
Existing reviewed PComp context locators cover `gql_resolver/`,
`api/v2_impl/gql_querier/` and `query_binder/impl_v1/`. Domain/plugin registration
and loaded commits remain separate from the PComp/router image revision.

Inventory source: hs-k8s-app-inventory
`hs-core/hsx-rust-graphql-gateway/manifest.yaml`, its overrides,
`hs-core/page-compositor-gql/manifest.yaml`, and
`overrides/{sgp,eu,develop}.yaml`. Standalone main and PComp graphql processes,
health/metrics ports, Vault references and APP_ENV selectors were inspected.

## EKS observations

Read-only `filter_resources` Pod reads in namespace `hs-core`, four clusters.
Complete namespace fetches reported; workload matches were projected to pod name,
phase, container name/image and APP_ENV/config-path value fields only. No Secret
resource was requested. Example templates were deduplicated by container image
set; this was not a digest-level version audit or exhaustive per-cell report.

| Cluster | Matching pods | Observed modes / sampled router tag suffixes |
|---|---:|---|
| hs-eks-dev-api-aps1 | 2 | Standalone main and PComp graphql sidecar: `0861f94` |
| hs-eks-prod-api-apse1 | 56 | Standalone + sidecars; ordinary `3aba782`, PComp cell-0 `0861f94` |
| hs-eks-prod2-api-apse1 | 22 | PComp fleet sidecars; sampled fleet-4 ordinary `3aba782`, cell-0 `0861f94` |
| hs-eks-prod-api-euw1 | 8 | Standalone + sidecars; ordinary `3aba782`, PComp cell-0 `0861f94` |

Router image repository: `apollo-rust-gateway`. PComp main uses a different image.
Initial filtering by image text `gql|graphql` missed the apollo-rust-gateway image;
the successful Pod reads above used workload names. Do not interpret that earlier
empty image-name filter as absence. APP_ENV/config-path projections were empty;
effective injected env and loaded schema were not established by these reads.

## Hive access and boundaries

Owner supplied six CDN supergraph artifact URLs and the header `X-Hive-CDN-Key`.
All six matching token variable names were present and nonempty in agent `.env`.
URLs were added to that file as `HIVE_CDN_<ENV>_URL`; tracked example tokens are
blank. The screenshot corroborates the load artifact's custom HTTP access shape.

Workstation Python HTTPS probes initially failed certificate verification before
an HTTP response, including a system-CA probe. This is not evidence of rejected
tokens or invalid artifacts. The integration preserves certificate verification
and reports TLS, network, HTTP and invalid-artifact failures separately. Live
schema-access validation is reported independently of source/context verification.

Native macOS curl authenticated all six supplied artifacts successfully (HTTP 200,
valid join__Graph SDL, approximately 229–283 KB). Python/container trust failures
were identified as the Zscaler inspection chain. Local setup exports the public
Zscaler Root CA already installed and trusted in the macOS system keychain,
verifies that trust, and combines it with public CA roots in an ignored bundle.
HIVE_CDN_CA_BUNDLE selects that bundle; Compose mounts it read-only. No TLS
verification bypass or token changes were used.

Final runtime check: the rebuilt Podman agent container successfully downloaded
all six schemas using HiveSchemaClient and the read-only mounted CA bundle. A
packaged read_hive_schema Dev/cdds search returned 939 characters of metadata and
numbered excerpts, compared with approximately 283K characters in that artifact.
109 local tests passed, including credential separation, HTTPS destination and
redirect restrictions, CA verification, cache/failure behavior, bounded reads,
context isolation and existing collaboration tests.
