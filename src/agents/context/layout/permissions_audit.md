Portal permissions, validation and audit

LS sources: rbac/middleware.go and permissions; utils/common.go;
service_factory/services/{rbac_auth_service,session_service,audit_log_service_v2}.go;
dashboard/http/controller/auth_v2/; v2/dashboard/lifecycle/review_policy.go;
v2/http/middleware/entity.go. Retool: active app functions.rsx and resource bindings.

At the reviewed code, HoPP caller identity influences the authorization middleware.
Authentication and action permission checks are separate. An absent/expired token,
permission denial, runtime permission bypass setting, invalid entity selector and
invalid lifecycle transition yield different outcomes. Legacy caller compatibility
is present, so do not assume old portal and HoPP have identical enforcement just
because both use LS dashboard resources. Compare actual caller/resource/route and
the deployed middleware; do not change request identity to evade a failure.

Endpoint permission names differ by operation: create/edit/link/template/targeting,
publish and approval are not one generic layout-edit permission. Review policy
can restrict self-approval. Required dependency/live-state validation is another
layer after access checks, and a conflict is not automatically an auth problem.

Legacy session/transaction services record contextual changes and audit records.
The newer lifecycle has entity/version audit events, version history, review
queues and diffs. Choose the audit model used by the actual mutation route.
Timestamps, acting user, previous/current version and linked entity references
can explain a change without querying raw tables or exposing credentials/tokens.

For portal failures trace UI event, selected record/version, transformed request,
HTTP status/body and matching LS operation. A Retool success toast or a local
table refresh is not proof of commit/publication. UI timeout/error transformations
can hide the actual backend response. Repository-only investigation cannot attest
to the current live Retool user's permissions, app state or resource values.
