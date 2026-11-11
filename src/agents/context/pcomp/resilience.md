Failure handling, degradation and observability

PComp: api/v2_impl/builder/build_{page,space,widget}_error.go;
common/widget_failure_handler/error_handler.go; common/error_lib/;
handler/http/routes/{loadshedder,response}.go; handler/http/server/server.go;
api/v2_impl/gql_resolver/{default_resolver,non_batched_parallel_resolver,
parallel_executor,query_deduper,part_query_resolver}.go.

Failures are handled at different levels. Query selection may deliberately skip
cache hits, deferred or short-circuit widgets; missing queries can yield empty data
for the binder to handle. GraphQL HTTP success can still contain GraphQL errors.
Part-query responses are merged and carry separate part state. Binder nil/invalid
output, plugin transport failure and downstream response errors are not equivalent.

Entity builders can use configured error-library behavior: alternate/error entities,
static fallback or propagated errors. Widget failure priorities and thresholds can
escalate an otherwise partial page/space. Some unhandled child errors are skipped.
Inspect the selected fallback and emitted output, not a blanket assumption that
all errors produce 500 or all children are best-effort. HTTP response handling also
supports configured redirects/error actions. An HTTP 200 can hide missing/fallback
entities, so compare expected and actual response content.

Load shedding happens before composition with request category and runtime config.
Timeouts span the route deadline, LS/dynamic provider clients, per-widget GraphQL
requests and plugin calls. Fleet-specific config can change these tolerances.
Check where work was cancelled and which stage consumed the budget rather than
increasing a single timeout without locating the boundary. Panic recovery/logging
is separate from configured degradation/fallback selection.

Useful source metric families include page_comp_binder_latency/error,
page_comp_layout_degradation, expected/actual widget counts and priority-threshold
failures. PComp query_deduper.go also instruments deduped_widgets_counter and total
widget/query accounting. Verify registration, exporter naming and current Grafana
labels before writing PromQL; these source names are not proof of exact exported
series or every label. Dynamic-LS metrics live in commons, not only PComp.

Correlate request/trace ID, page/space/widget/WTI, domain plugin and fleet/cell with
the same observation window. Resolve current deployment through Deployment/EKS
and inspect metrics/logs only for the relevant boundary and environment.
