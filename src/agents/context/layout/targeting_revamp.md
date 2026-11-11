Revamp targeting and entity relationships

LS sources: v2/dashboard/targeting/{rules,builder,types,controller}.go;
v2/dashboard/{pagetargeting,spacetargeting,widget_targeting}/;
v2/dashboard/{page,space,widget}/dto.go and lifecycle_handler.go;
v2/sqlc/sql_queries/{page_targeting,space_targeting,widget_targeting}.sql.

The newer model has independently versioned pages, spaces, widgets and targeting
entities. Page detail can reference space-targeting IDs in template slots, with
metadata, names and lazy attributes. This is not simply the old space-page mapping
schema with a renamed table. Resolve the actual entity/version and linked live
dependencies rather than treating a display label as a numeric entity ID.

BuildEntityRules validates condition/resolve documents for entity-specific save
APIs. The reviewed validator recognizes country, platform, cohort, proto version,
partner type, filter and degraded-state dimensions with constrained operators.
Conditions are structured, and default can be NoOp or a validated resolve object.
Read the entity-specific resolve parser for required IDs/fields. A default NoOp is
not the same as a broken request or a universal fallback page.

Page-targeting routes include /v2/page-targeting-rules and per-version targeting
updates. Widget/space targeting have corresponding entity services/controllers;
they are separate from legacy /page-resolution-rules CRUD and legacy PRR field
priority. Do not transfer the legacy fallback algorithm to the new stored rules
without locating the applicable evaluator and serving path.

For missing layouts, distinguish invalid save payload, missing linked entity,
non-live dependency, approved-but-unpublished version, stale base/version and
serving-path mismatch. Trace the page -> targeted slot -> resolved entity and its
template/WTI. Presence of valid Postgres JSONB rules or a successful dashboard save
does not prove legacy PComp traffic evaluates them at the reviewed revision.

These contracts are explicitly version-sensitive during LS revamp. Inspect the
consumer/controller/store together when schemas or rules change, rather than
assuming the current DB model is the permanent architecture.
