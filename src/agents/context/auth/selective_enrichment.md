Selective enrichment

Gateway sources: `um-token-validator/app/rule_engine/validator/enrich_data_validator/`
`enrich_data_validator.go`, `app/rule_engine/engine.go`, and
`app/rule_engine/enricher/proxystate_enricher/proxystate_enricher.go`.

The reviewed EnrichDataValidator implements location-snapshot comparison. It must
be selected and enabled, the path must not be blacklisted, the platform supported,
and existing ProxyState parseable. It returns without a selective trigger when
ProxyState, location data or either snapshot ID is missing; absence is not itself
the same branch as mismatch. If Passport and ProxyState location snapshot IDs
differ, normal mode sets IsSelectiveEnrichmentEnabled and the location trigger.
Metric-only mode rewrites the location ProxyState instead of making that trigger.

Engine adds the ProxyState enricher for the selective flag only when its global
settings permit it. The caller sends the requested trigger list through the
request-context parameter, and later merges returned keys with existing ProxyState.
The caller's platform/start reuse policy can still affect whether a network call
occurs; trace actual call eligibility rather than assuming a set flag is sufficient.

Receiver sources: Gateway Enrich `controllers/enrich_handler/enrich_handler.go`:
`checkForSelectiveEnrichment`, `getSelectiveEnrichment`, and `models/models.go`.
Triggers map to dependency enrichers; the mapping and the normal enabled chain are
separate gates. A recognized selective request with disabled status, no mapped
dependencies, or no enabled matching enrichers results in an empty chain. A missing
dependency map returns a different non-selective result in the reviewed code;
do not describe all missing-config cases as equivalent.

Compare input trigger, dependency mapping, filtered chain, returned ProxyState keys
and caller merge. Keep unaffected keys intact when explaining a partial refresh.
