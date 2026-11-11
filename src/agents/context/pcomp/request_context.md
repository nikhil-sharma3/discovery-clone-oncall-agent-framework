Request context and routing

PComp source: handler/http/routes/v2.go (AttachV2Routes, getRouteHandlers),
handler/http/common/request.go, handler/http/routes/request.go and unmarshal.go.
Commons source: common/reqctx/, handler/http/common/, handler/common/passport.go.

The common route chain installs controller/prefetch identity, logger, load shedding,
request context, user-view attachment, auth validation, default no-store handling,
prefetch headers and the final handler. Failures before composition can therefore
come from middleware rather than layout or binders. Inspect authenticationValidation
and handleAuthenticationData when Passport carries forwarded AuthData; do not
equate an auth-originated error payload with a downstream business-service failure.

GET page, GET space and GET widget/WTI are distinct from POST start, page actions
and widget actions. The widget wildcard handles nested widget paths; inspect
getWidgetAPIsResolverFunc and parseNestedWidgetIDs for path interpretation. Slug
requests resolve a page URL and re-enter the route flow; preserve resulting query
parameters rather than treating the slug text as a layout identifier.

Headers, Passport, query/body fields, client spec, cohort and derived cohort IDs
feed later decisions. GetPage derives LS inputs using platform, country, proto,
cohort, filters, degradation and partner context; page preview can override cohort
after validation. Dynamic filters are parsed through commons/common/navigation
and common/dynamic_filters, not simply passed as an opaque user string everywhere.

For a platform-specific or user-specific difference, compare the effective context
at the relevant boundary, not just the URL. Follow entity-specific cohort selection
and fallback through common/cohort/ and api/v2_impl/get_page.go. Missing platform
or country can fail page construction; proto version has fallback behavior.
Passport enrichment/degradation and cache-intent handling can alter the context.
Inspect those branches in handler/http/common/request.go before blaming the binder.
Do not dump raw tokens, full Passport or identifying headers into an answer.

For latency, separate route timeout, LS/cache time, query-mapper/plugin RPC time,
GraphQL requests and binder execution. Request IDs and the resolved entity/plugin
keys help correlate the same request across layers.
