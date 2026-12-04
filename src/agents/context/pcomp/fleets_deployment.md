Fleet, configuration and deployment context

Fleet nomenclature: watch is fleet 1; ads is fleet 2; Start/freshstart is fleet 3;
CVD is fleet 4; the remaining fleet is default. The EKS deployment names use
fleet-watch and fleet-ads rather than numeric fleet-1/fleet-2. Owner says Akamai selects the appropriate origin for
start/watch traffic. Repositories confirm fleet configuration and inventory names,
but do not independently establish every current Akamai path/origin rule.

Inventory source: hs-k8s-app-inventory/hs-core/page-compositor-gql/manifest.yaml
and overrides/. The table combines their configuration selectors with the live
EKS workload names and placement verified below:

| Purpose / fleet | Cluster | Base Deployment name | FLEET configuration selector |
|---|---|---|---|
| Default | hs-eks-prod-api-apse1 (prod3 / prod) | page-compositor-gql | No FLEET override in sgp.yaml |
| Start / fleet 3 | hs-eks-prod-api-apse1 (prod3 / prod) | page-compositor-gql-fleet-3 | prod-sgp-fleet-3 |
| Watch / fleet 1 | hs-eks-prod2-api-apse1 | page-compositor-gql-fleet-watch | prod-sgp-fleet-1 |
| Ads / fleet 2 | hs-eks-prod2-api-apse1 | page-compositor-gql-fleet-ads | prod-sgp-fleet-2 |
| CVD / fleet 4 | hs-eks-prod2-api-apse1 | page-compositor-gql-fleet-4 | prod-sgp-fleet-4 |

Live EKS filter_resources reads on 2026-11-10 verified these names and placement
in namespace hs-core, with complete namespace Deployment enumeration. Each base
Deployment also had matching -cell-0 and -cell-x variants: nine matched Deployments
in prod2 and six in prod3/prod. All matched Deployments had ready=desired in that
snapshot. This is observed placement/readiness, not a permanent inventory or a
claim that replica counts never change. The FLEET selector column comes from
reviewed inventory/config files, not an inference from the deployment suffix.
The prod3/prod alias is the owner's name for hs-eks-prod-api-apse1.

PComp __resources/app_configs/prod-sgp-fleet-{1,2,3,4}.json descriptions agree with
watch, ads-widget, start/freshstart and CVD intent. Do not substitute fleet-watch
or fleet-ads for the FLEET config selector when reading the code's config files.
For all-environment coverage, inspect the siblings of sgp.yaml in the same inventory directory. develop.yaml, qa.yaml and preprod.yaml identify separate nonprod configurations. eu.yaml sets APP_ENV to prod-mena. Load has base and per-fleet overrides, and prism-npd.yaml is an additional inventory entry. Confirm current placement and live status; an override alone does not prove an active Deployment. Do not infer all fleets exist
in every cluster; cells/canaries and shared dependencies may differ.

config/config.go loads base/environment configuration and merges the FLEET file.
Runtime remote-config/AB decisions are evaluated through clients as well. Resolve
the actual ENV/FLEET plus the relevant evaluation dimensions and consumer version;
a checked-in default is not proof of an effective runtime value. Inspect per-fleet
timeouts, endpoints, plugin configuration and load-shedding before comparing fleets.

Use EKS via Deployment for actual workload/pod images, sidecar/container identity,
rollout and readiness. A PComp pod may also contain Router/exporter containers;
their commits are separate. Per-domain binder commits and manifests are another
version axis, obtainable through loader/version evidence, not just the PComp image.
Use Harness for pipeline failures or execution history, not to reconfirm an EKS
snapshot that already answers current state. Inspect exact fleet/cell coverage.

For suspected misrouting, compare incoming path, CDN-selected origin evidence,
actual workload/fleet identity and configured behavior. Do not claim a code-only
review proves which live Akamai origin received a particular request.
