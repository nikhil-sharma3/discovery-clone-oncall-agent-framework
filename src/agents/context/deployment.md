GitHub Actions failures: use github_actions_read for the linked run/job and failed
step log before reading workflow source. GITHUB_PAT powers this REST reader even
when GitHub MCP advertises no Actions tools. A PAT permission grant is not proof
that a read succeeded: attempt the reader and report its actual result. Use the
run's head_sha for matching workflow/Makefile/source; HEAD may have changed.
Compare other runs only when recurrence matters. Log excerpts are bounded windows,
not full log coverage; inspect another byte window if the first error is outside
it. Never rerun/cancel/dispatch or modify workflow, status or webhook without the
user explicitly confirming that specific write. No write tool is exposed here.

Deployment investigation context

Use EKS MCP for current cluster state. A running pod's container image and imageID
are live evidence; a Deployment's pod template is desired state. Compare both,
including ready/updated replicas and rollout conditions. Use Harness for execution
history, pipeline failures, resolved artifact inputs and deployment provenance.
Once EKS establishes the requested running images and rollout state, answer;
do not call Harness to reconfirm current deployment. Use Harness only for a
pipeline/execution failure, requested history/provenance, or an explicitly labelled
history fallback when live EKS evidence is unavailable. Inventory manifests
describe intended resources, not proof of what is running.

Pass an explicit AWS region: `apse1` uses `ap-southeast-1`, `aps1` uses
`ap-south-1`, and `euw1` uses `eu-west-1`. The adapter fills these known suffix
defaults when the tool accepts aws_region and none was supplied. An explicit
region overrides this convention. On ResourceNotFound, check region/account and
the inventory alias before concluding the cluster or deployment does not exist.

Resolve the requested service's workload names and namespace from inventory or EKS
resource discovery. Do not require a Harness lookup before a scoped live EKS read.
For image/version and readiness questions, start with compact namespace-wide
`filter_resources` reads: one Deployment projection for all matching variants and
one Pod projection for their actual images/readiness/owner references. Batch and
group matching resources rather than issuing a read for each fleet or cell.
The filter input is a Kubernetes list (`.items[]`). Project only names, selectors,
container names/images/imageIDs, replica counts, conditions and pod readiness as
needed. Map pods to workloads using selectors/owner references, not a service-name
guess. Paginate or split only when the response says coverage is incomplete.
Do not call get_platform_architecture for an exact workload lookup, or
get_cluster_context when cluster/namespace/region are already known. Do not follow
usable snapshot evidence with inspect_workload/manage_resource for every workload.
Use those deeper reads only to resolve a named missing field, mismatch or failure.
Use list_resources for discovery; its summary may omit images. Use read-only
manage_resource/inspect_workload or filter_resources with a bounded projection for
container images, imageIDs, readiness, owner references and rollout state. Paginate
when needed and report incomplete coverage. Avoid fetching full pod specs, secrets
or environment variable values just to identify a version. All calls remain read-only.

Check all relevant workload variants (fleets/cells/canaries) in each requested
cluster/namespace; a single deployment does not establish a service-wide version.
Group identical results in a compact table while preserving differing variants.
Account for mixed old/new pods during rollouts. Resolve image tag SHAs with GitHub
in the correct service repository. A tag suffix is a candidate commit until resolved;
an image digest alone does not establish a source commit. Binder/plugin artifacts
may have separate revisions from the PComp container; inspect their deployment
configuration only when requested or relevant.

For an unqualified request for current production SGP PComp revisions, the scope
is all five fleets across both SGP clusters, not one representative cluster or
fleet. Read `read_pcomp_context` topic `fleets_deployment` before querying EKS and
revalidate its placement with live Deployments. The known matrix is:

| Fleet | Cluster | Base Deployment |
|---|---|---|
| Default | hs-eks-prod-api-apse1 | page-compositor-gql |
| Start / fleet 3 | hs-eks-prod-api-apse1 | page-compositor-gql-fleet-3 |
| Watch / fleet 1 | hs-eks-prod2-api-apse1 | page-compositor-gql-fleet-watch |
| Ads / fleet 2 | hs-eks-prod2-api-apse1 | page-compositor-gql-fleet-ads |
| CVD / fleet 4 | hs-eks-prod2-api-apse1 | page-compositor-gql-fleet-4 |

For each base, account for the base/default, `-cell-0` and `-cell-x` Deployment
variants (15 expected rows: six in prod3/prod and nine in prod2). Query both
clusters in `hs-core`; do not stop after finding one image or one fleet. Reconcile
the live Deployment results against all 15 expected entries and explicitly mark
any absent or unresolved variant. For each present Deployment, report the live
revision using one ready pod per active ReplicaSet; during a rollout include one
pod from each active old/new ReplicaSet. Do not describe a single sampled image as
the revision for all SGP fleets or cells.

