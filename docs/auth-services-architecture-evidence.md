Auth architecture context provenance

Reviewed local code on 2026-11-09. The prompt context is
[`src/agents/context/auth_services.md`](../src/agents/context/auth_services.md),
included only in the Auth Services agent instructions. This records architecture,
not deployed configuration or enabled flags. No application code in the four
service repositories was modified.

| Repository | Reviewed HEAD | Primary evidence |
|---|---|---|
| um-token-validator | b202c271aad8 | `app/main.go`, `app/auth/ext_auth.go`, `app/rule_engine/engine.go`, `app/rule_engine/validator/common_validator/{common_validator,user_token_manager,auth_check}.go`, `app/rule_engine/enricher/proxystate_enricher/proxystate_enricher.go`, `app/filter/{consumer.go,cuckoo/cuckoo.go}` |
| seceng-gateway-enrich-service | eda8b70a54a0 | `src/main/go/com/hotstar/app/controllers/router.go`, `controllers/enrich_handler/enrich_handler.go`, `commons/utils/proxy_state_utils.go`, `config/app_config.go` under that app root |
| um-token-enforcer | 101abc6c14b3 | `app/main.go`, `app/enforce/{kafka_consumer,enforce_event_handler,models,redis,cuckoo}.go`, `app/commons/constants/strings.go` |
| seceng-gateway-enforce-builder-service | 6743cf81b0a5 | `app/main.go`, `app/enforce/{kafka_consumer,enforce_event_handler,batched_enforce_event_handler,cuckoo,s3_client}.go` |

Corrections and scope limits:

- Envoy's callback is gRPC external authorization. The auth service returns a
  decision/header changes; it is not the forward proxy for the original request.
- Token refresh and enrichment are conditional. Refresh may fetch fresh data from
  UM or use configured fallback. Enrichment can also be triggered by policy, not
  solely by expiry or a specific URL, and existing ProxyState may be reused.
- Passport is produced by Auth Gateway. Gateway Enrich consumes Passport and
  returns ProxyState; it is not the primary token validator.
- Enforcer writes/deletes Redis records, including TTL, reason, source and effective
  time. Auth Gateway evaluates matching records on requests. A matching ID alone
  does not mean every path or newly refreshed token must be blocked/refreshed.
- Builder scans Redis and publishes S3 snapshots; it also processes configured
  incremental Kafka events. Gateway downloads snapshots and consumes events itself.
  Enforcer has a local Cuckoo filter too. This is not a per-request network call to
  Builder. Filter membership does not by itself authorize a block or refresh.
- The gateway implementation skips Redis reads for negative filter membership.
  Accordingly, propagation, snapshot freshness and Kafka consumption can matter
  when diagnosing missing enforcement; exact failure behavior must be checked in
  the deployed code and configuration.
- Akamai preceding Envoy and the list of client platforms are owner-supplied
  topology. Akamai-related headers and redirect handling appear in validator code,
  but these repos do not independently prove the full edge routing configuration.
- Code producer labels include `SUBS`, `UM`, `REX`; the code review does not prove
  that `REX` means Trust or enumerate every external producer team.

Source links:

