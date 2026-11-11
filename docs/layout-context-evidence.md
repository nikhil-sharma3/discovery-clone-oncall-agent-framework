# Layout context source evidence

Reviewed 2026-11-10. Source repositories were read-only. The Layout overview is [layout_service.md](../src/agents/context/layout_service.md); selected references are in [context/layout](../src/agents/context/layout/). Only Layout loads the overview. CORE/other service agents retrieve selected references without network calls.

| Repository | Reviewed revision |
|---|---|
| hs-core-layout-service | 1006bce01e3c47ee2a10d692f2de21ea552cfef3 |
| retool-applications | 33a7fff407046770f7593bc8e4ac94618451df31 |
| hs-core-commons | 8f4c4d70f3e2c05eba00abc9d6e2fcacc1802b5d |
| hs-k8s-app-inventory | 6b6b30fea4fdc5e6e30718018aa873bed2c0bc8f |
| hs-core-layout-service-nginx | 42ed4c216fdc5955dc4d3a38f677c11c2eb70827 |

## Confirmed boundaries and corrections

- Owner clarified that the active HoPP is the Formerly Content Ops Dashboard export, alongside the older Page Layout Dashboard. HoPP 2.0 is present in source but is not assumed active.
- Retool REST query IDs/paths/resources were inspected, not live UI state. Both LS REST resource definitions use the same exposed dashboard-URL placeholder; resource names alone cannot identify API/datastore generation. No resource credentials were copied into context.
- Current HoPP export contains a publish route without the versions segment; the new lifecycle controller uses /v2/:entity/versions/:version_name/publish. This is source/export drift requiring deployed-version correlation, not proof of a current live outage.
- LS main.go wires serving LayoutService to legacy services. Conditional Postgres initialization adds the newer dashboard/WLR services; merely enabling Postgres does not replace serving reads. The existing /v2 serving API must not be confused with revamp dashboard /v2 routes.
- Checked-in Postgres enablement is true in the inspected local/dev/QA/PP files and false in prod/prod-mena. This is source configuration, not a live rollout receipt. The README blanket DB prerequisite is qualified by the current conditional initialization.
- PRR priority comes from config, and inspected configs include partner_type: page_state -> filters -> platform -> partner_type -> cohort_id -> degradation_state. The older wiki summary omitted this dimension; source wins.
- Nginx prod template sets 200/400/404 cache validity, separate read/write bypass, locking, background update and stale serving. Its local health endpoint does not probe LS/DB. Mounted environment configuration is authoritative for a live instance.
- Commons layout memory caches are in the consumer process; Nginx cache, LS metadata caches and PComp entity/query caches are separate. Draft/read-bypass/proto/WTI-cache branches were traced independently.
- No live DB identities, automatic cross-DB replication, complete revamp rollout or current Retool permissions were inferred. No portal mutation, database migration, cache flush or original-repository edit was performed.

## Source entry points

### Serving and persistence