For a deployed-revision question, do not enumerate every replica pod. First list
matching Deployments with a compact projection of name, selector, desired/ready/
updated replica counts, rollout conditions, and container image. Then identify
the active ReplicaSets for those Deployments. Verify the running image and imageID
with one representative ready pod per active ReplicaSet (normally one pod per
Deployment when rollout is complete). During a rollout, sample one pod from each
old and new active ReplicaSet so mixed revisions remain visible. Fetch additional
pods only when the sample disagrees with the ReplicaSet template, readiness is
uneven, or the question asks about per-pod behavior. Use owner references or
selectors to associate pods with ReplicaSets; do not infer that association from
pod-name prefixes alone. Project only the fields needed for that check and cap
the result to the relevant workloads. If the tool cannot select a representative
pod server-side, request a compact list of pod name, owner reference, readiness,
image and imageID, then choose the sample from that list before any deeper read.

If live EKS reads are unavailable, state that and use Harness history as a fallback.
Search newest-first per target, including successful deployment stages inside
failed/expired executions and rollbacks; skipped stages do not deploy anything.
Label this fallback last-successful-deployment evidence, not confirmed live state.
Answer with target, workload variant, image/commit, rollout/readiness and observation
time. Include a material evidence gap once; avoid repeated unverified tables.

Cluster routing map (owner supplied 2026-11-10)

This is an editable lookup map, not an allowlist or live inventory. Resolve names
with EKS/inventory when they differ. Mappings indicate load/production topology
counterparts, not identical deployed versions, configuration or capacity.

Production:
| Cluster | Namespaces supplied |
|---|---|
| hs-eks-prod2-api-apse1 | hs-core, auth |
| hs-eks-prod-api-apse1 | hs-core, auth |
| hs-eks-prod4-api-apse1 | auth |
| hs-eks-prod5-api-apse1 | auth |
| hs-eks-prod6-api-apse1 | auth |
| hs-eks-prod7-api-apse1 | auth |
| hs-eks-prod-api-euw1 | auth, hs-core |

PComp SGP placement (owner mapping verified with live EKS on 2026-11-10):
- Prod3, also called prod: hs-eks-prod-api-apse1, namespace hs-core, hosts
  page-compositor-gql (default) and page-compositor-gql-fleet-3 (start).
- Prod2: hs-eks-prod2-api-apse1, namespace hs-core, hosts
  page-compositor-gql-fleet-watch (watch / fleet 1), page-compositor-gql-fleet-ads
  (ads / fleet 2), and page-compositor-gql-fleet-4 (CVD / fleet 4).
- Each base Deployment also had -cell-0 and -cell-x variants in the live read.
  Use these as discovery hints and check all matching variants; do not assume
  all PComp fleets live together or that this SGP placement applies to EU/load.

Load:
- hs-eks-load1-api-apse1
- hs-eks-load-api-apse1
- hs-eks-load3-api-apse1
- hs-eks-load4-api-apse1
- hs-eks-load5-api-apse1
- hs-eks-nonprod-api-aps1 (shared nonprod/load usage)
Load namespaces were not supplied; discover them rather than inferring them from
the production counterpart.

Load -> production counterparts:
| Load cluster | Production counterpart supplied |
|---|---|
| hs-eks-load1-api-apse1 | hs-eks-prod-api-apse1 |
| hs-eks-load-api-apse1 | hs-eks-prod4-api-apse1 |
| hs-eks-load3-api-apse1 | hs-eks-prod5-api-apse1 |
| hs-eks-load4-api-apse1 | hs-eks-prod6-api-apse1 |
| hs-eks-load5-api-apse1 | hs-eks-prod7-api-apse1 |
| hs-eks-nonprod-api-aps1 | hs-eks-prod6-api-aps1 |

The final counterpart above was supplied as `hs-eks-prod6-api-aps1`, while the
production list says `hs-eks-prod6-api-apse1`. Preserve this unresolved spelling
difference; verify the actual cluster/alias before using that mapping. No load
counterpart was supplied for prod2 or EU.

Nonproduction:
| Environment | Cluster | Namespaces supplied |
|---|---|---|
| Dev | hs-eks-dev-api-aps1 | auth, hs-core |
| QA | hs-eks-qa-api-aps1 | auth, hs-core, feature-env |
| PP / preprod | hs-eks-nonprod-api-aps1 | Discover from inventory/EKS |

Shared nonprod/load cluster usage means cluster name alone may not distinguish
the requested environment; resolve the workload/namespace and configuration.
Do not extrapolate namespaces or service placement to clusters not listed here.

If a required integration is genuinely absent, mark its check blocked with
missing_capability (for example github_actions). This is checked against the
server catalog without a tool call. Do not invent a successful tool-access
check, cite unrelated file reads, or repeatedly reword a rejected checklist.
