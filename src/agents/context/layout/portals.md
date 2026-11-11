Retool portals and repository-based investigation

Retool repo paths:
- apps/hs-core/Page Layout Dashboard/
- apps/hs-core/Hotstar Page Portal (HoPP) (Formerly Content Ops Dashboard)/
- apps/hs-core/Hotstar Page Portal (HoPP) 2.0/
- resources/hs-core-protected/{Layout Service Dashboard,LS 2.0 Rest API,
  Page Compositor}/resource.json

The owner confirms the first two are the relevant older portal/current HoPP pair.
Keep HoPP 2.0 as an additional versioned export, not an assumption about active UI.
The repository README's older Layout Service Dashboard app example is not the
actual current app-directory inventory. Search paths and functions.rsx directly.

Trace component/event -> JavascriptQuery/lib transformer -> RESTQuery ID/method/
path/body -> resource UUID/base URL placeholder -> LS route. functions.rsx contains
query bindings; lib/ contains included logic, and src/ contains components/events.
Resource names are not backend API versions: Layout Service Dashboard and LS 2.0
Rest API both use RETOOL_EXPOSED_LS_DASHBOARD_URL in the reviewed resource source.
Resolve environment selection from configured resource values; no credentials
or live Retool MCP access are implied by reading these definitions.

Page Layout Dashboard defines page/PRR/widget/lazy-space operations. Current HoPP
includes layouts/spaces/trays, linking pages, boosting schedules and PComp previews.
Display terms such as layout or tray can correspond to space/widget IDs in LS;
read the REST query before selecting an entity service. Javascript transformers
can alter IDs, filters, pagination and displayed error state independently of LS.

HoPP preview uses the Page Compositor resource, selected request dimensions,
dashboard preview context and draft/degradation headers. A preview that differs
from serving traffic may be intentional. The preview click helper races the
request against a UI timeout; distinguish a portal timeout from a server deadline.

The source exports can drift from deployed server routes: current HoPP includes
a publish path without the versions segment used by the reviewed new lifecycle
controller, whereas HoPP 2.0 includes newer transition/review paths. Compare exact
export and deployed LS revisions before attributing a 404 to DB or permissions.
Retool source is read-only evidence here. The repo README explicitly says not to
manually edit apps/resources to update the running UI; this agent does not do so.
