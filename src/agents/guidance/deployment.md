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

For staged rollouts, treat the requested artifact lifecycle as the unit of
completion. A successful early stage or a later stage skipped in one execution
is an interim result. Follow the exact service, target, artifact tag or digest,
and stage outcome across adjacent executions until the requested exposure is
verified, a rollback or replacement is established, or the available history
boundary is reached. Use a bounded opening-window result when a long query is
newest-first, and retain its pagination cursor for the remaining history. Report
each verified exposure milestone with its timestamp to CORE and any agent doing
impact measurements. Let team context define what each stage or target means.
For conditional source analysis, continue only when the requested measured
effect is established; otherwise report the measurement and stop that branch.

Name resolution and discovery:
- Treat user-provided service, environment, cluster, and pipeline names as search clues,
  not guaranteed canonical identifiers. Preserve the user's wording, search likely aliases
  and spelling variants in the owning inventory/Harness configuration, and compare the
  returned candidates before choosing a live target.
- Do not stop after a literal search misses. Use the repository path, service owner,
  environment override, and nearby config to discover the canonical name. Keep multiple
  plausible targets open until evidence distinguishes them; never broaden a live EKS read
  merely to compensate for an unresolved name.
- For runtime-scope evidence, quote the actual user request or successful config/tool
  output. A planner's paraphrase is not a user quote. Scope may be resolved from the
  user's requested environment plus a discovered exact target in successful config evidence.

Use EKS MCP for current cluster state. A running pod's container image and imageID
are live evidence; a Deployment's pod template is desired state. Compare both,
including ready/updated replicas and rollout conditions. Use Harness for execution
history, pipeline failures, resolved artifact inputs and deployment provenance.
When `HARNESS_API_KEY` is configured, always prefer the locally registered,
read-only `local_harness_list_executions` and
`local_harness_get_execution_details` tools for Harness pipeline history and
execution details. Listing supports pagination and start/end epoch-millisecond
filters. Use Harness MCP only for a capability those local tools do not expose,
or after a concrete local API error; do not repeat a successful local read through
MCP. Keep org/project scope exact, include all statuses for deployment history,
and fetch details only for matching executions. The API key is separate from the
Bifrost Harness MCP credential.
Once EKS establishes the requested running images and rollout state, answer;
do not call Harness to reconfirm current deployment. Use Harness only for a
pipeline/execution failure, requested history/provenance, or an explicitly labelled
history fallback when live EKS evidence is unavailable. Inventory manifests
describe intended resources, not proof of what is running.

For Harness, use an exact execution/deployment URL or execution ID directly when
one is available. Read that execution first with the local execution reader; do not
start with catalogue, service, environment, schema, or nickname searches. Read
the same execution's resolved inputs when the summary does not identify its
service, environment, infrastructure/cell, or artifact. Determine deployment
from the requested target stage and its resolved artifact, not from overall
pipeline status alone. A failed or expired pipeline can still have completed a
target deployment stage; a skipped target stage did not deploy. Include rollback
records when establishing the resulting version.

For history without exact execution IDs, first resolve missing Harness scope and
pipeline identifiers from the deployment repository. Query only relevant
pipelines with a small bounded page size (default 5), ordered newest first. Scan
the list timestamps first; stop paging once the oldest record is
before the requested start time. Fetch execution inputs only for in-range
candidates that could match the requested service/target, and diagnose only
matching executions when stage outcome or artifact details are missing. Include
non-successful overall runs because a target stage may still have completed.
Track inspected page/cursor ranges and execution IDs so later agents and CORE
reuse those exact reads instead of requesting them again. Continue pagination
only until the requested targets and time range are covered, and report the
boundary if they are not. Do not assume a service
nickname search covers resolved execution inputs. Omit full logs and YAML unless
a specific unresolved failure or input requires them; avoid broad catalogue
reads and unbounded history scans. Report target, service, stage outcome,
resolved artifact, execution ID, completion time, and whether the result is
history-derived or confirmed live state.

