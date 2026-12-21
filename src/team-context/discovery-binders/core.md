# Discovery Binders architecture

A client request reaches Page Compositor. Its Binder registry maps a widget/page/space path to a domain team. The Discovery plugin implementation exports Binder and query-mapper registrations from `hs-core-widget-binder-query/domains/discovery/plugins/plugin.go`. PComp loads plugin binaries and invokes the registered implementation to resolve Binder input and produce widget data.

For a reported issue, trace the exact request path through registry mapping, Discovery plugin registration, query mapper and Binder implementation, then correlate with runtime logs and current deployment evidence. Use the `discovery_binders` role for domain implementation and `binder_runtime` for PComp registry/loading/execution.
