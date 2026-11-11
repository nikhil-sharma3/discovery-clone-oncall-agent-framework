# PComp context source evidence

Reviewed on 2026-11-10. Only the on-call-agent context and integration were changed; the source repositories were read-only. Their existing untracked work was preserved.

The overview is in [pcomp.md](../src/agents/context/pcomp.md). Selected references are in [context/pcomp](../src/agents/context/pcomp/). The PComp agent loads only the overview; CORE and all service agents can retrieve selected topic files through read_pcomp_context, without MCP/network calls or local source checkouts.

| Repository | Reviewed HEAD |
|---|---|
| hs-core-page-compositor | af25a78c211863353ac9d29ac83ccf362a2a39e1 |
| hs-core-widget-binder-query | 45f8464c453e08a70a90188a736ed9de7774217b |
| hs-core-commons | 8f4c4d70f3e2c05eba00abc9d6e2fcacc1802b5d |
| hs-k8s-app-inventory | 6b6b30fea4fdc5e6e30718018aa873bed2c0bc8f |

## Evidence boundaries

- Akamai origin selection for Start/watch is owner-provided topology. Inventory confirms intended fleet workload names and FLEET selectors; it does not prove every live CDN route or deployment.
- Watch workload fleet-watch maps to prod-sgp-fleet-1, and ads workload fleet-ads maps to prod-sgp-fleet-2. Start uses fleet-3 and CVD uses fleet-4. Keep workload names and configuration selectors distinct.
- Lazy spaces, request-level deferred hydration, dynamic widget wrappers and commons dynamic-LS placeholder expansion are different mechanisms. The context preserves the separate code branches.
- The active GetBinder/GetQueryMapper implementation returns HashiCorp-plugin handles. Commons provides process/gRPC transport and context mapping. The README reference to Go plugins is broader/older wording; it must not replace current runtime evidence.
- PComp go.mod at the reviewed revision pins hs-core-commons v0.435.0 and hs-core-compositor-binder-common v0.81.0. Binder domains/core/go.mod uses the nested commons module v0.0.247 and nested binder-common v0.2.173. These are separate version axes from each local repository HEAD. Verify the deployed consumer dependency before making revision-specific claims.
- Query deduplication also exists in PComp; do not infer ownership from the GraphQL term alone. Dynamic-LS resolution examined here is in the commons client, not proof of an LS server implementation.
- No live LD/Statsig flag values, CDN configuration, cluster coverage or installed binder commits were inferred from these sources. EKS is the current-deployment source; Harness is for pipeline failures/history.

## Source entry points

### Request context

