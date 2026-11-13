# CORE architecture context provenance

Reviewed on 2026-11-13. `src/agents/context/core.md` is a compact orientation
loaded into CORE's system prompt. Service agents retain their own detailed context.
The router also reads this map to plan initial tasks and dependencies;
CORE collates the resulting work before final verification. Initial planning is a
separate lightweight router call, not a CORE research run.

## Confluence references read through Rovo

- [Core Backend Foundation Blueprint](https://hotstar.atlassian.net/wiki/spaces/HP2/pages/5811699750),
  version 43, updated 2026-09-04: end-to-end request flow, component boundaries,
  existing capabilities, antipatterns and separate target architecture. The document
  explicitly describes recommendations for review; its target ownership/datastore
  changes must not be copied as already deployed facts.
- [Decoupled Binder & Page Compositor Deployment](https://hotstar.atlassian.net/wiki/spaces/HP2/pages/5642485774),
  updated 2026-06-17: separate gRPC plugin processes, version manifests, cold reload
  and cells. Treat proposal text and POC observations separately from live adoption.
- [BFF Architecture & Resiliency Levers](https://hotstar.atlassian.net/wiki/spaces/HP2/pages/4805427230),
  updated 2025-09-30: edge/auth/enrichment/composition dependencies and fallback
  boundaries. Older fleet counts and fallback settings are not runtime inventory.
- [Journey of a BFF Request](https://hotstar.atlassian.net/wiki/spaces/HP2/pages/3903521178),
  updated 2024-06-25: query mapper -> GraphQL -> binder transformation and entity
  hierarchy. Use current source for implementation details.

## Cached source verification

All 28 repositories had readable `refs/cache/default` commits. Reads used immutable
Git objects without checkout, fetch, pull or modification of shared cache refs.
The running local service had refresh failures; these revisions are cached snapshots,
not a claim that the repositories were freshly synchronized or deployed.

| Repository | Cached commit | Verification entry points |
| --- | --- | --- |
| hs-core-page-compositor | af25a78c211863353ac9d29ac83ccf362a2a39e1 | api/v2_impl/builder/build_page.go; gql_querier/page_querier.go; gql_resolver/query_deduper.go; query_binder/impl_v1 |
| hs-core-commons | 855e07e93f76a489a0d8e827240f0b053f1c3c48 | grpc-plugins/plugins/loader.go; external/layout_service/dynamic_ls |
| hs-core-layout-service | 1006bce01e3c47ee2a10d692f2de21ea552cfef3 | main.go; server/http/controller/controller.go; existing layout context with service-factory locators |
| hs-core-rust-gql-gateway | 0861f94383f2d28ff51d5472011d6f20046b328f | config; existing gql context with query-flow and custom-plugin locators |
| um-token-validator | 1e743ade14d19e312d34dd38405f45935f7d4ef9 | app/rule_engine/enricher/proxystate_enricher/proxystate_enricher.go; existing auth context |
| seceng-gateway-enrich-service | eda8b70a54a01ca9bc10846b6421941e3358ea1c | src/main/go/com/hotstar/app/controllers/enrich_handler; app/enrichers under the same prefix |
| um-token-enforcer | 101abc6c14b3c922b3eb3660f701a94a5ba02901 | app/enforce; existing enforcement context |
| seceng-gateway-enforce-builder-service | 6743cf81b0a509a03619e528f31cf07ab91c34af | app/enforce/batched_enforce_event_handler.go; existing enforcement context |

The existing agent references cover fleet placement, portal workflows, deeper auth
paths and caching. CORE keeps only their service boundaries, and retrieves individual
topics when needed. Consumer-pinned library versions can differ from cached defaults.

## Important reconciliations

- A binder is a separate plugin process, even when co-located with PComp. Avoid the
  blueprint's ambiguous shorthand “in-process.”
- PComp aggregates entity queries and reuses layout/data in child builders; there
  need not be an LS or GQL call for every child widget/space.
- Dynamic-layout consumers and legacy serving coexist with LS revamp code; a v2
  API prefix does not establish PostgreSQL serving or completion of migration.
- Cold reload exists in commons source. A proposal describing it as future work
  cannot establish absence, nor does source presence establish enablement.
- Edge routing is documented topology and owner-provided context. These service
  codebases do not prove all Akamai rules or every live fleet destination.
