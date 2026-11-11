Dynamic Layout Service integration

Implementation lives mainly in hs-core-commons/external/layout_service/:
init.go; layout_cache/layout_cache_v2.go; dynamic_ls/impl_v1/{v1,util,init}.go;
dynamic_ls/dynamic_resolver/http/. PComp consumes this client in its builders.

The LS client initializes HTTP/cache layers, proto-version and WTI-registry
caches, plus configured dynamic resolver clients. For page/space layout reads,
static cached responses are cloned before request-specific dynamic resolution.
GetWidgetV2 rejects an unresolved placeholder WTI rather than providing the same
page/space placeholder-resolution flow. Use the appropriate API boundary.

ResolveWidgetsInSpaceResponse groups placeholder WTIs by service provider and
resolves provider groups in parallel. It builds request/context parameters,
calls the provider's resolver API, and expands returned widgets using WTI registry
metadata for platform/proto. One placeholder can yield multiple widgets. Resolved
widgets carry deferred state, metadata and defer IDs for client slot merging;
widget IDs may be generated or proxied depending on the response. Inspect both
widget ID and placeholder/defer ID when diagnosing reordering or duplicates.

Before provider calls, static/cacheable execution intent can suppress personalized
resolution. Dynamic-ranking eligibility also uses configuration/AB decisions;
provider-specific disablement and missing/unhealthy startup clients are distinct
failure modes. Ranking off can fall back to editorial child WTIs while leaving
other remaining placeholders to resolve. Do not interpret every fallback as a
full stop of all provider work.

For failed providers or omitted placeholder slots, the implementation attempts
child-WTI fallback. In the reviewed helper this requires exactly one non-nil
possible child; no child or several children do not satisfy that fallback. Check
configured provider name, request dimensions, resolved response/WTI registry,
fallback result and replacement step. A missing widget can originate here before
its GraphQL query or binder is considered.

Keep this distinct from IsDynamic wrappers in PComp widget building and from lazy
space-name resolution. The label dynamic LS does not prove the LS server itself
called the provider; this orchestration is in the commons client used by PComp.
