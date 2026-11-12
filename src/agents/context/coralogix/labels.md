Resolve identifiers and scope

- datacenter is a metric label, not a universal cluster alias. PComp has explicit
  sgp and mena queries; auth data_center selectors list sgp, eu, cmd and mum.
  A dashboard variable called data_center is not necessarily the series label.
  Confirm the selected metric's actual label values. Do not globally replace eu
  with mena, or assume either string denotes the same value in every dataset.
- source_cluster values are exact cluster names. Consult the shared topology
  reference and hs-k8s-app-inventory for cluster, namespace and workload mapping.
  Auth generally uses auth and core uses hs-core, but old panels may differ.
  Production/load counterpart mappings are topology hints, not identical metrics,
  config or capacity. PP/preprod and shared load cluster use require explicit scope.
- PComp's $deployment comes from mixin_pod_workload filtered by datacenter,
  namespace=hs-core and workload=~page-compositor-gql.*. Its service series values
  must still be confirmed. Default and start/fleet-3 placement differs from watch,
  ads and CVD. Fleet labels, workload names and origin names are not interchangeable.
  Use topology plus live/inventory evidence for the requested fleet/cell only.
- GQL sidecar metrics use the PComp service/workload and container=graphql;
  standalone GQL uses hsx-rust-graphql-gateway* with container=main and source_cluster.
  Resource queries may use pod, namespace and container instead of service.
- Pod names are ephemeral. Resolve workload ownership with EKS/inventory and
  selectors; use exact pod values or deliberate escaped regexes. Default fleet
  prefixes can accidentally include other fleets: retain relevant exclusion or
  owner matching. CPU/memory ratios must match the same pod/container sets and
  avoid many-to-many joins. A Deployment's desired template is not a running pod.
- Different clusters can expose different service label values for the same
  logical service. Use metric label discovery or dashboard variable queries to
  find actual values. Grafana label_values and query_result are UI helpers;
  use Coralogix metadata tools or ordinary PromQL, not these helpers as expressions.
- Coralogix application/subsystem and Kubernetes labels need independent discovery.
  Discover log fields via search_for_fields/metadata and inspect a bounded sample.
  Do not assume logs expose the same service, pod or cluster fields as metrics.
  Preserve prod/nonprod isolation and correlate scope and time before linking events.
- Prefer aggregate/range summaries, then drill into outlier pod/route/subgraph
  dimensions. Use a diagnostic ID when useful; ordinary symptom/time/field queries
  are valid. Do not fetch full log streams or full pod specs to answer a small query.
- Empty/error/truncated responses do not establish zero traffic or absence. Check
  metadata and one specific mismatch; explain a blocker when the source cannot help.
