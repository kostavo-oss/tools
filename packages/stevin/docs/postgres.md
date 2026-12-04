# Postgres and Lakebase

The same specs, planned and applied against a Postgres database: a Lakebase
instance, or any other Postgres. One spec can describe a table on both sides,
and a data contract can shape both.

```sh
uv tool install --prerelease allow "stevin[postgres]"
```

## A target

For Lakebase, name the database and let stevin ask the workspace for the rest:

```yaml
# stevin.yml
specs: [tables]
targets:
  lakebase:
    profile: DEFAULT                 # the workspace, as for any target
    mode: strict
    lakebase:
      endpoint: projects/shop/branches/production/endpoints/primary   # Autoscaling
      # instance: shop               # or a Provisioned instance
      database: shop                 # default: databricks_postgres
```

stevin gets the endpoint's host and a fresh OAuth token from the workspace and
connects as the workspace's user, with `sslmode=require`: nothing to export, and
no token to renew. A service principal connects as its application id.

Any other Postgres is reached the way `psql` reaches it, through libpq's
environment: `PGHOST`, `PGPORT`, `PGDATABASE`, `PGUSER`, `PGPASSWORD`,
`PGSSLMODE`, or a `PGSERVICE` entry.

```yaml
targets:
  local:
    engine: postgres
```

Lakebase runs Postgres 16, 17, 18 and 19 (18 is the default). stevin reads only the
system catalogs those four share: none of the columns it reads changed between them.
The live suite has run on 16.15; 17, 18 and 19 have not run it yet. A CHECK can be
`NOT ENFORCED` since Postgres 18, and stevin reads such a check as an enforced one.

A table is named `database.schema.table`, with the Postgres database first. If
you register the database in Unity Catalog as a database catalog of the same
name, the table has the same name on both sides. A spec naming another database
than the one you are connected to is refused.

## A spec

```yaml
table: ${db}.app.sessions
comment: App sessions, written by the order service
columns:
  - {name: id, type: uuid, nullable: false}
  - {name: country, type: string, nullable: false}
  - {name: amount, type: "decimal(18,2)"}
  - {name: started_at, type: timestamp}
constraints:
  - primary_key: [id]
  - check: {name: positive, expression: "amount >= 0"}
grants:
  - {principal: analysts, privileges: [SELECT]}
  - {principal: order_service, privileges: [SELECT, MODIFY]}
row_filter:
  function: ${db}.governance.only_own_country
  columns: [country]
```

| A spec says | Postgres gets |
|---|---|
| `string`, `int`, `double`, `binary` | `text`, `integer`, `double precision`, `bytea` |
| `timestamp`, `timestamp_ntz` | `timestamptz`, `timestamp` |
| `decimal(p,s)`, `varchar(n)` | `numeric(p,s)`, `varchar(n)` |
| `uuid`, `jsonb`, `json`, `inet`, `interval` | the same |
| `MODIFY` | `INSERT`, `UPDATE`, `DELETE` |
| `INSERT`, `TRUNCATE`, … | the same, on a Postgres target only |
| `MAINTAIN` | the same, on Postgres 17 and later |
| `row_filter` | row-level security: one policy, `stevin_row_filter` |

A row filter means what it means on Unity Catalog: reads, updates and deletes see
only the rows the function lets through, and inserts are not filtered. The
function is yours to create; the step is refused if it isn't there. The table's
owner is not filtered, as Postgres has it.

## What a plan says

The same plan, in the terminal, as a pull-request comment, as JSON and in
`stevin ui`. What Postgres adds is the lock:

- A type change Postgres makes in place, such as a longer `varchar` or a wider
  `numeric`, is `meta`. Any other is a `rewrite` that holds an ACCESS EXCLUSIVE lock
  on the table while it runs, and says so.
- SET NOT NULL, a new CHECK and a new primary key scan the table under that lock.
  Each first asks whether the rows there would fail it, and is refused before it
  runs if they would: "the table has rows, and none has a value for device".
- Dropping a column or a table is `destructive`, and needs `--allow-destructive`.
  Postgres keeps no versions of a table, so stevin has no restore point to give.
  On Lakebase, a branch restored to a moment before the apply is the way back.

## Ownership

A table stevin makes carries its marker as the comment on the table's row type,
which nobody reads and which goes where the table goes. A spec for a table without
it plans a claim, which Postgres lets only the table's owner make: stevin refuses
it first when your role doesn't own the table.

## Data contracts

`from_contract:` works the same. A `physicalType` that Postgres has, such as `uuid`,
is the column's type; a `logicalType` is mapped as on Unity Catalog. A
classification, which is a column tag on Unity Catalog, is left out on Postgres
and `validate` says so. `contract_roles:` gives the same grants.

## Not yet

Refused up front, all at once: tags, column masks (Postgres has none; expose a
masked view), clustering, partitioning, Delta properties, seeds, identity,
generated and default columns, nested types, and view, function, schema and volume
specs. `apply` on Postgres records no history and takes no lock. `adopt`,
`import` and `verify` are Unity Catalog only.
