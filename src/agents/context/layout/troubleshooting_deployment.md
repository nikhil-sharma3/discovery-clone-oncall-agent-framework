Layout investigation and deployment boundaries

Inventory references: hs-k8s-app-inventory/hs-core/layout-service/ and
hs-core/layout-service-nginx/, including manifests, infra and environment overrides.
LS main.go has separately enabled serving, dashboard and WLR surfaces. Select
the actual workload/image/config/port for the failing surface; shared source code
does not prove every deployed process exposes every controller.

Current state comes from Deployment/EKS: identify LS versus Nginx, mounted config
references, replicas, rollout, endpoints and the relevant image revision. Reconcile
with intended inventory before interpreting configuration files. Use Harness for
pipeline failure or execution history, not to reconfirm a usable live EKS snapshot.
There is no Retool MCP session and no automatic DB access inferred from repository
credentials/configuration placeholders. Native DB tools, if separately exposed,
must use the configured target and remain read-only.

For a saved change missing downstream, establish these boundaries in order:
1. Correct active portal/export, resource environment and exact mutation path.
2. Successful transaction, target entity/version and live/publish state in that
   persistence generation, plus any necessary ingestion/migration step.
3. Correct serving controller/store and PRR/targeting selection dimensions.
4. Direct LS response versus Nginx cached/stale/negative response.
5. Commons memory/proto/WTI cache and dynamic resolution, then PComp composition.
Stop once the requested fact is established; do not inspect every layer for a
localized question. For exact source paths use repository_read_files directly.

For latency/errors, separate portal timeout, LS request circuit breaker/deadline,
DB pool/reader saturation, Nginx locking/updating and consumer cache misses or
provider work. Nginx local health does not test LS/DB. Correlate request ID, same
entity/dimensions and time window; choose the correct environment's Coralogix.
Use kube-grafana definitions to resolve live metric labels before PromQL. Avoid
clearing caches or changing publish/state as part of a read-only investigation.
