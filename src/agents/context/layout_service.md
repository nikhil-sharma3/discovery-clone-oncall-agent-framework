Layout scope includes Layout Service, LS Nginx and its Retool workflows, queries, and page/widget/space configuration.

Layout Service architecture context

Layout Service owns the layout and configuration of pages, spaces and widgets:
entity structure, templates/WTIs, placement, parameters, lazy/deferred attributes,
resolution/targeting rules and authoring workflows. PComp owns downstream data
orchestration and final client composition. The shared hs-core-commons LS client
is used inside PComp; its in-memory caches live in that consumer process, not in
a separate commons service.

Serving path when configured: PComp -> commons in-memory layout/proto/WTI caches
-> LS Nginx proxy/cache -> Layout Service serving HTTP surface -> resolution and
entity services -> selected datastore. Commons can initialize a direct HTTP LS
client instead, depending on configuration/fallback. A cache hit can avoid later
layers. Cached metadata is distinct from PComp server-side entity/GraphQL caching.

Authoring path: Retool app state/transformer -> configured REST resource -> LS
dashboard/controller/service/transaction -> persistence and audit. The owner
confirms the active HoPP is Hotstar Page Portal (HoPP) (Formerly Content Ops
Dashboard), alongside the older Page Layout Dashboard. The repo also contains a
HoPP 2.0 export; that does not establish that it is the active portal. There is no
Retool MCP here: inspect versioned apps/resources through GitHub/Sourcebot, and
distinguish checked-in source from live UI state and environment-specific values.

LS revamp is a transition, not a completed uniform cutover. At the reviewed LS
HEAD, main.go initializes legacy MySQL services and wires the serving layout API
to them. A conditional Postgres pool supplies newer v2 dashboard/WLR services.
postgres_config.enabled controls their initialization. The /v2 prefix alone does
not distinguish them: existing serving APIs also use /v2. Trace exact surface,
controller and factory before deciding which DB, schema or lifecycle applies.
Do not assume a Postgres publish automatically changes legacy serving reads.
Consumer code, DB technology/schema, enabled controllers and migration status are
revision/environment-sensitive; verify the deployed revision and effective config.

Important investigation boundaries:
- Legacy page resolution uses request dimensions and configured PRR fallback,
  followed by compatible proto selection and entity/template construction.
- Portal editing, preview, draft/approval/publish/restore and client layout reads
  are separate operations; an edit or successful preview is not serving proof.
- Nginx can cache misses/errors and serve stale responses; PComp may independently
  reuse cached metadata. Identify the responding layer before blaming persistence.
- Dynamic placeholders/candidate metadata in LS are distinct from provider-driven
  dynamic resolution in the commons client and downstream binder execution.

Use read_layout_context for selected topics when orientation is needed:
serving_resolution, entities_ingestion, portals, nginx_cache, client_cache,
datastores_revamp, lifecycle_revamp, targeting_revamp, permissions_audit,
troubleshooting_deployment. CORE and other service agents can retrieve these
references; only Layout loads this overview. Known exact paths can be read directly.

Capture the smallest useful context: serving versus dashboard/WLR, portal and
resource/query name, exact method/path, environment/region/consumer revision,
page/space/widget ID or version name, WTI/template, request dimensions, live/draft
state, cache response status and caller identity/permission outcome. Use EKS for
live workloads, images and mounted configuration references; Harness for pipeline
failures/history. Repository evidence is not a live DB query or Retool session.

For live API shape questions, use the read-only `layout_service_*` API tools to
read the LS serving API directly when `LAYOUT_SERVICE_BASE_URL` is configured.
Matching `layout_service_nginx_*` tools read the same path and request context
through the LS NGINX proxy/cache when `LAYOUT_SERVICE_NGINX_BASE_URL` is
configured. Use both with identical parameters to compare origin output with the
response PComp's upstream proxy path would return. A mismatch is evidence of a
layer-specific difference; it does not by itself identify cache TTL as the cause.
The paired tools include HTTP status and selected response headers such as
`X-HS-Layout-Cache-Status`, `Age`, `ETag`, and `Last-Modified` where present.

PComp may also serve data from in-process commons caches before making an NGINX
request. Therefore, the NGINX tool shows the proxy response on a request reaching
that layer; it cannot prove which previously cached value an individual PComp pod
is currently using. These tools return LS output, not PComp's final response after
data fetching and binding. If a tool reports a missing base URL or access failure,
report that as a gap; do not substitute a checked-in example as a live response.
Supply the relevant platform/country/proto/cohort context when matching a PComp
serving request, and identify whether the v2 or Rule Engine v3 path is in use
before comparing results.

Reviewed source on 2026-11-10. These references intentionally describe coexistence
and migration boundaries so changes to LS revamp or DBs can be rechecked without
treating a roadmap or an older README as the deployed implementation.