- [hs-core-page-compositor/handler/http/routes/v2.go](https://github.com/hotstar/hs-core-page-compositor/blob/af25a78c211863353ac9d29ac83ccf362a2a39e1/handler/http/routes/v2.go)
- [hs-core-page-compositor/handler/http/common/request.go](https://github.com/hotstar/hs-core-page-compositor/blob/af25a78c211863353ac9d29ac83ccf362a2a39e1/handler/http/common/request.go)
- [hs-core-page-compositor/api/v2_impl/get_page.go](https://github.com/hotstar/hs-core-page-compositor/blob/af25a78c211863353ac9d29ac83ccf362a2a39e1/api/v2_impl/get_page.go)

### Composition

- [hs-core-page-compositor/api/v2_impl/builder/build_page.go](https://github.com/hotstar/hs-core-page-compositor/blob/af25a78c211863353ac9d29ac83ccf362a2a39e1/api/v2_impl/builder/build_page.go)
- [hs-core-page-compositor/api/v2_impl/builder/build_space.go](https://github.com/hotstar/hs-core-page-compositor/blob/af25a78c211863353ac9d29ac83ccf362a2a39e1/api/v2_impl/builder/build_space.go)
- [hs-core-page-compositor/api/v2_impl/builder/build_widget.go](https://github.com/hotstar/hs-core-page-compositor/blob/af25a78c211863353ac9d29ac83ccf362a2a39e1/api/v2_impl/builder/build_widget.go)
- [hs-core-page-compositor/api/model/page.go](https://github.com/hotstar/hs-core-page-compositor/blob/af25a78c211863353ac9d29ac83ccf362a2a39e1/api/model/page.go)
- [hs-core-page-compositor/api/model/space.go](https://github.com/hotstar/hs-core-page-compositor/blob/af25a78c211863353ac9d29ac83ccf362a2a39e1/api/model/space.go)
- [hs-core-page-compositor/api/model/widget.go](https://github.com/hotstar/hs-core-page-compositor/blob/af25a78c211863353ac9d29ac83ccf362a2a39e1/api/model/widget.go)

### Lazy spaces

- [hs-core-page-compositor/api/v2_impl/get_space_by_name.go](https://github.com/hotstar/hs-core-page-compositor/blob/af25a78c211863353ac9d29ac83ccf362a2a39e1/api/v2_impl/get_space_by_name.go)
- [hs-core-page-compositor/api/v2_impl/get_space.go](https://github.com/hotstar/hs-core-page-compositor/blob/af25a78c211863353ac9d29ac83ccf362a2a39e1/api/v2_impl/get_space.go)

### Start and actions

- [hs-core-page-compositor/api/v2_impl/fetch_start.go](https://github.com/hotstar/hs-core-page-compositor/blob/af25a78c211863353ac9d29ac83ccf362a2a39e1/api/v2_impl/fetch_start.go)
- [hs-core-page-compositor/api/v2_impl/fetch_page.go](https://github.com/hotstar/hs-core-page-compositor/blob/af25a78c211863353ac9d29ac83ccf362a2a39e1/api/v2_impl/fetch_page.go)
- [hs-core-page-compositor/api/v2_impl/fetch_widget.go](https://github.com/hotstar/hs-core-page-compositor/blob/af25a78c211863353ac9d29ac83ccf362a2a39e1/api/v2_impl/fetch_widget.go)
- [hs-core-page-compositor/sub_controller/handler_impl/init.go](https://github.com/hotstar/hs-core-page-compositor/blob/af25a78c211863353ac9d29ac83ccf362a2a39e1/sub_controller/handler_impl/init.go)
- [hs-core-page-compositor/external/state_machine/sm_impl/client.go](https://github.com/hotstar/hs-core-page-compositor/blob/af25a78c211863353ac9d29ac83ccf362a2a39e1/external/state_machine/sm_impl/client.go)

### Dynamic LS and layout caching

- [hs-core-commons/external/layout_service/init.go](https://github.com/hotstar/hs-core-commons/blob/8f4c4d70f3e2c05eba00abc9d6e2fcacc1802b5d/external/layout_service/init.go)
- [hs-core-commons/external/layout_service/layout_cache/layout_cache_v2.go](https://github.com/hotstar/hs-core-commons/blob/8f4c4d70f3e2c05eba00abc9d6e2fcacc1802b5d/external/layout_service/layout_cache/layout_cache_v2.go)
- [hs-core-commons/external/layout_service/layout_cache/utils/cache_key_util.go](https://github.com/hotstar/hs-core-commons/blob/8f4c4d70f3e2c05eba00abc9d6e2fcacc1802b5d/external/layout_service/layout_cache/utils/cache_key_util.go)
- [hs-core-commons/external/layout_service/dynamic_ls/impl_v1/v1.go](https://github.com/hotstar/hs-core-commons/blob/8f4c4d70f3e2c05eba00abc9d6e2fcacc1802b5d/external/layout_service/dynamic_ls/impl_v1/v1.go)
- [hs-core-commons/external/layout_service/dynamic_ls/impl_v1/util.go](https://github.com/hotstar/hs-core-commons/blob/8f4c4d70f3e2c05eba00abc9d6e2fcacc1802b5d/external/layout_service/dynamic_ls/impl_v1/util.go)
- [hs-core-commons/api/defer_model/defer_execution_context.go](https://github.com/hotstar/hs-core-commons/blob/8f4c4d70f3e2c05eba00abc9d6e2fcacc1802b5d/api/defer_model/defer_execution_context.go)

### Queries and plugin loading

- [hs-core-page-compositor/query_binder/impl_v1/init.go](https://github.com/hotstar/hs-core-page-compositor/blob/af25a78c211863353ac9d29ac83ccf362a2a39e1/query_binder/impl_v1/init.go)
- [hs-core-page-compositor/query_binder/impl_v1/get_binder.go](https://github.com/hotstar/hs-core-page-compositor/blob/af25a78c211863353ac9d29ac83ccf362a2a39e1/query_binder/impl_v1/get_binder.go)
- [hs-core-page-compositor/query_binder/impl_v1/get_query.go](https://github.com/hotstar/hs-core-page-compositor/blob/af25a78c211863353ac9d29ac83ccf362a2a39e1/query_binder/impl_v1/get_query.go)
- [hs-core-page-compositor/query_binder/impl_v1/domain_registry_manager.go](https://github.com/hotstar/hs-core-page-compositor/blob/af25a78c211863353ac9d29ac83ccf362a2a39e1/query_binder/impl_v1/domain_registry_manager.go)
- [hs-core-page-compositor/api/v2_impl/gql_querier/widget_querier.go](https://github.com/hotstar/hs-core-page-compositor/blob/af25a78c211863353ac9d29ac83ccf362a2a39e1/api/v2_impl/gql_querier/widget_querier.go)
- [hs-core-page-compositor/api/v2_impl/gql_resolver/default_resolver.go](https://github.com/hotstar/hs-core-page-compositor/blob/af25a78c211863353ac9d29ac83ccf362a2a39e1/api/v2_impl/gql_resolver/default_resolver.go)
- [hs-core-page-compositor/api/v2_impl/gql_resolver/query_deduper.go](https://github.com/hotstar/hs-core-page-compositor/blob/af25a78c211863353ac9d29ac83ccf362a2a39e1/api/v2_impl/gql_resolver/query_deduper.go)
- [hs-core-page-compositor/api/v2_impl/gql_resolver/part_query_resolver.go](https://github.com/hotstar/hs-core-page-compositor/blob/af25a78c211863353ac9d29ac83ccf362a2a39e1/api/v2_impl/gql_resolver/part_query_resolver.go)

### Plugin contracts and UDF transport

- [hs-core-commons/grpc-plugins/plugins/loader.go](https://github.com/hotstar/hs-core-commons/blob/8f4c4d70f3e2c05eba00abc9d6e2fcacc1802b5d/grpc-plugins/plugins/loader.go)
- [hs-core-commons/grpc-plugins/plugins/maker.go](https://github.com/hotstar/hs-core-commons/blob/8f4c4d70f3e2c05eba00abc9d6e2fcacc1802b5d/grpc-plugins/plugins/maker.go)
- [hs-core-commons/binder/udf/request_context/api.go](https://github.com/hotstar/hs-core-commons/blob/8f4c4d70f3e2c05eba00abc9d6e2fcacc1802b5d/binder/udf/request_context/api.go)
- [hs-core-commons/binder/impl_v1/get_binder.go](https://github.com/hotstar/hs-core-commons/blob/8f4c4d70f3e2c05eba00abc9d6e2fcacc1802b5d/binder/impl_v1/get_binder.go)

### Binder authoring/registration

- [hs-core-widget-binder-query/README.md](https://github.com/hotstar/hs-core-widget-binder-query/blob/45f8464c453e08a70a90188a736ed9de7774217b/README.md)
- [hs-core-widget-binder-query/domain-registry.yaml](https://github.com/hotstar/hs-core-widget-binder-query/blob/45f8464c453e08a70a90188a736ed9de7774217b/domain-registry.yaml)
- [hs-core-widget-binder-query/domains/core/plugins/plugin.go](https://github.com/hotstar/hs-core-widget-binder-query/blob/45f8464c453e08a70a90188a736ed9de7774217b/domains/core/plugins/plugin.go)
- [hs-core-widget-binder-query/domains/core/plugins/TestWidget/TestUDF/query_mapper/mapper.go](https://github.com/hotstar/hs-core-widget-binder-query/blob/45f8464c453e08a70a90188a736ed9de7774217b/domains/core/plugins/TestWidget/TestUDF/query_mapper/mapper.go)
- [hs-core-widget-binder-query/domains/core/plugins/TestBinderExecutorWidgetInstance/TestBinderExecutorWidgetTemplate/binder/binder.go](https://github.com/hotstar/hs-core-widget-binder-query/blob/45f8464c453e08a70a90188a736ed9de7774217b/domains/core/plugins/TestBinderExecutorWidgetInstance/TestBinderExecutorWidgetTemplate/binder/binder.go)
- [hs-core-widget-binder-query/registry/pages_definitions/LandingPage_live_news.yaml](https://github.com/hotstar/hs-core-widget-binder-query/blob/45f8464c453e08a70a90188a736ed9de7774217b/registry/pages_definitions/LandingPage_live_news.yaml)
- [hs-core-widget-binder-query/registry/spaces_definitions/AdaptiveTraySpace_for_you.yaml](https://github.com/hotstar/hs-core-widget-binder-query/blob/45f8464c453e08a70a90188a736ed9de7774217b/registry/spaces_definitions/AdaptiveTraySpace_for_you.yaml)
- [hs-core-widget-binder-query/domains/core/go.mod](https://github.com/hotstar/hs-core-widget-binder-query/blob/45f8464c453e08a70a90188a736ed9de7774217b/domains/core/go.mod)

### Server caching and failures

- [hs-core-page-compositor/api/v2_impl/common/server_cache.go](https://github.com/hotstar/hs-core-page-compositor/blob/af25a78c211863353ac9d29ac83ccf362a2a39e1/api/v2_impl/common/server_cache.go)
- [hs-core-page-compositor/api/v2_impl/common/server_cache/manager.go](https://github.com/hotstar/hs-core-page-compositor/blob/af25a78c211863353ac9d29ac83ccf362a2a39e1/api/v2_impl/common/server_cache/manager.go)
- [hs-core-page-compositor/entity_server_caching/cache_key/generator.go](https://github.com/hotstar/hs-core-page-compositor/blob/af25a78c211863353ac9d29ac83ccf362a2a39e1/entity_server_caching/cache_key/generator.go)
- [hs-core-page-compositor/api/v2_impl/builder/build_space_error.go](https://github.com/hotstar/hs-core-page-compositor/blob/af25a78c211863353ac9d29ac83ccf362a2a39e1/api/v2_impl/builder/build_space_error.go)
- [hs-core-page-compositor/api/v2_impl/builder/build_page_error.go](https://github.com/hotstar/hs-core-page-compositor/blob/af25a78c211863353ac9d29ac83ccf362a2a39e1/api/v2_impl/builder/build_page_error.go)
- [hs-core-page-compositor/api/v2_impl/builder/build_widget_error.go](https://github.com/hotstar/hs-core-page-compositor/blob/af25a78c211863353ac9d29ac83ccf362a2a39e1/api/v2_impl/builder/build_widget_error.go)
- [hs-core-page-compositor/common/widget_failure_handler/error_handler.go](https://github.com/hotstar/hs-core-page-compositor/blob/af25a78c211863353ac9d29ac83ccf362a2a39e1/common/widget_failure_handler/error_handler.go)
- [hs-core-page-compositor/handler/http/routes/response.go](https://github.com/hotstar/hs-core-page-compositor/blob/af25a78c211863353ac9d29ac83ccf362a2a39e1/handler/http/routes/response.go)
- [hs-core-page-compositor/handler/http/routes/loadshedder.go](https://github.com/hotstar/hs-core-page-compositor/blob/af25a78c211863353ac9d29ac83ccf362a2a39e1/handler/http/routes/loadshedder.go)

### Fleet/config

- [hs-core-page-compositor/config/config.go](https://github.com/hotstar/hs-core-page-compositor/blob/af25a78c211863353ac9d29ac83ccf362a2a39e1/config/config.go)
- [hs-core-page-compositor/server/server.go](https://github.com/hotstar/hs-core-page-compositor/blob/af25a78c211863353ac9d29ac83ccf362a2a39e1/server/server.go)
- [hs-core-page-compositor/__resources/app_configs/prod-sgp-fleet-1.json](https://github.com/hotstar/hs-core-page-compositor/blob/af25a78c211863353ac9d29ac83ccf362a2a39e1/__resources/app_configs/prod-sgp-fleet-1.json)
- [hs-core-page-compositor/__resources/app_configs/prod-sgp-fleet-2.json](https://github.com/hotstar/hs-core-page-compositor/blob/af25a78c211863353ac9d29ac83ccf362a2a39e1/__resources/app_configs/prod-sgp-fleet-2.json)
- [hs-core-page-compositor/__resources/app_configs/prod-sgp-fleet-3.json](https://github.com/hotstar/hs-core-page-compositor/blob/af25a78c211863353ac9d29ac83ccf362a2a39e1/__resources/app_configs/prod-sgp-fleet-3.json)
- [hs-core-page-compositor/__resources/app_configs/prod-sgp-fleet-4.json](https://github.com/hotstar/hs-core-page-compositor/blob/af25a78c211863353ac9d29ac83ccf362a2a39e1/__resources/app_configs/prod-sgp-fleet-4.json)
- [hs-core-page-compositor/go.mod](https://github.com/hotstar/hs-core-page-compositor/blob/af25a78c211863353ac9d29ac83ccf362a2a39e1/go.mod)

### Fleet inventory

- [hs-k8s-app-inventory/hs-core/page-compositor-gql/manifest.yaml](https://github.com/hotstar/hs-k8s-app-inventory/blob/6b6b30fea4fdc5e6e30718018aa873bed2c0bc8f/hs-core/page-compositor-gql/manifest.yaml)
- [hs-k8s-app-inventory/hs-core/page-compositor-gql/overrides/sgp.yaml](https://github.com/hotstar/hs-k8s-app-inventory/blob/6b6b30fea4fdc5e6e30718018aa873bed2c0bc8f/hs-core/page-compositor-gql/overrides/sgp.yaml)
- [hs-k8s-app-inventory/hs-core/page-compositor-gql/overrides/fleet3-sgp.yaml](https://github.com/hotstar/hs-k8s-app-inventory/blob/6b6b30fea4fdc5e6e30718018aa873bed2c0bc8f/hs-core/page-compositor-gql/overrides/fleet3-sgp.yaml)
- [hs-k8s-app-inventory/hs-core/page-compositor-gql/overrides/fleet-watch-sgp.yaml](https://github.com/hotstar/hs-k8s-app-inventory/blob/6b6b30fea4fdc5e6e30718018aa873bed2c0bc8f/hs-core/page-compositor-gql/overrides/fleet-watch-sgp.yaml)
- [hs-k8s-app-inventory/hs-core/page-compositor-gql/overrides/fleet-ads-sgp.yaml](https://github.com/hotstar/hs-k8s-app-inventory/blob/6b6b30fea4fdc5e6e30718018aa873bed2c0bc8f/hs-core/page-compositor-gql/overrides/fleet-ads-sgp.yaml)
- [hs-k8s-app-inventory/hs-core/page-compositor-gql/overrides/fleet-4-sgp.yaml](https://github.com/hotstar/hs-k8s-app-inventory/blob/6b6b30fea4fdc5e6e30718018aa873bed2c0bc8f/hs-core/page-compositor-gql/overrides/fleet-4-sgp.yaml)

## Live EKS fleet-placement verification (2026-11-10)

Two read-only filter_resources calls enumerated Deployments in namespace hs-core
in hs-eks-prod2-api-apse1 and hs-eks-prod-api-apse1, using aws_region
ap-southeast-1. Both responses reported fetch_complete=true and no truncated output.

| Cluster | Matched base names | Cell variants |
|---|---|---|
| hs-eks-prod2-api-apse1 | page-compositor-gql-fleet-watch; page-compositor-gql-fleet-ads; page-compositor-gql-fleet-4 | Each also has -cell-0 and -cell-x (9 matches total) |
| hs-eks-prod-api-apse1 | page-compositor-gql; page-compositor-gql-fleet-3 | Each also has -cell-0 and -cell-x (6 matches total) |

All 15 matched Deployments had ready replicas equal to desired replicas in this
snapshot. These are Deployment status observations, not a separate per-pod health
check. Runtime FLEET values were not established by these projections; configuration
selectors remain sourced from the reviewed inventory/config files.

Owner clarified canonical fleet names: watch=fleet 1, ads=fleet 2, start=fleet 3,
CVD=fleet 4, plus default. Prod3/prod is the owner's alias for
hs-eks-prod-api-apse1. Live workload names retain fleet-watch/fleet-ads suffixes.
Akamai origin-selection rules were not inspected by EKS.
