Use canonical repository IDs: PComp=hs-core-page-compositor, binders=hs-core-widget-binder-query, GQL Router=hs-core-rust-gql-gateway, Layout=hs-core-layout-service. Do not guess repository aliases or discover these already-known names through infra repositories.
For PromQL, consult the matching kube-grafana panel. Application metrics may use datacenter (sgp/eu); Kubernetes resource metrics often use source_cluster and namespace (auth/hs-core).
For LaunchDarkly, use the project mapped to the service. The similarly named seceng-iauth-prod is outside this team's approved projects.
