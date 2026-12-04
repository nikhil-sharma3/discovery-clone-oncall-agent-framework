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
