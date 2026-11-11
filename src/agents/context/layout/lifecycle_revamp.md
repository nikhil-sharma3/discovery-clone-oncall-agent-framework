New entity lifecycle, review and publication

LS sources: v2/entity/enums.go; v2/dashboard/lifecycle/{controller,service,
entity_handler,review_policy}.go; v2/dashboard/{page,space,widget,pagetargeting,
spacetargeting,widget_targeting}/lifecycle_handler.go; v2/database/transaction.go.

These are Postgres-backed revamp paths when enabled, not a description of every
legacy dashboard action. Entity ID, version row/name, numeric version and state
are separate fields. Names of a Retool application/resource do not establish that
its request reaches these controllers.

The lifecycle controller exposes /v2/:entity/versions/:version_name/transition,
publish, restore, diff, plus entity draft/archive/audit and review-list routes.
State enum includes draft, in_review, approved, rejected, changes_needed, stale,
live, archived, discarded and deleted. State presence does not mean every transition
is valid. Trace the specific requested action and current state through validation.

Submit validates entity-specific dependencies; page validation can require linked
space-targeting versions to be live and compatible with templates. Approval uses
permission/self-approval policy. Publish requires approved state, locks the version
and current live version, checks the draft's previous-live base for conflict,
archives the old live version, marks affected dependents stale and records events
within a transaction. A competing publish can invalidate a draft's base even when
the portal still displays an earlier approved state.

Restore operates on archived versions and has its own transactional event and
dependency behavior. It is not synonymous with a deployment rollback or arbitrary
SQL reversal. Audit/diff/review responses are evidence for diagnosing conflicts,
missing dependencies and incorrect UI state; the investigative agent reads them,
not automatically publishes or restores configuration.

A successful new lifecycle publish changes this persistence path. At the reviewed
main wiring, serving LayoutService still consumes legacy services. Establish the
actual deployed serving/migration path before promising that this publish must
immediately appear in legacy LS, Nginx or PComp responses. Cache visibility is a
further independent boundary after persistence/selection are established.
