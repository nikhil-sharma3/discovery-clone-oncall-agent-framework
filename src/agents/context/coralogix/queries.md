PromQL seeds from the reviewed kube-grafana dashboards

These are panel examples, not runnable defaults or required checks for every task.
Resolve variables from the requested scope before execution. Replace Grafana
$__rate_interval with a literal duration supported by scrape cadence and the
question. A range-query step is distinct from the rate/increase lookback window.
Confirm units and available series; do not infer zero from an empty result.
For error percentage use matching-scope error rate / total rate * 100, and report
undefined/absent denominators correctly. For cumulative counter events during a
window use increase, and for per-second throughput use rate. Preserve le when
aggregating classic histogram buckets. Do not average precomputed quantiles.
Reviewed commit: ecdfe802f6e7742f499fbcc23716d69b293563dd.


PComp requests per minute
Source: page-compositor-side-car-with-fleet.json, panel: Overall Throughput

```promql
sum by (code) (increase(page_comp_http_server_requests_count_total{container="main",country=~"$country",platform=~"$platform",service=~"$deployment",datacenter=~"$datacenter",url!="/health", tenant=~"$tenant"}[1m]))
```

GQL sidecar p99 latency in seconds
Source: gql-rust-gateway-side-car-with-fleet-v2.json, panel: Request Latency

```promql
histogram_quantile(0.99, sum(increase(http_server_request_duration_seconds_bucket{namespace="hs-core",service =~ "$deployment", datacenter="$datacenter", container="graphql"}[1m])) by (le))
```

Standalone GQL requests per minute
Source: gql-rust-gateway-standalone-v2.json, panel: Throughput RPM

```promql
sum(increase(http_server_request_duration_seconds_count{container="main", pod=~"hsx-rust-graphql-gateway-.*",  source_cluster="$cluster", namespace="hs-core",job="$job"}[1m])) by (http_response_status_code, container, job)
```

Config store LD mean latency; confirm unit from instrumentation
Source: hs-core-config-store.json, panel: Launch Darkly Latency

```promql
sum(rate(hs_core_config_store_ld_latency_sum{service =~ "$service_name",source_cluster="$cluster"}[$__rate_interval])) by (type)/
sum(rate(hs_core_config_store_ld_latency_count{service =~ "$service_name",source_cluster="$cluster"}[$__rate_interval])) by (type)
```

Auth block requests per second
Source: gateway-auth-service.json, panel: Auth Check Block RPS

```promql
sum(rate(negroni_requests_total{pod=~"gateway-auth-service-.*", source_cluster="$source_cluster", namespace="$namespace", req_status="BLOCK"}[1m])) by (token_status, authority)
```

Enforcement events per second
Source: gateway-enforce-service.json, panel: Enforce event consume

```promql
sum by (source, action, block_type) (rate(enforce_event_count_total{namespace=~"$namespace",pod=~"seceng-gateway-enforce-service.*",source_cluster=~"$source_cluster"}[1m]))
```

Enrich requests per second
Source: gateway-enrich-service.json, panel: Request Traffic

```promql
sum(rate(negroni_requests_total{pod=~"gateway-enrich-service.*", namespace="$namespace", source_cluster="$source_cluster", exported_endpoint!="/health"}[1m])) by (exported_endpoint, platform)
```
