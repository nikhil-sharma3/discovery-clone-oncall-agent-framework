Dashboard routing reference

Reviewed 2026-11-13 from hotstar/kube-grafana master commit
ecdfe802f6e7742f499fbcc23716d69b293563dd. Dashboard definitions guide query
construction; they do not establish live label availability or deployment state.
All paths below are under grafana-dashboards/ in that repository.

| Scope | Path | Discovery hints |
|---|---|---|
| PComp | hscore/page-compositor-side-car-with-fleet.json | datacenter, service from $deployment, container=main; page_comp_http_server_requests_count_total, page_comp_http_server_requests_seconds_count, page_comp_circuit_breaker_error_total; code/platform/country/tenant/page_name vary by metric |
| PComp overflow/cache | hscore/page-compositor-side-car-with-fleet-overflow.json | same fleet selectors; server_cache_store_wti_cache_request_count_total, server_cache_store_cache_size; Redis AWS series use CacheClusterId and sometimes IAC_Datacenter, not application service labels |
| GQL sidecar | hscore/gql-rust-gateway-side-car-with-fleet-v2.json | PComp workload/service, datacenter, namespace=hs-core, container=graphql; http_server_request_duration_seconds_count/bucket, supergraph_error_total; DDS metrics use subgraph labels |
| GQL standalone | hscore/gql-rust-gateway-standalone-v2.json | source_cluster=$cluster, namespace=hs-core, workload/pods hsx-rust-graphql-gateway*, container=main, sometimes job; http_server_request_duration_seconds_count/bucket, http_client_request_duration_seconds_count/bucket |
| Config store | hscore/hs-core-config-store.json | service=hs-core-config-store, source_cluster; config_store_http_server_requests_seconds_count, hs_core_config_store_ld_latency_count/sum, Go and container resource metrics |
| Auth Gateway | auth/gateway-auth-service.json | source_cluster, namespace, gateway-auth-service* pods/workloads; negroni_requests_total, req_status/token_status/authority; auth_check_total_time_bucket |
| Enforcer and builder | auth/gateway-enforce-service.json | source_cluster, namespace; seceng-gateway-enforce-service* versus seceng-gateway-enforce-builder-service*; enforce_event_count_total, cuckoo_* and older bloom_* series, S3 and Kafka metrics |
| Enrich | auth/gateway-enrich-service.json | source_cluster, namespace, gateway-enrich-service* pods; negroni_requests_total with exported_endpoint/platform, http_request_duration_bucket; cohort/routing-table dependency metrics |

Read the relevant panel for additional metric families. Not every label applies
to every series. Some auth panels retain namespace=~seceng.* while current owner
context uses auth: verify actual namespace/series instead of copying that selector.
Some ratios use raw counters, hard-coded targets or legacy expressions; adapt the
intent to the requested interval and validate syntax/units rather than copying blindly.

Repository links are https://github.com/hotstar/kube-grafana/blob/master/ followed
by the exact path. Use the reviewed commit for stable citations when appropriate.
