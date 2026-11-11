Page composition

PComp source: api/v2_impl/get_page.go; builder/build_page.go; model/page.go;
gql_querier/page_querier.go; builder/build_space.go.

GetPage prepares cohort/filter/platform/country/app/proto/partner/degradation input
and a PageBuilderReq with InvokeLS. The page builder obtains layout metadata,
establishes server-cache context when configured and resolves data for selected
widgets through the page resolver. It then builds non-lazy spaces, reusing that
metadata and data map: child SpaceBuilderReq uses InvokeLS=false and InvokeGQL=false.
A missing per-widget LS/GQL call inside a page request can be expected reuse.

Space builds may be serial or bounded-parallel according to configuration; widget
building has a separate parallelization decision. Final placement follows entity
metadata/positions, not goroutine completion order. Check selected layout widgets,
requested-widget restrictions, space outputs and model conversion when a response
is incomplete. Lazy spaces are intentionally skipped by the initial space-building
loops; consult lazy_spaces rather than expecting full widget content there.

Page/space binders participate in entity-level data shaping as well as widget
binders. bindPageData passes PageBinderInput, state and domain response to the
selected page binder; space building similarly invokes its own binder. Not every
missing page field originates in a widget's GraphQL query. Binder identifiers and
templates are derived from layout metadata and registry mappings.

The builder accumulates widget failures by priority and can escalate threshold
breaches rather than always silently dropping failed widgets. Ordinary space
failures may be skipped, while configured error responses and threshold errors
propagate. Inspect builder/build_page_error.go and common/widget_failure_handler/
before deciding whether a partial page is expected. The outer HTTP status alone
does not establish that all children succeeded.

PageResponseWrapper/model conversion also carries part-query/deferred state and
navigation data. POST page actions can replace page identity, widget selection and
domain data before this flow starts; see start_and_actions. For a wrong layout,
compare the effective LS selection dimensions and layout/page IDs first, then
dynamic-layout replacement, query inputs, child results and page binding.
