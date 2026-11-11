Team customizations and version boundaries

Sources under src/apollo-router/src/: plugins/context_enrichment.rs,
plugins/fleet_override_url.rs, plugins/subquery_cache.rs, plugins/traffic_shaping/
mod.rs, services/cb_service.rs and router_factory.rs. Start here for matching
custom behavior; do not read the whole Apollo fork for routine investigations.

hotstar.context_enrichment copies configured request-header values into Router
context for supergraph/subgraph processing. Inspect its header_key/context_key
configuration along with the caller; do not assume the plugin synthesizes a value
that PComp did not supply.

fleet_override_url reads X-Hs-DDS-Fleet as DDS:fleet pairs separated by semicolons.
It matches the current subgraph name, looks up the fleet in configured URL mapping
and changes the outbound subgraph URI. Missing/invalid mapping does not prove the
schema's default endpoint was changed. Recheck header propagation and config.

PR #203 (Feature/gql subgraph response caching) is merged; reviewed main SHA is
0861f94383f2d28ff51d5472011d6f20046b328f. It introduces hotstar.subquery_cache,
enabled by RESPONSE_CACHING (default false in YAML), backed by Redis. PComp sends
x-hs-gql-cache-keys containing subgraph:key:ttl_ms entries. The plugin matches the
final subgraph name; matching work requires the limited-passport context before
using the cache. It strips cache-control/limited-passport and configured sensitive
headers, and substitutes the limited Passport for an existing full Passport.
Successful error-free downstream results can be cached; misses/Redis read errors
can continue to the DDS. Consult exact source for failures and bypass behavior.

This response cache is distinct from PComp query-result caching, Rust in-flight
query deduplication, APQ and upstream Apollo cache features. Confirm image revision,
enablement, metadata/header propagation, subgraph match and Redis behavior before
asserting a hit or missing feature. PR merge does not prove every prod cell runs it.
