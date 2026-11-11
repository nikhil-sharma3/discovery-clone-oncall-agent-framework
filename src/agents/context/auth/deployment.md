Deployment and infra map

Inventory repository: `hotstar/hs-k8s-app-inventory`, under `auth/` (auth namespace).
Map repository names to inventory app names before querying Harness or metrics:

| Code repo | Inventory directory / base app |
|---|---|
| um-token-validator | auth/gateway-auth-service |
| seceng-gateway-enrich-service | auth/gateway-enrich-service |
| um-token-enforcer | auth/seceng-gateway-enforce-service |
| seceng-gateway-dummy-service | auth/gateway-dummy-service |
| seceng-gateway-enforce-builder-service | auth/seceng-gateway-enforce-builder-service |

Read `manifest.yaml` plus the selected `overrides/*.yaml`. Config source files,
mounted destinations, environment selectors and app names can differ by target.
Never read or expose Vault credentials to establish this mapping.

Owner topology: Auth Gateway is deployed across clusters; the other auth services
(Enrich, Enforcer and Enforce Builder) are shared services on prod4 in production SGP.
Dummy Service has its own per-cluster overrides; do not apply this shared-prod4
placement to it. Inventory contains per-cluster
Gateway Auth overrides, including prod4, other production clusters and load targets.
An example is `overrides/hs_eks_prod4_api_apse1-sgp.yaml`, whose app name is
`gateway-auth-service-prod4`. Do not substitute a generic app name when a cluster
override changes it, and do not assume every possible future cluster is deployed.

The SGP Enforcer/Builder overrides select `prod4.json`; Enrich's SGP Harness
monitoring uses `source_cluster="hs-eks-prod4-api-apse1"`, namespace auth and
`gateway-enrich-service.*` pods. EU and nonprod have separate overrides and targets:
prod4 is not a universal region-independent cluster name. Resolve those targets
from their environment/infra mapping before PromQL or deployment claims.

Harness reference: `hotstar/harness-ng-projects/Org/hotstar/Projects/Auth/`.
Reviewed Enrich input set has orgIdentifier hotstar, projectIdentifier auth,
pipeline service_deployment and serviceRef seceng_gateway_enrich_service. Discover
other exact IDs from Services/Input Sets; folder capitalization is not an ID.
Inspect matching Overrides and Monitored Services for infra/metric selectors,
then use EKS live reads for running versions; use Harness for pipeline failures
and execution history when needed. Manifest existence or $IMAGE
is not proof of a current running version. Gateway and Enrich may be in different
clusters, so caller-cluster labels must not be reused blindly for shared services.
When EKS MCP tools are available, inspect live workload/pod image IDs and rollout
state for the mapped cluster/namespace. Use that evidence to establish current
state; use Harness to explain the deployment history and intended artifact.
For connectivity/timeout issues, resolve the gateway's configured Enrich URL and
the matching service/ingress and cluster target before choosing where to search
logs or metrics. The affected request cluster need not host the shared dependency.
