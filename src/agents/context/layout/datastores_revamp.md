Persistence coexistence and LS revamp

LS reviewed HEAD: 1006bce01e3c47ee2a10d692f2de21ea552cfef3. Sources: main.go;
database/{database,dbConfig}.go; datafactory/sqlc_model/database.go; sqlc.yaml;
v2/database/{init,config,pool,transaction}.go; v2/sqlc/sqlc.yaml;
v2/dashboard/servicefactory/service_factory.go; database/migrations/.

At this revision main initializes MySQL writer/reader connections, legacy SQLC
transactions and the legacy service factory. Legacy layout serving is constructed
from those services. The datastore routes reads/writes to reader/writer queries,
with transaction/session routing taking precedence. Replication/read routing can
matter when a write is visible in a portal but not yet in a serving read.

Postgres initialization is separate and returns no resources when
postgres_config.enabled is false. buildV2Services then skips the newer services.
When initialized, its pgx pools, transaction manager and SQLC stores back v2
dashboard/lifecycle/targeting/WTI services appended to dashboard and WLR servers.
That wiring does not itself replace legacy PComp-facing layout serving.

Reviewed checked-in configs enable Postgres in local/dev/QA/PP and disable it in
prod/prod-mena. These are revision-scoped defaults, not live environment claims;
deployment overrides or later revisions can differ. The README's broad statement
that both DBs are always required must be read with the conditional initialization
in main.go/v2/database/init.go. Prefer the code and effective configuration.

Legacy SQLC is MySQL-oriented under datafactory/sqlc_model/; revamp SQLC uses
Postgres/pgx under v2/sqlc/ and v2/database/pgdb/. PostgreSQL migrations have their
own schema path. Do not apply one engine's schema/table assumptions or migration
version to the other. Likewise, legacy page state and revamp lifecycle state are
not interchangeable columns merely because both contain a live/draft concept.

For each investigation resolve deployed image/commit -> enabled surface -> exact
controller/factory -> datastore/transaction -> configured reader/writer and schema
migration. Keep physical DB names, endpoints and future cutover plans out of the
base prompt; identify them only from relevant current evidence without exposing
credentials. Do not infer dual writes or cross-DB synchronization from two pools
being present; establish any migration/bridge path explicitly in deployed code.
