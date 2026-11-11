Token refresh

Source: `um-token-validator/app/rule_engine/validator/common_validator/`:
`common_validator.go` and `user_token_manager.go` (`Validate`, `RegenerateToken`,
`getTokenRefreshConfig`, `fetchFreshPayload`).

After validation, force-block is checked before normal refresh handling. Refresh
can be triggered by expiry, presence of the configured force-refresh header, or a
matching force-refresh enforcement record when enabled for the rule and globally.
JioBharat/KaiOS have an explicit refresh-skip branch. Cache intent and PII migration
can alter this control flow; inspect their actual branches for the requested case.

The refresh config is selected by token tenant (falling back to default) and guest
versus non-guest token type. `RegenerateToken` fetches fresh UM data only when both
fresh-payload and tenant/type call-to-UM settings permit it. Follow the selected
UMRefreshAPI and circuit breaker; do not assume every refresh has a UM request.

Inspect UM HTTP status and parsed business error separately. Transport/5xx failure,
ordinary 4xx, session errors such as ERR_UM_317/318, parse errors and PII migration
take different paths. An expired token can be locally regenerated with configured
gateway TTL/stale status when allowed. A force refresh on a still-valid token does
not get its validity extended merely because UM failed. Explicit BlockRequestRequired
causes denial; some errors are forwarded in Passport instead.

Report success only when NewToken/IsTokenRefreshed and outgoing headers support it.
Distinguish expiry versus subscription/forced refresh reasons. In `engine.go`,
automatic ProxyState enrichment after refresh excludes the expiry reason; selective
enrichment and route-selected enrichers are independent triggers.
