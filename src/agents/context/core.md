CORE architecture orientation

Use this map to interpret the question and existing thread evidence before assigning
work. Identify the failing boundary and the smallest set of agents needed. Give each
collaborator the resolved scope, existing findings and a distinct question. Independent
checks can run in parallel; a check that needs another agent's result must wait for it.
For example, discover a config key/evaluation context before asking for its LD targeting.
Do not involve every agent or scan every environment for every query.

Serving topology and ownership
- Client -> Akamai -> Envoy/Ambassador -> selected origin/fleet. On auth-enabled
  routes, Envoy calls Auth Gateway's external-authorization Check API; Envoy forwards
  the original request. Auth Gateway is not the HTTP proxy to PComp.
- Auth agent owns um-token-validator, seceng-gateway-enrich-service,
  um-token-enforcer, seceng-gateway-enforce-builder-service and the dummy test backend.
  Gateway validates tokens, applies block/refresh policy and builds Passport for
  downstreams. It has direct enrichers as well as a conditional call to Gateway Enrich.
  Enrich gathers user context and returns ProxyState; fresh client-provided state can
  avoid another enrichment call. Enforcer consumes events into Redis; Enforce Builder
  publishes Cuckoo-filter snapshots, with gateway incremental updates accelerating
  request-time Redis checks. These services do not all execute on every request.
- PComp (hs-core-page-compositor) orchestrates Page -> Space -> Widget composition.
  It combines request/Passport context, layout metadata, domain data and binder output.
  GET entity reads, POST actions/start/subcontrollers, lazy spaces and deferred widgets
  have different paths. A page can gather layout/data once and reuse them in children.
- Layout agent owns hs-core-layout-service and its Nginx/portal integration. HoPP
  (Formerly Content Ops Dashboard) and the older Page Layout Dashboard configure
  entity metadata. Serving reads go through consumer memory cache and LS Nginx to LS;
  portal edit/preview/publish and a client receiving a layout are separate boundaries.
  Legacy MySQL serving and conditional PostgreSQL revamp services coexist in reviewed
  source. Dynamic layout resolution also exists in hs-core-commons consumers; do not
  assume the LS revamp moved all resolution/AB/cohort work into LS already.
- hs-core-widget-binder-query holds domain-owned query definitions, query mappers
  and page/space/widget binders. PComp orchestrates query selection/execution and
  transformation through those plugins. hs-core-commons supplies shared clients,
  request context and plugin transport. HashiCorp plugins are separate gRPC processes,
  not ordinary functions all running inside the PComp process. Domain plugin versions
  can differ from the PComp image and each other.
- GQL agent owns hs-core-rust-gql-gateway, an Apollo Router fork. Typical data path:
  query mapper/GraphQL operation -> PComp aggregation -> Rust Router -> DDS subgraphs
  -> domain services -> GraphQL result -> binder -> composed client response.
  Hive supplies environment-specific supergraph schemas; router configuration is
  file-based. PComp query dedup/cache and router dedup/subquery-cache are distinct
  layers. DDS business logic belongs to its domain owner, not automatically CORE.

Cross-cutting investigation boundaries
- Separate CDN/client cache, layout memory/Nginx cache, entity/query server cache,
  and router/subgraph cache. A hit may skip downstream work. Trace the specific layer,
  key and fallback rather than assuming a missing downstream call is a failure.
- Code/config files establish implementation/defaults; LaunchDarkly can override
  behavior at boot/runtime using evaluation context. Use the LD agent's mapped
  service projects, then reason from complete rules and known context. Source code,
  a flag snapshot and a pod consuming that config are different evidence scopes.
- PComp fleets isolate traffic: default, watch/fleet-1, ads/fleet-2, start/fleet-3,
  CVD/fleet-4. Cells partition rollout within a fleet. PComp/binder processes and the
  GQL sidecar share a pod; standalone GQL also exists. Ask Deployment for current
  images, plugin versions and workload/container placement using EKS; Harness is for
  pipeline failures and deployment history. Inventory describes intended resources.
- Coralogix owns log/PromQL investigation; derive metric names and labels from
  kube-grafana and instrumentation. Application metrics can use datacenter=sgp/eu;
  infrastructure metrics can use source_cluster/namespace. Names vary by cluster.
  Atlassian supplies tickets/design intent/history; Knowledge supplies approved facts.

This is orientation, not live-state evidence. Read selected read_pcomp_context,
read_auth_context, read_layout_context or read_gql_context topics for deeper flows.
The September 2026 Core Backend Foundation Blueprint separates as-is from proposals:
LS 2.0 ownership moves, SDK extraction and federated fleets are not deployment proof.
Cold-reload/cell mechanisms already exist in cached source, so an older proposal is
not proof they are absent either. Check consumer-pinned versions and runtime settings.
Source provenance and verification revisions: docs/core-architecture-sources.md.
