Fast investigation entry points

Capture only what changes the investigation: environment/region, operation/field,
WTI/template or binder/query identifier, variables/context, affected DDS, request
time/error and fleet/cell/container when relevant. Infer scope from evidence and
ask a follow-up only when it materially prevents progress.

For missing/wrong widget data, inspect query.gql and mapper/binder selection first;
then schema field ownership and the actual downstream error. For validation or
planning failures, compare operation+variables with the applicable Hive artifact
and deployed router/schema load evidence. A CDN schema change does not prove a
pod reloaded it. For a timeout/reject, inspect target config plus CB and DDS
latency/error metrics; distinguish a PComp deadline from a Router/DDS deadline.

For wrong routing, compare schema URL, X-Hs-DDS-Fleet and configured fleet mapping.
For cache or dedup issues, first identify the responsible layer, then check its
enablement/key/context/metrics; do not conflate PComp cache, custom subquery cache,
APQ and router in-flight deduplication. For deployment/version questions, use
EKS and inspect the graphql container separately from main.

Start with code/config/Hive and relevant operational evidence. Use repo LLM Wiki
for orientation if useful; Confluence/Jira only for an unresolved documentation,
ownership or history need. Collaborate with PComp, Deployment or the domain owner
as appropriate; stop once evidence answers the question or further calls cannot
close the specific blocker. Avoid repeated broad scans or an upstream Rust tour.
