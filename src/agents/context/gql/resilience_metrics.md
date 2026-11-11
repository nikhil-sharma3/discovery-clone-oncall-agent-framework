Timeouts, circuit breaker and telemetry

The custom CB wrapper uses failsafe (reviewed Cargo dependency 1.2.0), rather than
assuming an upstream Apollo breaker. traffic_shaping supplies per-DDS/default CB
settings; router_factory.rs wraps constructed subgraph services when a CB config
is present and enable_cb is not false. services/cb_service.rs uses a success-rate
time window with minimum request count and equal-jittered exponential backoff.
Inspect required_success_rate, min_request_threshold, window_duration,
exponential_start_duration and exponential_max_duration at the deployed revision.
An open circuit rejects calls without invoking the DDS, which differs from a slow
downstream timing out. Reset/backoff and request-volume windows matter.

Version-sensitive detail: reviewed newer main converts non-2xx subgraph responses
into the failsafe error path for failure accounting and recovers the response;
the local checkout called the future directly. A GitHub read at sampled image
suffix 3aba782 also contains the non-2xx accounting; do not equate older tag dates
with the local checkout's behavior. Do not infer that all GraphQL
errors in HTTP 200 necessarily trip the breaker. Inspect exact accounting code,
transport/HTTP result and errors array instead of relying on status alone.

Custom CB instrumentation uses apollo_router_cb_event_counter with event and
subgraph labels (open, close, half-open, success, failure, reject). New subquery
cache instrumentation uses apollo.router.operations.subquery_cache.lookup with
subgraph.name/cache.status; verify Prometheus-exported spelling and actual series
in kube-grafana/Coralogix before composing queries. Config also instruments
supergraph/subgraph duration, errors and request counts. Label names may differ
between code instruments and exported metrics.

Distinguish router deduplication from PComp's own aggregation/dedup/cache layer.
For a metrics question, find the responsible layer's instrumentation and matching
Grafana panel before making an absence claim. Correlate exact service/container,
fleet/cell/environment and time window; different router images can coexist.