- [hs-core-layout-service/main.go](https://github.com/hotstar/hs-core-layout-service/blob/1006bce01e3c47ee2a10d692f2de21ea552cfef3/main.go)
- [hs-core-layout-service/server/http/controller/controller.go](https://github.com/hotstar/hs-core-layout-service/blob/1006bce01e3c47ee2a10d692f2de21ea552cfef3/server/http/controller/controller.go)
- [hs-core-layout-service/server/common/service.go](https://github.com/hotstar/hs-core-layout-service/blob/1006bce01e3c47ee2a10d692f2de21ea552cfef3/server/common/service.go)
- [hs-core-layout-service/service_factory/service_factory.go](https://github.com/hotstar/hs-core-layout-service/blob/1006bce01e3c47ee2a10d692f2de21ea552cfef3/service_factory/service_factory.go)
- [hs-core-layout-service/service_factory/services/page_resolver_service.go](https://github.com/hotstar/hs-core-layout-service/blob/1006bce01e3c47ee2a10d692f2de21ea552cfef3/service_factory/services/page_resolver_service.go)
- [hs-core-layout-service/service_factory/services/page_resolution_rule_service.go](https://github.com/hotstar/hs-core-layout-service/blob/1006bce01e3c47ee2a10d692f2de21ea552cfef3/service_factory/services/page_resolution_rule_service.go)
- [hs-core-layout-service/service_factory/services/page_service.go](https://github.com/hotstar/hs-core-layout-service/blob/1006bce01e3c47ee2a10d692f2de21ea552cfef3/service_factory/services/page_service.go)
- [hs-core-layout-service/service_factory/services/space_service.go](https://github.com/hotstar/hs-core-layout-service/blob/1006bce01e3c47ee2a10d692f2de21ea552cfef3/service_factory/services/space_service.go)
- [hs-core-layout-service/service_factory/services/widget_service.go](https://github.com/hotstar/hs-core-layout-service/blob/1006bce01e3c47ee2a10d692f2de21ea552cfef3/service_factory/services/widget_service.go)
- [hs-core-layout-service/service_factory/services/template_computation_service.go](https://github.com/hotstar/hs-core-layout-service/blob/1006bce01e3c47ee2a10d692f2de21ea552cfef3/service_factory/services/template_computation_service.go)
- [hs-core-layout-service/database/database.go](https://github.com/hotstar/hs-core-layout-service/blob/1006bce01e3c47ee2a10d692f2de21ea552cfef3/database/database.go)
- [hs-core-layout-service/datafactory/sqlc_model/database.go](https://github.com/hotstar/hs-core-layout-service/blob/1006bce01e3c47ee2a10d692f2de21ea552cfef3/datafactory/sqlc_model/database.go)
- [hs-core-layout-service/datafactory/sqlc_model/sqlc/sql_queries/page_resolution_rule.sql](https://github.com/hotstar/hs-core-layout-service/blob/1006bce01e3c47ee2a10d692f2de21ea552cfef3/datafactory/sqlc_model/sqlc/sql_queries/page_resolution_rule.sql)
- [hs-core-layout-service/datafactory/sqlc_model/sqlc/sql_queries/widget_template_computation.sql](https://github.com/hotstar/hs-core-layout-service/blob/1006bce01e3c47ee2a10d692f2de21ea552cfef3/datafactory/sqlc_model/sqlc/sql_queries/widget_template_computation.sql)
- [hs-core-layout-service/config/config.go](https://github.com/hotstar/hs-core-layout-service/blob/1006bce01e3c47ee2a10d692f2de21ea552cfef3/config/config.go)
- [hs-core-layout-service/config/prod.json](https://github.com/hotstar/hs-core-layout-service/blob/1006bce01e3c47ee2a10d692f2de21ea552cfef3/config/prod.json)
- [hs-core-layout-service/config/prod-mena.json](https://github.com/hotstar/hs-core-layout-service/blob/1006bce01e3c47ee2a10d692f2de21ea552cfef3/config/prod-mena.json)
- [hs-core-layout-service/config/pp.json](https://github.com/hotstar/hs-core-layout-service/blob/1006bce01e3c47ee2a10d692f2de21ea552cfef3/config/pp.json)

### Revamp

- [hs-core-layout-service/v2/database/init.go](https://github.com/hotstar/hs-core-layout-service/blob/1006bce01e3c47ee2a10d692f2de21ea552cfef3/v2/database/init.go)
- [hs-core-layout-service/v2/database/config.go](https://github.com/hotstar/hs-core-layout-service/blob/1006bce01e3c47ee2a10d692f2de21ea552cfef3/v2/database/config.go)
- [hs-core-layout-service/v2/database/pool.go](https://github.com/hotstar/hs-core-layout-service/blob/1006bce01e3c47ee2a10d692f2de21ea552cfef3/v2/database/pool.go)
- [hs-core-layout-service/v2/database/transaction.go](https://github.com/hotstar/hs-core-layout-service/blob/1006bce01e3c47ee2a10d692f2de21ea552cfef3/v2/database/transaction.go)
- [hs-core-layout-service/v2/sqlc/sqlc.yaml](https://github.com/hotstar/hs-core-layout-service/blob/1006bce01e3c47ee2a10d692f2de21ea552cfef3/v2/sqlc/sqlc.yaml)
- [hs-core-layout-service/v2/entity/enums.go](https://github.com/hotstar/hs-core-layout-service/blob/1006bce01e3c47ee2a10d692f2de21ea552cfef3/v2/entity/enums.go)
- [hs-core-layout-service/v2/dashboard/servicefactory/service_factory.go](https://github.com/hotstar/hs-core-layout-service/blob/1006bce01e3c47ee2a10d692f2de21ea552cfef3/v2/dashboard/servicefactory/service_factory.go)
- [hs-core-layout-service/v2/dashboard/lifecycle/controller.go](https://github.com/hotstar/hs-core-layout-service/blob/1006bce01e3c47ee2a10d692f2de21ea552cfef3/v2/dashboard/lifecycle/controller.go)
- [hs-core-layout-service/v2/dashboard/lifecycle/service.go](https://github.com/hotstar/hs-core-layout-service/blob/1006bce01e3c47ee2a10d692f2de21ea552cfef3/v2/dashboard/lifecycle/service.go)
- [hs-core-layout-service/v2/dashboard/lifecycle/entity_handler.go](https://github.com/hotstar/hs-core-layout-service/blob/1006bce01e3c47ee2a10d692f2de21ea552cfef3/v2/dashboard/lifecycle/entity_handler.go)
- [hs-core-layout-service/v2/dashboard/lifecycle/review_policy.go](https://github.com/hotstar/hs-core-layout-service/blob/1006bce01e3c47ee2a10d692f2de21ea552cfef3/v2/dashboard/lifecycle/review_policy.go)
- [hs-core-layout-service/v2/dashboard/page/dto.go](https://github.com/hotstar/hs-core-layout-service/blob/1006bce01e3c47ee2a10d692f2de21ea552cfef3/v2/dashboard/page/dto.go)
- [hs-core-layout-service/v2/dashboard/page/lifecycle_handler.go](https://github.com/hotstar/hs-core-layout-service/blob/1006bce01e3c47ee2a10d692f2de21ea552cfef3/v2/dashboard/page/lifecycle_handler.go)
- [hs-core-layout-service/v2/dashboard/targeting/rules.go](https://github.com/hotstar/hs-core-layout-service/blob/1006bce01e3c47ee2a10d692f2de21ea552cfef3/v2/dashboard/targeting/rules.go)
- [hs-core-layout-service/v2/dashboard/pagetargeting/controller.go](https://github.com/hotstar/hs-core-layout-service/blob/1006bce01e3c47ee2a10d692f2de21ea552cfef3/v2/dashboard/pagetargeting/controller.go)
- [hs-core-layout-service/v2/dashboard/space/dto.go](https://github.com/hotstar/hs-core-layout-service/blob/1006bce01e3c47ee2a10d692f2de21ea552cfef3/v2/dashboard/space/dto.go)
- [hs-core-layout-service/v2/dashboard/widget/dto.go](https://github.com/hotstar/hs-core-layout-service/blob/1006bce01e3c47ee2a10d692f2de21ea552cfef3/v2/dashboard/widget/dto.go)
- [hs-core-layout-service/WLR/http/controller/controller.go](https://github.com/hotstar/hs-core-layout-service/blob/1006bce01e3c47ee2a10d692f2de21ea552cfef3/WLR/http/controller/controller.go)
- [hs-core-layout-service/WLR/v2/http/controller/controller.go](https://github.com/hotstar/hs-core-layout-service/blob/1006bce01e3c47ee2a10d692f2de21ea552cfef3/WLR/v2/http/controller/controller.go)
- [hs-core-layout-service/rbac/middleware.go](https://github.com/hotstar/hs-core-layout-service/blob/1006bce01e3c47ee2a10d692f2de21ea552cfef3/rbac/middleware.go)
- [hs-core-layout-service/utils/common.go](https://github.com/hotstar/hs-core-layout-service/blob/1006bce01e3c47ee2a10d692f2de21ea552cfef3/utils/common.go)

### Portals and resources

- [retool-applications/README.md](https://github.com/hotstar/retool-applications/blob/33a7fff407046770f7593bc8e4ac94618451df31/README.md)
- [retool-applications/apps/hs-core/Page Layout Dashboard/functions.rsx](https://github.com/hotstar/retool-applications/blob/33a7fff407046770f7593bc8e4ac94618451df31/apps/hs-core/Page%20Layout%20Dashboard/functions.rsx)
- [retool-applications/apps/hs-core/Page Layout Dashboard/lib/SetDraftName.js](https://github.com/hotstar/retool-applications/blob/33a7fff407046770f7593bc8e4ac94618451df31/apps/hs-core/Page%20Layout%20Dashboard/lib/SetDraftName.js)
- [retool-applications/apps/hs-core/Hotstar Page Portal (HoPP) (Formerly Content Ops Dashboard)/functions.rsx](https://github.com/hotstar/retool-applications/blob/33a7fff407046770f7593bc8e4ac94618451df31/apps/hs-core/Hotstar%20Page%20Portal%20%28HoPP%29%20%28Formerly%20Content%20Ops%20Dashboard%29/functions.rsx)
- [retool-applications/apps/hs-core/Hotstar Page Portal (HoPP) (Formerly Content Ops Dashboard)/lib/LayoutPreviewButtonClick.js](https://github.com/hotstar/retool-applications/blob/33a7fff407046770f7593bc8e4ac94618451df31/apps/hs-core/Hotstar%20Page%20Portal%20%28HoPP%29%20%28Formerly%20Content%20Ops%20Dashboard%29/lib/LayoutPreviewButtonClick.js)
- [retool-applications/apps/hs-core/Hotstar Page Portal (HoPP) (Formerly Content Ops Dashboard)/lib/SetBoostingSchedules.js](https://github.com/hotstar/retool-applications/blob/33a7fff407046770f7593bc8e4ac94618451df31/apps/hs-core/Hotstar%20Page%20Portal%20%28HoPP%29%20%28Formerly%20Content%20Ops%20Dashboard%29/lib/SetBoostingSchedules.js)
- [retool-applications/apps/hs-core/Hotstar Page Portal (HoPP) 2.0/functions.rsx](https://github.com/hotstar/retool-applications/blob/33a7fff407046770f7593bc8e4ac94618451df31/apps/hs-core/Hotstar%20Page%20Portal%20%28HoPP%29%202.0/functions.rsx)
- [retool-applications/resources/hs-core-protected/Layout Service Dashboard/resource.json](https://github.com/hotstar/retool-applications/blob/33a7fff407046770f7593bc8e4ac94618451df31/resources/hs-core-protected/Layout%20Service%20Dashboard/resource.json)
- [retool-applications/resources/hs-core-protected/LS 2.0 Rest API/resource.json](https://github.com/hotstar/retool-applications/blob/33a7fff407046770f7593bc8e4ac94618451df31/resources/hs-core-protected/LS%202.0%20Rest%20API/resource.json)
- [retool-applications/resources/hs-core-protected/Page Compositor/resource.json](https://github.com/hotstar/retool-applications/blob/33a7fff407046770f7593bc8e4ac94618451df31/resources/hs-core-protected/Page%20Compositor/resource.json)

### Consumer client/cache

- [hs-core-commons/external/layout_service/init.go](https://github.com/hotstar/hs-core-commons/blob/8f4c4d70f3e2c05eba00abc9d6e2fcacc1802b5d/external/layout_service/init.go)
- [hs-core-commons/external/layout_service/common/common.go](https://github.com/hotstar/hs-core-commons/blob/8f4c4d70f3e2c05eba00abc9d6e2fcacc1802b5d/external/layout_service/common/common.go)
- [hs-core-commons/external/layout_service/common/consts/consts.go](https://github.com/hotstar/hs-core-commons/blob/8f4c4d70f3e2c05eba00abc9d6e2fcacc1802b5d/external/layout_service/common/consts/consts.go)
- [hs-core-commons/external/layout_service/layout_cache/common.go](https://github.com/hotstar/hs-core-commons/blob/8f4c4d70f3e2c05eba00abc9d6e2fcacc1802b5d/external/layout_service/layout_cache/common.go)
- [hs-core-commons/external/layout_service/layout_cache/layout_cache_v2.go](https://github.com/hotstar/hs-core-commons/blob/8f4c4d70f3e2c05eba00abc9d6e2fcacc1802b5d/external/layout_service/layout_cache/layout_cache_v2.go)
- [hs-core-commons/external/layout_service/layout_cache/utils/cache_key_util.go](https://github.com/hotstar/hs-core-commons/blob/8f4c4d70f3e2c05eba00abc9d6e2fcacc1802b5d/external/layout_service/layout_cache/utils/cache_key_util.go)
- [hs-core-commons/external/layout_service/layout_http/get_page.go](https://github.com/hotstar/hs-core-commons/blob/8f4c4d70f3e2c05eba00abc9d6e2fcacc1802b5d/external/layout_service/layout_http/get_page.go)
- [hs-core-commons/external/layout_service/layout_http/layout_http.go](https://github.com/hotstar/hs-core-commons/blob/8f4c4d70f3e2c05eba00abc9d6e2fcacc1802b5d/external/layout_service/layout_http/layout_http.go)
- [hs-core-commons/external/layout_service/dynamic_ls/impl_v1/v1.go](https://github.com/hotstar/hs-core-commons/blob/8f4c4d70f3e2c05eba00abc9d6e2fcacc1802b5d/external/layout_service/dynamic_ls/impl_v1/v1.go)

### Inventory locators

- [hs-k8s-app-inventory/hs-core/layout-service/manifest.yaml](https://github.com/hotstar/hs-k8s-app-inventory/blob/6b6b30fea4fdc5e6e30718018aa873bed2c0bc8f/hs-core/layout-service/manifest.yaml)
- [hs-k8s-app-inventory/hs-core/layout-service/overrides/sgp.yaml](https://github.com/hotstar/hs-k8s-app-inventory/blob/6b6b30fea4fdc5e6e30718018aa873bed2c0bc8f/hs-core/layout-service/overrides/sgp.yaml)
- [hs-k8s-app-inventory/hs-core/layout-service-nginx/manifest.yaml](https://github.com/hotstar/hs-k8s-app-inventory/blob/6b6b30fea4fdc5e6e30718018aa873bed2c0bc8f/hs-core/layout-service-nginx/manifest.yaml)
- [hs-k8s-app-inventory/hs-core/layout-service-nginx/overrides/sgp.yaml](https://github.com/hotstar/hs-k8s-app-inventory/blob/6b6b30fea4fdc5e6e30718018aa873bed2c0bc8f/hs-core/layout-service-nginx/overrides/sgp.yaml)

### Nginx (GitHub read)

- [hs-core-layout-service-nginx/README.md](https://github.com/hotstar/hs-core-layout-service-nginx/blob/42ed4c216fdc5955dc4d3a38f677c11c2eb70827/README.md)
- [hs-core-layout-service-nginx/Dockerfile](https://github.com/hotstar/hs-core-layout-service-nginx/blob/42ed4c216fdc5955dc4d3a38f677c11c2eb70827/Dockerfile)
- [hs-core-layout-service-nginx/nginx/prod/nginx.conf](https://github.com/hotstar/hs-core-layout-service-nginx/blob/42ed4c216fdc5955dc4d3a38f677c11c2eb70827/nginx/prod/nginx.conf)
- [hs-core-layout-service-nginx/nginx/prod/templates/layout_service_nginx.conf.template](https://github.com/hotstar/hs-core-layout-service-nginx/blob/42ed4c216fdc5955dc4d3a38f677c11c2eb70827/nginx/prod/templates/layout_service_nginx.conf.template)
- [hs-core-layout-service-nginx/nginx/scripts/01-load-nginx-configs.sh](https://github.com/hotstar/hs-core-layout-service-nginx/blob/42ed4c216fdc5955dc4d3a38f677c11c2eb70827/nginx/scripts/01-load-nginx-configs.sh)

## Current Retool remote cross-check

GitHub HEAD 0212c9485f871cafd6848440f382ae81c4dcfdad was checked after discovering
the local Retool checkout was at 33a7fff407046770f7593bc8e4ac94618451df31.
Page Layout Dashboard functions and all three reviewed REST resource definitions
had identical blob hashes. Active HoPP and HoPP 2.0 functions differed, so their
query bindings were inspected at the newer remote revision. Current HoPP still
uses publish/transition paths without the versions segment; HoPP 2.0 uses the
new lifecycle paths. This corroborates the version boundary without asserting
which source revision is installed in the live Retool application.

- [apps/hs-core/Page Layout Dashboard/functions.rsx](https://github.com/hotstar/retool-applications/blob/0212c9485f871cafd6848440f382ae81c4dcfdad/apps/hs-core/Page%20Layout%20Dashboard/functions.rsx) — blob bcf91b1c37e2694ceae4498b1eaa575d93059989; same as local.
- [apps/hs-core/Hotstar Page Portal (HoPP) (Formerly Content Ops Dashboard)/functions.rsx](https://github.com/hotstar/retool-applications/blob/0212c9485f871cafd6848440f382ae81c4dcfdad/apps/hs-core/Hotstar%20Page%20Portal%20(HoPP)%20(Formerly%20Content%20Ops%20Dashboard)/functions.rsx) — blob e56193843817a5c4b3475049d4235789908db600; remote query bindings re-inspected.
- [apps/hs-core/Hotstar Page Portal (HoPP) 2.0/functions.rsx](https://github.com/hotstar/retool-applications/blob/0212c9485f871cafd6848440f382ae81c4dcfdad/apps/hs-core/Hotstar%20Page%20Portal%20(HoPP)%202.0/functions.rsx) — blob 6981224ece0b8439029f13e9e3a7cc8ba86df183; remote query bindings re-inspected.
- [resources/hs-core-protected/Layout Service Dashboard/resource.json](https://github.com/hotstar/retool-applications/blob/0212c9485f871cafd6848440f382ae81c4dcfdad/resources/hs-core-protected/Layout%20Service%20Dashboard/resource.json) — blob 2665a5da6d1cbbef7cf37d18a8b272ab67f8094b; same as local.
- [resources/hs-core-protected/LS 2.0 Rest API/resource.json](https://github.com/hotstar/retool-applications/blob/0212c9485f871cafd6848440f382ae81c4dcfdad/resources/hs-core-protected/LS%202.0%20Rest%20API/resource.json) — blob b50239ea89bcd140bc67ff80cb2b2f29ff0685f9; same as local.
- [resources/hs-core-protected/Page Compositor/resource.json](https://github.com/hotstar/retool-applications/blob/0212c9485f871cafd6848440f382ae81c4dcfdad/resources/hs-core-protected/Page%20Compositor/resource.json) — blob 1bdeaaaa554684fd30f0d05375f64b7064429ef7; same as local.