- [Envoy Check implementation](https://github.com/hotstar/um-token-validator/blob/b202c271aad8/app/auth/ext_auth.go)
- [Token validation/refresh/Passport](https://github.com/hotstar/um-token-validator/blob/b202c271aad8/app/rule_engine/validator/common_validator/common_validator.go)
- [Filter-assisted Redis enforcement](https://github.com/hotstar/um-token-validator/blob/b202c271aad8/app/rule_engine/validator/common_validator/auth_check.go)
- [Enrichment orchestration](https://github.com/hotstar/seceng-gateway-enrich-service/blob/eda8b70a54a0/src/main/go/com/hotstar/app/controllers/enrich_handler/enrich_handler.go)
- [Event persistence](https://github.com/hotstar/um-token-enforcer/blob/101abc6c14b3/app/enforce/redis.go)
- [Filter generation/publication](https://github.com/hotstar/seceng-gateway-enforce-builder-service/blob/6743cf81b0a5/app/enforce/cuckoo.go)

Debugging reference expansion (2026-11-09):

- The bundled `read_auth_context` tool loads up to three selected topic files from
  `src/agents/context/auth/`, without network access. The base auth prompt includes
  the topic index; other agents can also read these references when crossing auth
  boundaries. The references are orientation, not current runtime proof.
- Cohort/segment/AB/location checks were traced to each implementation under
  Gateway Enrich `enrichers/`, including request builders, SDK/HTTP paths,
  dependency handling, fallback and size/status handling.
- Selective flow was traced through Gateway Auth `enrich_data_validator.go`,
  `engine.go`, `proxystate_enricher.go`, and Gateway Enrich `models/models.go` and
  `enrich_handler.go`. The reviewed validator specifically handles location
  snapshot mismatch, with a separate metric-only behavior.
- Cricinfo checks exist in CommonValidator and the ProxyState enricher; tenant
  refresh lookup and separate start-redirection maps were inspected too. Existing
  ProxyState assembly in ext_auth.go must be distinguished from a fresh fetch.
- Inventory base manifests and overrides confirm the four application aliases in
  the deployment topic. Auth Gateway has many cluster-specific overrides. SGP
  Enforcer and Builder select `prod4.json`. These are configuration mappings, not
  live deployment receipts or an enumeration of every active cluster.
- Remote Sourcebot reads of Harness Auth input sets confirm Enrich org/project
  `hotstar`/`auth`, pipeline `service_deployment`, serviceRef
  `seceng_gateway_enrich_service`. Its SGP monitored-service definition uses
  `hs-eks-prod4-api-apse1` and namespace `auth`. Separate EU overrides exist.
  Owner-provided all-cluster/shared-prod4 topology is recorded with regional scope,
  rather than assuming EU/nonprod use a cluster called prod4.

Additional source entry points:

- `um-token-validator/commons/validator/shallow_validator.go`
- `um-token-validator/app/rule_engine/validator/enrich_data_validator/enrich_data_validator.go`
- `seceng-gateway-enrich-service/src/main/go/com/hotstar/app/enrichers/{cohort_enricher,segment_enricher,ab_enricher,location_enricher}/`
- `hs-k8s-app-inventory/auth/{gateway-auth-service,gateway-enrich-service,seceng-gateway-enforce-service,seceng-gateway-enforce-builder-service}/`
- `harness-ng-projects/Org/hotstar/Projects/Auth/Input Sets/seceng-gateway-enrich-service.yaml`
- `harness-ng-projects/Org/hotstar/Projects/Auth/Monitored Services/account.prod_sgp/seceng-gateway-enrich-service/seceng_gateway_enrich_service_prod_sgp_canary1_v1.yaml`

Architecture recheck (2026-11-09): all four local HEADs still match the table above.
Added the direct cohort/segment/geo chain from validator `engine.go:GetEnricherChain`
and distinguished Enrich POST JSON output from Refresh GET response-header output
using `controllers/router.go` and `enrich_handler.go`. Passport is sent in the
request header; the POST body is request context (`proxystate_enricher.go`).

Dummy Service ownership addition (2026-11-10):

- Owner confirms `seceng-gateway-dummy-service` belongs to Auth Services.
- GitHub revision `24160ba7c1a3c509890d94dc6d7a44226b62a61e` was inspected:
  [README](https://github.com/hotstar/seceng-gateway-dummy-service/blob/24160ba7c1a3c509890d94dc6d7a44226b62a61e/README.md)
  describes Auth Gateway feature testing;
  [main.go](https://github.com/hotstar/seceng-gateway-dummy-service/blob/24160ba7c1a3c509890d94dc6d7a44226b62a61e/src/main/go/com/hotstar/app/main.go)
  defines Passport/user/device/partner/header/geolocation inspection, cache and
  CRL test handlers, plus simulated page/space routes. This is a diagnostic backend,
  not an additional validator or enrichment execution service.
- Local inventory contains `auth/gateway-dummy-service/manifest.yaml` and regional/
  cluster overrides. These map intended names, not current live deployment state.
- Sourcebot list_tree returned repository not found during this review; GitHub
  successfully read the source. Sourcebot coverage can change over time.
