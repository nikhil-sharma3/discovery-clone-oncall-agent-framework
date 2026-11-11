Hive artifact and loaded-schema lifecycle

Use read_hive_schema(environment, query, start_line, max_lines). Environments are
prod-sgp, prod-mena, dev, qa, pp and load; translate preprod to pp for this tool.
An empty query gives a bounded subgraph overview. Search a literal field/type/DDS
name, then read the necessary line range. The full SDL stays outside the prompt.
The tool returns URL, fetch timestamp and content hash; process cache TTL is five
minutes. It downloads an artifact with GET and never executes GraphQL operations.

The on-call agent uses one token per environment, HIVE_CDN_<ENV>, and URL in
HIVE_CDN_<ENV>_URL. The router itself instead consumes HIVE_CDN_URL and
HIVE_CDN_TOKEN. Do not confuse caller integration settings with workload env vars.
Tokens are not tool parameters and should never be fetched from Kubernetes Secret
objects or pasted in evidence. Missing/denied access must be reported directly.

Router boot.sh invokes boot-download-supergraph.sh before starting Router. The
boot download tries Hive; on failure it attempts the APP_ENV-specific S3 fallback
gql-supergraph-fallback-bucket-$APP_ENV/supergraph.graphql. A healthy boot may thus
use an older fallback schema. Docker launches --hot-reload --supergraph
./supergraph.graphql. supervisord.conf runs fetch-supergraph.sh, which polls CDN,
retries failures and updates the local file only on successful changed downloads.
Read-only bind-mounted files can skip the poller. Verify the deployed script and
observed load state; a fresh CDN artifact alone proves neither adoption nor failure.

SDL join__Graph/@join__graph describes baseline DDS endpoints; field/type
@join__field/@join__type connects schema ownership. Header-based fleet routing can
change the actual outbound URI, so compare schema with router config/request
context when endpoint selection is the issue.
