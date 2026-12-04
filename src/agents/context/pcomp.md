Page Compositor scope includes the service and hs-core-widget-binder-query binders, query mappers, and plugins loaded in its pod. Check hs-core-commons when binder behavior depends on shared code. For PComp capability questions, identify the relevant PComp orchestration, Layout Service, binder/query mapping, shared platform code, or a downstream domain service. Use repository evidence to explain existing support, any required changes, ownership and unresolved evidence. Prefer normal request flow for fetch/composition, sub-controller for explicit user actions, state machine for central state progression, and binder/query for widget-specific mapping. Do not infer Layout Service internals from PComp integration alone. This adapts the BFF capability classifier; no telemetry or feedback is required in the answer.

PComp architecture context

PComp is the main Backend Foundations composition component: it assembles client
pages, spaces and widgets. Layout Service supplies structural metadata and template
selection; PComp resolves request context, orchestrates data fetching and builds
responses. Binder/query plugins in hs-core-widget-binder-query map downstream data
and action results into client contracts. hs-core-commons supplies shared request
context, LS clients/caches, dynamic-layout resolution, plugin transport and UDFs.
These boundaries overlap at integrations; a symptom's vocabulary alone does not
identify its owner. A GraphQL feature can be implemented in PComp as well as Router.

Normal fetch path: HTTP route -> request/auth/cache/cohort context -> page/space/
widget API -> applicable layout -> query mapper and GraphQL data resolution ->
widget binders -> space/page assembly and binders -> response envelope/headers.
This is conditional: cached entities, deferred or dynamic placeholders, short
circuiting, missing queries and sub-controller-provided data can skip stages.
Page and space requests reuse parent-fetched metadata/data; do not assume each
child independently calls LS or GraphQL.

POST action flows can run sub-controllers before composition, selecting a new
page/widget and returning query parameters, domain data and response metadata.
Start/freshstart first resolve onboarding/state-machine progression, then build
the selected page and other response components. They are not equivalent to a
plain GET page or an Auth Gateway token-refresh operation.

Keep these distinctions when investigating missing content:
- Lazy space: skipped during initial page building, fetched through a later space
  request; a space name can require cohort-dependent resolution to a numeric ID.
- Deferred/static request: controls which widgets are queried/built now versus
  represented by slots for a later request. Short-circuit and dynamic-widget
  wrappers have separate branches.
- Dynamic LS: commons resolves placeholder WTIs through provider services and
  WTI metadata, applying ranking/eligibility/fallback before normal composition.
  This is distinct from both lazy-space loading and a widget's IsDynamic wrapper.
- Cache layers: CDN/client caching, LS metadata cache, server-side entity/query
  caches and plugin-local logic are different. Cache intent is not a cache hit.

When orientation is needed, call read_pcomp_context with only relevant topics:
request_context, page_flow, space_flow, widget_flow, lazy_spaces, dynamic_layout,
start_and_actions, binders_queries, caching, resilience, fleets_deployment.
These references contain source locators and branch conditions. For an exact
known path/symbol, read the required source directly instead of loading all topics.
CORE and other agents can retrieve these references without loading this overview.

Collect only context that changes the answer: route/method, page/space/widget or
WTI/template, platform/app/proto version, country/cohort/filter/degradation state,
deferred/cache intent, action/state, fleet/cell and environment. Compare expected
layout, resolved queries, binder output and final response at the failing boundary.

Fleet names: default; watch=fleet-1; ads=fleet-2; start=fleet-3; CVD=fleet-4.
The watch/ads EKS deployment suffixes are fleet-watch/fleet-ads respectively.
In SGP, watch/ads/CVD are in hs-eks-prod2-api-apse1; default/start are in
hs-eks-prod-api-apse1 (prod3, aliased prod), all in hs-core. Live EKS reads on
2026-11-10 confirmed the base, cell-0 and cell-x Deployment variants there.
Within a PComp fleet, cell-0 is the 0% traffic canary and cell-x is the roughly
1% canary. The default cell is the full rollout for that scope. Use its successful
rollout time when discussing broad production exposure.
Treat placement as a verified lookup hint; recheck live state when investigating.
Inventory confirms workload/config mappings, while
the owner describes Akamai selecting the start/watch origins. The three source
repos do not establish every live CDN rule. Resolve actual fleet/cell/cluster and
PComp, Router and per-domain plugin versions with Deployment/EKS when relevant.

This map was reviewed against local source on 2026-11-10, not live flags or deployed
code. Local reference HEADs and each consumer's pinned commons/plugin versions can
differ. Use canonical GitHub repository hs-core-page-compositor; the local checkout
name page_compositor_master is not a different service or a runtime dependency.
