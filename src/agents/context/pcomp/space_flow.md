Space fetching and pagination

PComp source: handler/http/routes/v2.go:getSpaceFunc; api/v2_impl/get_space.go;
builder/build_space.go; gql_querier/space_querier.go; model/space.go.
Commons: external/layout_service/layout_cache/layout_cache_v2.go:GetSpaceV2,
external/layout_service/layout_cache/space_pagination_deduper.go.

GET /v2/pages/:page_id/spaces/:space_id accepts offset/size. A positive numeric
space argument goes to GetSpace; otherwise the handler uses GetSpaceByName. Those
are separate lookup paths; inspect lazy_spaces for name/cohort resolution. Carry
page_enum when supplied: page-specific cache/metric/dynamic-layout decisions use
page name from context or query parameters on pagination calls.

GetSpace constructs SpaceBuilderReq with InvokeLS=true and InvokeGQL=true. The
builder gets the selected space layout, configures per-space context/cache data,
resolves the requested widget queries, builds widgets and binds space-level data.
This differs from a space built as part of a page: that child typically reuses
the parent layout and query data with both invocation flags false.

The space querier filters dynamic wrappers, requested-widget restrictions,
deferred/short-circuit branches and cache hits before constructing GraphQL work.
No GraphQL request for a widget does not by itself prove a missing query. The
builder records expected versus actual widget outputs and aggregates failure
priorities. In a deferred-widget request with no outputs, it can return space
metadata without running the space binder, preserving static response data on
the client rather than overwriting it with a new empty dynamic result.

Pagination behavior also crosses commons: inspect LS offset/size, layout cache
keys, resolved placeholder widgets and the space-pagination deduper before
attributing duplicate/missing widgets to DDS. Dynamic providers can replace one
placeholder with multiple widgets and supply IDs/defer IDs that affect merging.

For stale content, inspect entity cache status and stale fallback: a query/build
failure can return a previously obtained stale space result. GetSpace avoids
storing results marked stale as fresh. Distinguish next offset/size metadata,
the widgets actually queried and bound, and the client's merge with earlier pages.
