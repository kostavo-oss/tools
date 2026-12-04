# Feature gallery

One change at a time: the spec as you'd write it, and the plan stevin makes from it
against a table that already exists. As in the [tour](tour.md), every terminal is real
output. For the full rules, follow the link at the end of each section to
[Writing a spec](spec.md).

<hr class="dp-rule">

## Columns

Add a column, add a field inside a struct, give a column a comment. All of these are
metadata: nothing is rewritten.

```yaml title="tables/orders.yml"
--8<-- "assets/screens/feature-columns.yml"
```

![Adding columns and fields](assets/screens/feature-columns.svg)

A field inside a struct, an array or a map is addressed by its path (`address.zip`,
`lines.element.qty`) and diffed like a column. [Types →](spec.md#types)

## Renames

Columns and tables are matched by name, so a rename would otherwise look like a drop and
an add: data loss. `renamed_from` says what happened.

```yaml title="tables/orders.yml"
--8<-- "assets/screens/feature-renames.yml"
```

![Renaming a table and a column](assets/screens/feature-renames.svg)

Renaming a column needs Delta's column mapping, which the plan turns on first. Once
the rename has been applied everywhere, `renamed_from` has done its job and the plan
says it can go. [Renames →](spec.md#renames)

## Widening types

A wider type is a metadata change once type widening is on. This works at the top level
and anywhere inside a struct, array or map.

```yaml title="tables/orders.yml"
--8<-- "assets/screens/feature-widening.yml"
```

![Widening types](assets/screens/feature-widening.svg)

Which widenings Delta allows was checked against a live workspace.
[The list →](spec.md#rewrites-and-using)

## Rewrites

A type change that isn't a widening means the data has to move. stevin stages the
converted rows, checks them against the original, replaces the table from them (keeping
its identity and history), puts back what a query result can't carry, and drops the
staging copy. `using:` says how to convert where a plain cast isn't right.

```yaml title="tables/orders.yml"
--8<-- "assets/screens/feature-rewrite.yml"
```

![A rewrite](assets/screens/feature-rewrite.svg)

The table's size is on every step that rewrites it, and a restore point is recorded
first. [What a rewrite does →](safety.md#what-a-rewrite-actually-does)

## NOT NULL

A new column arrives empty in every existing row, so `using:` fills them before
`NOT NULL` is set. A field inside a struct can be made `NOT NULL` in place too.

```yaml title="tables/orders.yml"
--8<-- "assets/screens/feature-not-null.yml"
```

![Adding NOT NULL](assets/screens/feature-not-null.svg)

Before each `SET NOT NULL`, stevin checks for NULLs, so a column that isn't ready is
refused with a clear reason, not a half-applied plan.
[NOT NULL columns →](spec.md#adding-a-not-null-column-to-a-table-with-data)

## Partitioning to liquid clustering

The migration most older Databricks tables need: take `partitioned_by` out, put
`cluster_by` in. Delta can't cluster a partitioned table in place, so the plan rewrites
it, rows and all, and shows what that costs. Nothing is converted here, so it is a
single statement: [the data is written once](safety.md#a-rewrite-that-converts-nothing-writes-once).

```yaml title="tables/events.yml"
--8<-- "assets/screens/feature-partitioning.yml"
```

![Moving a partitioned table to liquid clustering](assets/screens/feature-partitioning.svg)

A spec that leaves `partitioned_by` out keeps the table's partitions, so nothing is
rewritten by surprise. [Partitioning →](spec.md#partitioning)

## Seeds

The other half of the setup notebook: the table, and the handful of rows that belong in
it. A CSV beside the spec, or a few rows written out in it — either way the file is the
truth, and applying it replaces what the table holds.

```yaml title="tables/countries.yml"
table: ${catalog}.reference.countries
columns:
  - {name: code, type: string, nullable: false}
  - {name: name, type: string}
seed: countries.csv
```

The plan compares a hash the loaded table carries, so it costs nothing to ask and says
*seed 2 rows from countries.csv* instead of printing them.
[Seeds →](spec.md#seeds)

## Constraints

Primary keys, foreign keys and CHECKs. Keys are informational in Unity Catalog; a CHECK
is enforced, so adding one validates every row, and the plan says so.

```yaml title="tables/orders.yml"
--8<-- "assets/screens/feature-constraints.yml"
```

![Adding constraints](assets/screens/feature-constraints.svg)

Foreign keys are planned after every table, so the table they reference always exists
first. [Constraints →](spec.md#constraints)

## Clustering

Liquid clustering keys, or `auto` to let Databricks choose them.

```yaml title="tables/orders.yml"
--8<-- "assets/screens/feature-clustering.yml"
```

![Changing clustering keys](assets/screens/feature-clustering.svg)

[Clustering →](spec.md#clustering)

## Tags, grants and owners

Table tags, column tags, grants per principal, and the owner. A principal the spec names gets
exactly those privileges. One it doesn't name is someone else's business: it's
reported, never touched. The same goes for a tag the spec doesn't mention, so removing
one takes a `null`. A new owner is always the last step: after it, stevin may not be
allowed to change the table.

```yaml title="tables/customers.yml"
--8<-- "assets/screens/feature-tags-and-grants.yml"
```

![Tags, grants and an owner](assets/screens/feature-tags-and-grants.svg)

[Column tags →](spec.md#column-tags) · [Removing a tag →](spec.md#removing-a-tag-or-a-property) ·
[Grants →](spec.md#grants) · [Owners →](spec.md#owners)

## Reading a big plan

Thirty tables is where a terminal stops helping. `stevin ui` serves the plan as one
page on localhost: every object as a comparison — what it is now, what it becomes — with
the statements underneath, and two readings of the same rows. *Changes only* for whoever
approves it, *full object* for whoever wrote the spec. `stevin plan -f html -o
plan.html` writes that page as a single file you can attach to a pull request.

It is the same plan object the terminal and the pull-request comment render, so the
three can't disagree. And it is read-only: no apply button, nothing fetched, nothing
written. [`ui` →](cli.md#ui)

## Handing something to another tool

Plenty of teams already have something that owns part of a table: a policy framework
that sets grants, a catalogue that writes the tags an ABAC rule reads, a data contract
that owns every description. Two tools writing
the same thing is how a Monday starts with a table nobody recognises — so `manage:` draws
the line, and stevin stays on its side of it.

```yaml title="stevin.yml"
--8<-- "assets/screens/feature-manage.yml"
```

A key that isn't stevin's is refused where you write it, not ignored later:

![A spec using a key another tool owns](assets/screens/feature-manage.svg)

And the plan says what it could not have touched, so a reviewer doesn't have to guess:

![A plan that leaves grants and tags alone](assets/screens/feature-manage-plan.svg)

[What can be handed over →](spec.md#what-stevin-manages)

## Masks and row filters

A column mask or row filter points at a SQL function, which can be a
[function spec](spec.md#mask-and-filter-functions) in the same project — the only
reason a function spec exists. stevin treats them as security
controls. It adds and replaces them and never removes one. A new table is created with
them, so it never exists unprotected, even for a moment.

```yaml title="tables/customers.yml"
--8<-- "assets/screens/feature-masks.yml"
```

![Adding a mask and a row filter](assets/screens/feature-masks.svg)

[Masks and row filters →](spec.md#column-masks-and-row-filters)

## The policies a table is under

An [ABAC policy](https://docs.databricks.com/aws/en/data-governance/unity-catalog/abac/policies) is defined on a catalog, a schema or a table and reaches every
table below it. So a table you plan can be filtered or masked by something none of its
spec mentions — written with Terraform or SQL, by someone else. stevin **reads** those
policies and shows them under the table. It never writes one, and a policy is never a
change: the plan below adds a column, and says what the table is under while it does.

```yaml title="tables/customers.yml"
--8<-- "assets/screens/feature-policies.yml"
```

![A plan for a table under two policies](assets/screens/feature-policies.svg)

One line per policy: its name, what kind it is, where it is defined, and — in the
policy's own words — what it matches, with which function, for whom. *In scope* is what
is shown: the policy is defined on the table or on a parent of it. Whether it resolves
for a given reader hangs on its conditions, the table's tags and who is asking, which
Databricks works out when the table is queried.

Where a spec sets a mask or a row filter of its own on a table that also has a policy
of that kind in scope, the plan warns. Databricks resolves one row filter per table and
one mask per column for each reader, and the
[requirements page](https://docs.databricks.com/aws/en/data-governance/unity-catalog/abac/requirements) says what happens otherwise: "If multiple
distinct row filters or column masks apply to the same user and table or column,
Databricks blocks access and returns an error." A table's own filter or mask
[counts as one of them](https://docs.databricks.com/aws/en/data-governance/unity-catalog/abac/policy-evaluation#conflicting-filters-and-masks).

![A spec's mask beside a mask policy](assets/screens/feature-policies-conflict.svg)

A table with a row filter policy or a column mask policy in scope is **not rewritten**,
as a table with a [mask or row filter of its own](#masks-and-row-filters) is not. A
rewrite reads the table as the applying principal sees it, masked or filtered, and
writes that back over the table. Where it converts values it also copies them into a
staging table first, which a policy on the table does not cover and a policy that
matches columns by tag may not. stevin cannot tell whether the applying principal is
let off the policy, so the plan holds a step it will not run, and names the policy:

![A rewrite of a table under a policy](assets/screens/feature-policies-rewrite.svg)

Make that change by hand. Everything that copies no data is planned as always: a
column, a comment, a tag, a grant. `stevin plan --clone` is refused for such a table
too, since the clone is a second table over the same rows: plan without it. And a new
column's `using:` is [not filled in](spec.md#adding-a-not-null-column-to-a-table-with-data):
the fill would reach only the rows the applying principal can see.

Where stevin did not read the policies, it cannot refuse. That is so when the workspace
will not list them and when the project hands them over with `manage: {policies:
false}`. A rewrite is then planned, and its first step that copies data carries a
warning: stevin did not read the policies in scope of this table, so it cannot tell
whether one masks or filters it. A clone and a backfill carry the same warning. Check
the table with [`stevin access`](#who-may-see-a-table) before you apply such a plan.

They are read with [`SHOW EFFECTIVE POLICIES ON TABLE`](https://docs.databricks.com/aws/en/sql/language-manual/sql-ref-syntax-aux-show-policies) and
[`DESCRIBE POLICY`](https://docs.databricks.com/aws/en/sql/language-manual/sql-ref-syntax-aux-describe-policy), which take Databricks SQL or Runtime 16.4 and above, and
`READ METADATA` or `MANAGE` on the securable, or owning it. A workspace that refuses
doesn't fail the plan: it says *policies could not be read*, once, with the workspace's
reason, and is otherwise complete. A policy that can be listed but not described is
still named and placed. `manage: {policies: false}` in `stevin.yml` stops stevin
asking at all. [`drift`](cli.md#drift) lists them the same way and never counts one as
drift; [`doctor`](cli.md#doctor) says whether this warehouse will list them.

!!! note "Run against a workspace on 2026-10-10"
    Settled: a SQL warehouse accepts both statements, for a row filter policy on a schema
    and on a table, with one principal. `SHOW EFFECTIVE POLICIES` answers in the
    documented columns, and `DESCRIBE POLICY` gives the function and the principal.
    Still read from the manual alone: a column mask policy, a policy on a catalog,
    several principals, `EXCEPT`, `WHEN`, `MATCH COLUMNS`, and what a refusal looks like.
    Where one of those reads back differently, a plan still names the policy and where
    it is defined. `stevin verify --create-policy` runs the three probes in your
    workspace. Not tried: what a rewrite reads and writes for a principal a policy
    applies to. stevin refuses that rewrite and has never run one.
    [What is still open →](testing.md#what-the-live-suite-has-not-settled)

## Who may see a table

Who may read a table is kept in three places: the grants on the table and on its schema
and catalog, the row filter and masks the table carries, and the
[ABAC policies](#the-policies-a-table-is-under) defined above it. `stevin access` reads
the three for one table and prints one answer. It writes nothing.

```sh
stevin access dev.sales.customers
```

![Who may see a table, and through what](assets/screens/feature-access.svg)

- **Granted** lists each principal, and under it what it may do and where that is
  granted: *the table's own*, or *inherited from* the schema or the catalog, by name. A
  principal with both has a line for each, because revoking one leaves the other.
- **What narrows a read** lists the table's row filter with its columns, each masked
  column with its function, and each policy in scope, in the words a
  [plan](#the-policies-a-table-is-under) uses for it.
- The **owner** is on the second line.

The table is named in full, or with a target's variable: `stevin access
'${catalog}.sales.customers' -t prod`. `--json` prints the same as data, for a review
script or an audit file.

A workspace that will not list policies does not fail the report. It says *policies
could not be read*, once, with the workspace's reason, and the rest is complete.

The report reads grants and policies whatever [`manage:`](spec.md#what-stevin-manages)
says. `manage:` says what a project hands to another tool, so that stevin does not plan
or change it. The report changes nothing, and it is there to show what is true of a
table, including what another tool put there. A team whose grants live in Terraform is
exactly who needs to see them.

**What it is not.** The report lists what is granted and what is in scope. It does not:

- evaluate a policy's condition for a given reader. A policy with `WHEN` or `MATCH
  COLUMNS` is shown with its condition, and Databricks works out whether it applies
  when the table is queried;
- resolve who is in a group. `analysts` is a name here, not a list of people;
- run a query as someone else. There is no run-as on a warehouse, so what a person
  sees is only known when that person runs the query;
- list `USE CATALOG` and `USE SCHEMA`, which a reader needs as well. The workspace does
  not list them for a table.

Grants come from
[`information_schema.table_privileges`](https://docs.databricks.com/aws/en/sql/language-manual/information-schema/table_privileges),
whose `inherited_from` says where each one is granted. A grant on the table and one
inherited from its schema were read from a workspace on 2026-10-10; one inherited from
a catalog is read the same way, and no workspace has shown it to stevin yet.
[What is still open →](testing.md#what-the-live-suite-has-not-settled)

## What is there

`stevin list` says what the specs describe for a target and whether each object exists.
It makes no plan: nothing is compared with its spec, and nothing is changed.

![stevin list](assets/screens/feature-list.svg)

`--json` gives the list to a program that only needs to know what is there, such as a
deploy tool's status. [`list` →](cli.md#list)

## Views

A view's shape is its query. A changed query replaces the view, and its tags and
grants, which a replace drops, are put back straight after.

```yaml title="tables/big_orders.yml"
--8<-- "assets/screens/feature-views.yml"
```

![Replacing a view](assets/screens/feature-views.svg)

[Views →](spec.md#views)

## Schemas and volumes

A schema's comment, tags and grants, and managed volumes: places for files. Neither is
ever dropped.

=== "tables/_schema.yml"

    ```yaml
    --8<-- "assets/screens/feature-schema.yml"
    ```

=== "tables/landing.yml"

    ```yaml
    --8<-- "assets/screens/feature-volumes.yml"
    ```

![Creating a schema and a volume](assets/screens/feature-volumes.svg)

[Schemas →](spec.md#schemas) · [Volumes →](spec.md#volumes)

## Identity, generated and default columns

A default can be set at any time; it needs a table feature the first time. An identity
or generated column only exists from table creation, so adding one to an existing
table is refused, with the reason, rather than planned as something that would fail.

```yaml title="tables/orders.yml"
--8<-- "assets/screens/feature-generated.yml"
```

![Defaults and generated columns](assets/screens/feature-generated.svg)

[Identity, generated and default columns →](spec.md#identity-generated-and-default-columns)

## Ownership

stevin only ever drops what it manages. A table it created carries a marker. A table
someone else made is *claimed* the first time a spec describes it, as a visible step of
its own. Anything no spec describes is listed as unmanaged and left alone.

```yaml title="tables/orders.yml"
--8<-- "assets/screens/feature-ownership.yml"
```

![Claiming a table](assets/screens/feature-ownership.svg)

[Safety model →](safety.md)

## Governing a table you don't own

A dlt pipeline lands the customers; the data scientists write their features from a
notebook. Neither will use stevin for the shape — but somebody has to say who may see
those tables, and that used to be a setup notebook. A spec with no columns' types does
it: tags, grants, masks, a row filter, and nothing else. stevin never claims, reshapes
or drops the table; a dlt schema is known by its `_dlt_*` tables, anyone else by
`owned_elsewhere:` in the project file.

```yaml title="tables/customers.yml"
--8<-- "assets/screens/feature-govern.yml"
```

![Governing a dlt pipeline's table](assets/screens/feature-govern.svg)

dbt's tables are the exception: a spec for one is refused, because dbt's own config
carries grants and tags and a `table` materialisation would drop the masks.

```yaml title="stevin.yml"
--8<-- "assets/screens/feature-owned.yml"
```

![A spec for dbt's table is refused](assets/screens/feature-owned.svg)

[Whose tables are whose →](spec.md#whose-tables-are-whose)

## Shape from a data contract

The producer wrote a data contract — [ODCS](https://bitol-io.github.io/open-data-contract-standard/),
the Linux Foundation's — and it already says what the table looks like. Saying it again
in a spec would be a second source of truth. So the spec points at the contract and adds
only what a contract doesn't say: clustering, grants, a mask.

```yaml title="contracts/orders.odcs.yaml"
--8<-- "assets/screens/feature-contract.odcs.yaml"
```

```yaml title="tables/orders.yml"
--8<-- "assets/screens/feature-contract.yml"
```

![A table from a data contract](assets/screens/feature-contract.svg)

The key, the `NOT NULL`s, the enum's CHECK, the descriptions and the classification
come from the contract — and its partitioning and its relationships, as foreign keys,
when it has them. A change to the shape is a change there, and `adopt` says so.

[Shape from a data contract →](spec.md#shape-from-a-data-contract)

## Grants from a contract's roles

A contract can also say who may use its data: `roles`, each a name and an access level.
The project file says who each role is on a target, because a group has another name in
every workspace. Every table read from the contract then gets the grants, in the plan
like any other.

```yaml title="contracts/orders.odcs.yaml"
--8<-- "assets/screens/feature-contract-roles.odcs.yaml"
```

```yaml title="stevin.yml"
--8<-- "assets/screens/feature-contract-roles.yml"
```

![Grants from a contract's roles](assets/screens/feature-contract-roles.svg)

`read` is `SELECT`, `write` is `SELECT` and `MODIFY`. A role the project file does not
name stops the plan, and so does an access level stevin does not know. Without
`contract_roles:` the roles are not read.

[Roles from a data contract →](spec.md#roles-from-a-data-contract)

## Adopting drift

Someone added a column by hand at 2am to unblock a load. `stevin drift` says so —
and `stevin adopt` writes it into the spec that already describes the table, so the
change becomes a reviewable git diff instead of something to retype or to undo.

![Adopting a column somebody added by hand](assets/screens/feature-adopt.svg)

```yaml title="tables/orders.yml — after adopting" hl_lines="8"
--8<-- "assets/screens/feature-adopt.yml"
```

The file is *edited*, not rewritten: the comment at the top, the `${catalog}`, the
blank line and the flow style are all still there. What comes from the workspace is
what stevin would otherwise have planned; a tag or grant the spec never mentioned
stays unmanaged, and a seed's rows stay the file's own.

[`adopt` →](cli.md#adopt)

## Strict schemas

In an additive schema (the default) a managed table whose spec is deleted stays. In a
strict schema it's dropped, as a `destructive` step `apply` won't run without
`--allow-destructive`.

```yaml title="stevin.yml" hl_lines="10-11"
--8<-- "assets/screens/feature-strict.yml"
```

![Dropping a table in a strict schema](assets/screens/feature-strict.svg)

[Additive and strict schemas →](safety.md#additive-and-strict-schemas)

## Review codes

A plan names what a reviewer should look at with a code that stays: `DS102` drops a
column, `BC101` renames a table, `LK101` locks a Postgres table. `review:` in
stevin.yml makes a code an error, which `apply` refuses; `nolint:` in a spec allows one
for its table.

![A dropped column made an error, and one table allowed it](assets/screens/feature-review.svg)

[Review codes →](review.md)

## Import

Most schemas exist before stevin does. `import` writes a spec for everything in one,
tables, views, the functions their masks and filters name, and volumes, so the first
plan has nothing to do but claim
them.

![stevin import](assets/screens/feature-import.svg)

```yaml title="tables/customers.yml"
--8<-- "assets/screens/feature-import.yml"
```

![The first plan after an import](assets/screens/feature-import-plan.svg)

`import -f sql` writes `CREATE` statements instead. [Commands →](cli.md#import)

## SQL specs, and what they can't say

A SQL spec supports exactly what sqlglot can parse. What it can't parse, such as a column
mask, is an error that points you to YAML, never a silent gap.

```sql title="tables/customers.sql"
--8<-- "assets/screens/feature-sql-limits.sql"
```

![A SQL spec with a column mask](assets/screens/feature-sql-limits.svg)

[YAML and SQL specs →](formats.md)
