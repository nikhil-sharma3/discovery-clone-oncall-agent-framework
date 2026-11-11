Caching and request execution

PComp: api/v2_impl/common/server_cache.go; utilities/server_cache/;
api/v2_impl/common/server_cache/{manager,page,space,widget,query}.go;
entity_server_caching/{loader,rules,accessors,cache_key}/; handler/http/routes/cache.go;
api/v2_impl/gql_querier/widget_querier.go and builder/build_space.go.
Commons: external/layout_service/layout_cache/, common/server_cache/,
utilities/server_cache/, api/defer_model/defer_execution_context.go.

Separate four boundaries: CDN/client cache policy and request cache intent; LS
metadata caches (including proto/WTI metadata and prewarming); PComp server-side
entity/query caches; and domain/plugin-specific behavior. A hit at one layer says
nothing about the others. HTTP cache headers do not prove Redis reuse.

Client-widget reuse has a separate eligibility path in build_widget.go:
getClientCacheItem matches a nonzero user-defined WTI ID against decoded client
cache state; isShortCircuitEligible checks request/config/experiment dimensions,
enablement and per-WTI TTL against the client's last-updated timestamp in
milliseconds. Missing state/ID, failed evaluation or expiry prevents this shortcut.
The reviewed request handler AddClientCacheStateInCtx decodes WCC entries from
the client cache-state header; do not infer page/space-cache support merely from
other key names mentioned in comments. In the applicable execution mode, the
SHORT_CIRCUITED delivery type tells the client to reuse its cached widget. This
is distinct from Redis HIT and from a deferred slot waiting for fresh data.

In SetServerSideCacheDecisionInCtx, Akamai cache intent disables server caching.
Without that intent, configuration must exist and limited Passport must be present
and decodable before runtime/AB eligibility is considered. Inspect the evaluated
entity/page dimensions and limited Passport/cache capability, not only the top-level
flag. Do not propose enabling a cache by skipping these context boundaries.

Entity key generation reads loaded rules, selects an applicable level, evaluates
rule groups against context/layout/query sources, hashes results and derives TTL/
jitter. Missing rules, failed level selection or skip results can deliberately
produce no key. Trace config loader -> active rule/level -> input accessors ->
generated key -> datastore status. The rules are not one universal hardcoded key.

HIT can bypass GraphQL work; MISS/STALE can enable cacheable requests with sanitized
headers/limited context and query-cache keys. A stale entity may be served when
fresh query/build work fails. Storage code avoids treating stale output as fresh.
Use observed status, key, TTL and generation conditions to distinguish a cache miss
from a disabled cache or failed cache computation.

Deferred execution is request-scoped and adapted from initial route intent plus
validated request/config context. Static versus dynamic request intent determines
which queries/binders run and what slots are returned. Do not equate a deferred
slot with cache corruption. For stale user-specific results, also inspect LS
cache-key dimensions, response cloning before dynamic resolution, and whether
personalized provider work was suppressed for cacheable execution.
