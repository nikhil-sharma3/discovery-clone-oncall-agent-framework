Binders, queries and plugin lifecycle

PComp source: query_binder/impl_v1/{init,get_binder,get_query,load_binder,
domain_registry_manager}.go; api/v2_impl/gql_querier/; gql_resolver/;
api/v2_impl/common/common.go. Binder repo: registry/, domain-registry.yaml,
domains/<domain>/plugins/plugin.go and <WTI>/<template>/{binder,query_mapper,query}/.
Commons: grpc-plugins/plugins/, grpc-plugins/mapping/, binder/udf/.

Registry entries route page/space/widget binder paths to domain teams. Plugin
registration exports binder and query-mapper IDs. WTI/template keys, registry
path mappings and the actually loaded plugin must agree; a source file existing
on master does not establish that a running fleet loaded it. Verify registration,
manifest/domain commit, download/load status and exact plugin ID before blaming
domain data. The reviewed runtime GetBinder/GetQueryMapper path uses HashiCorp
plugin handles; the README's broad Go-plugin wording is not evidence that current
execution occurs solely inside the PComp Go process.

Commons starts/communicates with domain plugin processes over gRPC and converts
BinderInput, query-mapper inputs, context fields and outputs. UDFs provide request,
Passport/limited Passport, config/AB, localization, navigation, metrics and other
shared facilities. A field in PComp context must survive transport/mapping before
a plugin can use it. BinderExecutor can invoke child binding; inspect child
registration and context rather than assuming one top-level widget equals one
binder execution.

Query files define GraphQL operations; query mappers generate variables from
widget/request/context data. PComp's resolver executes selected work and maps data
back to widgets. It contains its own deduplication: APQ query hash, variable and
operation equality, query-cache keys and cacheability partitioning matter. This
is separate from Rust Router's deduplication. A no-query widget can still bind
domain/context data. Part queries have separate query/mapper paths and merge logic;
inspect requested parts, merge errors and response metadata.

Plugin versions are per domain and can differ from the PComp container commit.
Cell-based registry/manifest loading and reload/version mechanisms are present;
verify active configuration and observed loaded commits before asserting which
mechanism is enabled. Pin dependency versions from the deployed consumer go.mod;
the checked-out commons HEAD is orientation, not proof of the deployed library.
