PComp/commons LS client and memory caches

Commons sources: external/layout_service/init.go; layout_cache/{layout_cache_v2,
layout_unique_protoversion_list_cache,layout_wti_registry_cache,common}.go;
layout_cache/utils/cache_key_util.go; layout_http/{get_page,layout_http}.go;
common/common.go; dynamic_ls/. These run inside the consumer process, including
PComp. See read_pcomp_context for final page/space/widget composition.

Initialization prefers the enabled Nginx client, then direct HTTP according to
availability/fallback configuration. Do not assume every request always traverses
Nginx, or that this initialization logic promises a retry through every backend
for every request-time failure. Inspect the chosen endpoint and client config.

There are separate memory caches for layouts, page instances, spaces, widgets,
proto versions and WTI information. The page key includes selection dimensions
such as cohort/proto/filters/degradation/partner, not merely page name. Proto-version
normalization can change the requested LS version. WTI/proto caches can remain
involved even when ordinary layout cache lookup is bypassed. Boot-time S3 backup
prewarming is another configurable source of cached entries.

The cache client clones static cached page/space responses before per-request
dynamic placeholder resolution, protecting shared metadata from mutation. A
cached static skeleton does not mean every provider response or hydrated widget
is shared across users. Dynamic resolution in this commons client is distinct
from LS's candidate endpoints and from PComp's separate server/entity caches.

A nonempty layout-draft-version or supported read-bypass context skips ordinary
layout memory reads. The HTTP client forwards draft context and sets Nginx read
and write bypass for draft requests. An explicit read bypass is forwarded as a
read bypass; do not infer that it also sets write bypass. Match exact headers and
branches in the deployed commons version. Draft/panic preview can intentionally
fetch fresh layout while still using proto/WTI metadata caches.

For a saved change not visible in PComp, first prove the same entity/version and
selection dimensions were queried. Then identify memory hit/miss, selected Nginx
or direct endpoint, Nginx cache status/staleness, serving handler and DB read path.
Do not jump from a stale response to a DB rollback or cache flush recommendation.
