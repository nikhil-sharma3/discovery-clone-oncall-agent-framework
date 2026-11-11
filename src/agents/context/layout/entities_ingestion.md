Entities, templates, lazy spaces and WLR

LS sources: service_factory/services/{page_service,space_service,widget_service,
widget_type_instance_service,widget_type_configuration_service,
template_computation_service,space_page_mapping_service}.go; server/common/service.go;
WLR/http/controller/controller.go; WLR/v2/http/controller/controller.go;
v2/dashboard/wti/; config/page_template_config/.

Pages reference positioned spaces; spaces contain positioned widgets. Reusable
spaces, lazy loading, widget enablement/boosting and pagination can change which
widgets are returned without changing the underlying widget definition. Inspect
mapping rows and entity metadata, not only the displayed name. GetPageV2 requests
normal serving behavior with disabled-widget/lazy-space expansion controls distinct
from dashboard detail/preview flags. Pagination returns next offset/size alongside
the accepted widgets; filtered/skipped widgets can affect continuation metadata.

Lazy-space name resolution is an explicit API using page ID, space name and cohort.
The selected ID may differ across cohorts. PComp subsequently fetches/builds that
space; LS marking a space lazy is not itself a client network fetch. Dynamic
candidate/ranking endpoints expose LS metadata; commons dynamic_ls resolves
provider placeholders before PComp hydration. Use the PComp reference for that path.

Widget type, WTI, widget placement and widget template are distinct objects.
Template computation and platform/proto compatibility influence the final template;
a binder implementation existing in source does not mean LS selects it for every
client. Trace WTI registry, widget parameters/children, template versions and
the selected consumer proto before investigating a binder payload.

WLR ingests registry definitions from the binder-query ecosystem. The legacy
/wlr/widget-type-instance-definitions handlers and newer /v2/wlr equivalents
are separately wired; the latter use the v2 WTI service when enabled. New WLR
headers can carry previous/current commit and workflow provenance. Verify ingestion
target/version and resulting definition rather than inferring ingestion from a
successful plugin build. Ingested WTI metadata and deployed binder binaries are
separate artifacts and can diverge. Template validation also involves the component
registry; a failed validation need not originate in the database.
