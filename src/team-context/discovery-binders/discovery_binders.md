# Discovery Binder domain implementation

Owns Discovery team plugin source in `hs-core-widget-binder-query`, including `domains/discovery/plugins/plugin.go` and the team Binder/query-mapper packages. The repository README describes per-team plugin layout under `domains/<domain>/plugins` and component paths organized around widget type, instance and template.

Trace data mapping from the registered query mapper and Binder input to the returned widget data. Verify the requested widget path and registry entry before assuming a Discovery plugin handles it. Consult `read_discovery_binder_context` for the documented lifecycle, registry, request flow and empty-result debugging checklist.
