Operation construction and ownership

Start with hs-core-widget-binder-query domains/<domain>/plugins/<WTI>/<template>/:
query/query.gql declares an operation; query_mapper/mapper.go builds its variables;
binder/ turns returned data into the widget response. Registry/plugin selection
and the loaded per-domain commit matter. Example source: domains/foundations/
plugins/PlayerInfoWidgetInstance/SportsPlayerInfoWidget/{query/query.gql,
query_mapper/mapper.go}. This illustrates structure, not a special debug rule.

PComp query_binder/impl_v1/ resolves registered query/mappers. api/v2_impl/
gql_querier/ and gql_resolver/ select/group work, apply APQ/dedup/cache decisions,
execute GraphQL and map data back to widgets. read_pcomp_context binders_queries
and caching describe that caller layer. A missing per-widget request can be parent
result reuse, query selection, deduplication or caching rather than a router issue.

The supergraph's join directives associate fields/types with subgraphs; Router
creates a query plan and calls those DDS services. A field may be satisfied from
one subgraph or require multiple entity fetches. Identify the exact operation,
variables and relevant schema revision before blaming one downstream. The
widget's domain name, GraphQL type name and DDS subgraph name need not be equal.

Distinguish parse/validation/schema mismatch, query planning, DDS transport/timeout,
GraphQL application errors and PComp binding errors. An HTTP 200 can contain a
GraphQL errors array and partial data. A downstream-domain failure may require
that team's change; explain the failing boundary using evidence without scanning
the entire downstream implementation unnecessarily.
