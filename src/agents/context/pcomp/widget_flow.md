Widget and WTI composition

PComp source: api/v2_impl/get_widget.go; builder/build_widget.go;
gql_querier/widget_querier.go; model/widget.go; fetch_widget.go.

GET widget requests use page/space plus nested widget IDs; standalone WTI requests
use a widget-type-instance name. Each prepares a WidgetBuilderReq that fetches LS
metadata and resolves GQL where needed. They share builder logic but have different
identity/navigation context. Validate the route and nesting before looking for a
missing widget by only its display name. Template and WTI are distinct identifiers.

The builder attaches widget params/metadata, user-defined WTI identity and resolved
children to request context. Before normal query/binder execution it handles:
- IsDynamic: returns a dynamic widget builder output, not immediate hydration.
- Static/non-deferred intent plus a deferred widget: returns a deferred slot.
- Deferred-only intent plus a non-deferred widget: emits the intentional silent
  skip rather than building that widget again.
- Short-circuit eligibility in the matching execution mode: returns a wrapper
  instead of doing ordinary query/binder work.
These are not equivalent to a missing binder or provider error.

Otherwise the querier constructs GraphQL payloads from query files and query
mappers, subject to cache and execution filtering. The widget binder receives
DdsJsonResponseV2.Data, DomainResponse and state context, with UDF/context access.
It is selected through the WTI/template binder key and loaded domain plugin.
Parent page/space builds may already supply data, so InvokeGQL can be false.

Check each boundary independently: LS WTI/template/params, query path, mapper
variables, returned data/errors, selected plugin and binder output. No-query
widgets can still build from context/domain data. Distinguish a nil binder handle,
binder execution error, nil output and non-protobuf output: they have different
error/fallback branches. getWidgetBuilderOutput converts the result into the
client wrapper, attaches insights/part-query metadata and stores eligible fresh
cache output. A dynamic or deferred wrapper is a response contract, not proof
that the underlying widget was fully built during that request.
