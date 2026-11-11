Serving APIs and legacy resolution

LS sources: main.go; server/http/controller/controller.go; server/common/service.go;
service_factory/{service_factory.go,services/page_resolver_service.go,
services/page_resolution_rule_service.go,services/page_service.go};
datafactory/sqlc_model/sqlc/sql_queries/page_resolution_rule.sql.

The serving HTTP controller registers /v2/page, /v2/pages/:pageId, page-instance,
space/widget/WTI, proto-version-list, filter and space-name-resolution endpoints.
These are layout responses, not PComp's fully hydrated client page. Page lookup
by selection criteria differs from lookup by numeric page ID and from lightweight
page-instance metadata. Match the actual route before interpreting the response.

GetPageV2 parses proto version, constructs criteria from page name, country,
platform, cohort, proto version, page state, filters, degradation and partner,
resolves a page ID, then asks the page service for structure. In the reviewed
main.go this LayoutService is built from the legacy service factory, not from
the Postgres v2 dashboard factory. A /v2 serving route is not proof of revamp DB use.

ResolvePageID validates criteria, can substitute default filters for recognized
filter-validation errors, fetches matching/default PRRs, applies configured field
priority, then selects a compatible proto rule. At the reviewed config revision,
priority_fallback.fields is page_state, filters, platform, partner_type, cohort_id,
degradation_state. This is configuration, not an eternal hardcoded priority.
The resolver's predecessor search and SQL proto bounds matter; a newer requested
proto need not select an exact-equal PRR. Commons has separate proto normalization.

For a wrong page, compare criteria entering LS, matching/default rules, each
fallback decision, candidate proto bounds and the selected page ID. A portal list
filtered by page ID does not demonstrate which PRR a consumer request selected.
For no page, separate invalid criteria, unmatched PRRs/proto, entity lookup and
cached 400/404 responses. Preserve the request dimensions when comparing direct
LS, Nginx and PComp responses; different cache keys can legitimately select
different layouts.