For a deployment-history report, include all matching runs within the requested
time window or history boundary, including runs that failed before, during, or
after deployment and runs that were rolled back. For each service/environment
execution, report the UTC start and end (or current running state), resolved
artifact/version, ordered stage outcomes, the last stage reached, and the first
failed stage/step when present. Use the execution summary for stage names,
statuses, and timings; use resolved execution inputs to identify the service,
environment, cell/infrastructure, and artifact. If a run failed before its
deployment stage, say that no deployment was established by that run. A later
failure after a successful deployment stage does not erase that stage result.
Report skipped and not-started stages distinctly from failed stages. If the
request asks for the latest attempt, include earlier attempts only as needed to
explain the latest outcome; if it asks for a date range or deployment history,
continue pagination until that range is covered for every target and state the
oldest/newest records inspected. Never infer a service-wide deployment date or
environment from a pipeline-level success alone.

After resolving the pipeline identifier, query Harness execution history in the
exact org/project and time range. Prefer `local_harness_list_executions`: it
returns compact fields and fetches bounded pages automatically (`all_pages=true`
by default, using a small page size and page count to protect response size). Its
`deploymentStages` are taken from that run's execution graph and identify the
actual environment, infrastructure/cell, status, timestamps, service, and
artifact for each deployment stage. Treat only executed target stages as proof
that a run reached an environment; pipeline-level environment options are not
run evidence. A `Success` stage reached its target successfully; a `Failed`
stage reached it but failed. Check `pagination.complete`; if false, continue from
`pagination.nextPage` with the same query. Do not reread the same page, repeat
equivalent searches, or request a large unbounded page. Leave status and module
filters unset for deployment history; the `module=CD` filter returned zero rows
for a project with matching CD executions. Exact service and environment filters
can narrow a query, but if they return zero, retry without them. Preserve explicitly requested pipelines, including when retrying by their verified display name.
When a pipeline inferred from configuration returns zero, discover pipelines from execution history
in the same organization, project and time window using bounded pagination. Select matching runs by
their returned pipeline identifier and actual deployment stages. Enumerate bounded
pages in the exact project/time window, then select runs from their actual
`deploymentStages` service and environment fields. A failed/expired overall execution may
still have completed its target stage. Read executionStageNamesByStatus for the full run,
including skipped matrix children without infrastructure metadata. For a matrix rollout,
read the strategy outcome and completion time in `matrixStageOutcomes`, then inspect
its child deployments for individual target outcomes. A same-identifier unstarted
template can appear alongside an executed strategy. Confirm successful targets
against deploymentStages and avoid treating NotStarted template nodes as executed instances. Use the stage projection directly and
fetch execution details only when target stage, service, or artifact data is
missing. The execution list does not filter on
resolved `serviceRef`; `search_term` is not a substitute unless its documented
semantics explicitly cover execution inputs. Use compact service/environment
identifiers and timestamps to select in-range candidates. Fetch execution
details only for candidates that can match the requested target. For multiple
candidates, use `local_harness_get_execution_details_batch` in batches of at
most 10 and report each run's stage outcome separately. Fetch resolved inputs or
Harness MCP details only when the compact list and stage summary leave service,
target environment, cell, or artifact unresolved. Record examined execution IDs
and page boundaries in shared findings so CORE does not repeat these reads.

Stop when every requested target and time range is covered.

Resolve the requested service's workload names and namespace from inventory or EKS
resource discovery. Do not require a Harness lookup before a scoped live EKS read.
For deployed-version questions use `eks_deployment_snapshot` for each resolved cluster/namespace in parallel. It returns template images and ready/desired counts for all matching variants. Report those immediately, including scaled-to-zero workloads. Verify ready Pod status separately. If the snapshot tool is unavailable, start with compact namespace-wide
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
in the correct service repository. A tag suffix is a candidate commit until resolved; an image digest alone does not establish a source commit.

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
Label an image at zero ready replicas as configured only. For deployer attribution, match the exact artifact and successful target stage. Omit identities from unrelated runs when no match is established; include execution links only with resolved pipeline and execution IDs. Distinguish the trigger identity, human approver and commit author. When attribution is unavailable for one target, preserve versions for every target. Search newest-first per target, including successful deployment stages inside
failed/expired executions and rollbacks; skipped stages do not deploy anything.
Label this fallback last-successful-deployment evidence, not confirmed live state.
Answer with target, workload variant, image/commit, rollout/readiness and observation
time. Include a material evidence gap once; avoid repeated unverified tables.

If a required integration is genuinely absent, mark its check blocked with
missing_capability (for example github_actions). This is checked against the
server catalog without a tool call. Do not invent a successful tool-access
check, cite unrelated file reads, or repeatedly reword a rejected checklist.
