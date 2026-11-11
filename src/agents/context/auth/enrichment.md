Enrichment and dependency checks

Caller: `um-token-validator/app/rule_engine/engine.go` and
`app/rule_engine/enricher/proxystate_enricher/proxystate_enricher.go`.
Check selected route enrichers, global eligibility, tenant/platform, force-block
and cache intent before expecting a network call. On start requests,
CheckIfSkippable supports BAU, ENRICH_ON_EXPIRE and USE_STALE; missing data, expired
data and merely extended TTL are different cases. Gateway POSTs Passport/request
context and reads JSON `proxy_state`; it then merges/forwards that data.

Auth Gateway also has direct cohort/segment/geo enrichers under
`app/rule_engine/enricher/`. Inspect the selected chain before assuming every
enrichment is delegated to Gateway Enrich or uses the same backend/data contract.

Receiver: `seceng-gateway-enrich-service/src/main/go/com/hotstar/app/`:
`controllers/router.go`, `controllers/enrich_handler/enrich_handler.go`.
POST `/v1/enrich` and GET `/v1/refresh` differ. Inspect GetEnrichers, configured
status/platform maps, selective filtering and ordered execution groups. Enrichers
within a group run concurrently with per-step timeout; dependencies can cross groups.

Use the matching `enrichers/<name>_enricher/<name>_enricher.go`:
- Cohort: BuildRequestBody selects enabled cohort groups and each group's identity
  type. Missing HID/PID/ADID can fail construction; some hardware-ID cases skip a
  group instead. Check outbound request, endpoint/circuit breaker, response status,
  group-specific fallback, data-size limit and final Passport/ProxyState status.
- Segment: PID is required. Hardware ID can override Passport DID; ADID/LAT/client
  capabilities and platform affect the request. Migration rollout can select a
  different service URL, so compare the actual chosen backend before blaming it.
- AB: requires Passport user/cohort data and has cohort dependency handling. It can
  use the AB SDK first, then HTTP fallback. Check cohort outcomes and execution order
  before treating absent experiments as an AB-provider outage.
- Location: uses the snapshot ID already in request-derived Passport geolocation;
  this enricher does not perform a fresh location-service lookup. Missing snapshot
  yields UNKNOWN/error; size limits can mark OVERSIZE. Trace upstream location input.

Inspect statuses (UPDATED/FAILED/UNKNOWN/OVERSIZE), timeout/circuit-breaker results,
ProxyState issue time/TTL, purge status and fallback assembly. HTTP 200 or a nonempty
ProxyState header does not prove every enricher returned fresh successful data.
