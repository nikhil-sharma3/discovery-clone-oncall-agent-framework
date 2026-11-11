Live deployment and inventory orientation

Inventory: hs-k8s-app-inventory/hs-core/hsx-rust-graphql-gateway/manifest.yaml
describes standalone main process; hs-core/page-compositor-gql/manifest.yaml
describes main=PComp and graphql=Router (with exporter also observed live).
Router image repository is apollo-rust-gateway. Inventory exposes router health
on 8088 and metrics on 4000, with GraphQL configuration under config/. These are
reviewed settings, not proof that every live target has the same effective ports.

EKS Pod enumeration on 2026-11-10, namespace hs-core, confirmed:
- hs-eks-dev-api-aps1: standalone hsx-rust-graphql-gateway and page-compositor-gql
  graphql sidecar; sampled router tags end in 0861f94.
- hs-eks-prod-api-apse1: standalone plus PComp sidecars. Sampled ordinary targets
  end in 3aba782; a PComp cell-0 sidecar ends in 0861f94.
- hs-eks-prod2-api-apse1: PComp fleet sidecars; sampled fleet-4 ordinary/cell-0
  router tags end in 3aba782/0861f94 respectively. No standalone pod matched the
  complete namespace sample; do not generalize this absence to every cluster.
- hs-eks-prod-api-euw1: standalone and PComp sidecars, with sampled ordinary
  3aba782 and PComp cell-0 0861f94 router tags.

These are observed tag suffixes, not digest-proven builds or a permanent version
matrix. The observations establish coexistence and deployment modes; query EKS
again for the requested target, images/imageIDs, readiness, rollout and exact
revision. Do not assign the PComp main image's SHA to the graphql sidecar. Dev,
QA, PP, load and prod targets may differ; unqueried environments remain unverified.

Use Deployment agent to resolve fleet/cell/cluster. For intent and versions,
inspect the matching inventory override and pipeline artifact inputs; Harness is
for pipeline failures/history, not a required reconfirmation of sufficient live
EKS evidence. APP_ENV/config-path values can come through Vault injection and were
not established by the sampled Pod env projections; do not read Secret values.
