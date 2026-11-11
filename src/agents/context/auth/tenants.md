Tenant and platform variations

Start from the actual token tenant claim and platform header. Do not infer either
from the app name, a URL nickname, or another user's request.

In `um-token-validator/app/rule_engine/validator/common_validator/common_validator.go`,
`isEnrichmentDisabledForTenant` matches the CRIC_INFO tenant. It skips the normal
ProxyState-to-Passport enrichment step there. In
`app/rule_engine/enricher/proxystate_enricher/proxystate_enricher.go`, Enrich returns
early for the same tenant before calling Gateway Enrich. Missing ProxyState on
that path can therefore be intentional, not an Enrich connectivity failure.
This does not establish that all token validation/refresh is skipped for Cricinfo.
Final Passport assembly in `app/auth/ext_auth.go` can process existing ProxyState
independently; no new Enrich fetch is not proof that no carried data reaches the
downstream Passport. The exemption described here is the gateway-mediated path,
not proof that Gateway Enrich rejects every direct request for that tenant.

`user_token_manager.go` preserves tenant on local token regeneration and selects
tenant-specific refresh config, with default fallback and guest/non-guest branches.
Trace `app/config/config.go` to determine file versus dynamic overrides and the
evaluation data center. Tenant-specific refresh behavior is not proven by the
global default alone.

Start redirection has a separate configurable tenant skip map in
`app/auth/ext_auth.go` (`IsRedirectRequired`, `skipSDForTenant`). Do not assume the
enrichment exemption automatically means the same redirection behavior.

JioBharat/KaiOS follow distinct refresh and Passport enrichment branches in
CommonValidator. Independently, both Auth Gateway and Gateway Enrich have platform
gates. Compare both services' effective configuration and deployed revisions;
enabling one side is insufficient to prove end-to-end enrichment.
