# Review codes

A plan names what a reviewer should look at, each with a code that never changes
meaning. Every code is a warning until your project says otherwise.

![A dropped column made an error, and one table allowed it](assets/screens/feature-review.svg)

| Code | The step | Why look |
|---|---|---|
| `DS101` | drops a table | its data is gone |
| `DS102` | drops a column | its data is gone |
| `DS103` | drops a view, function, volume or schema | something that reads it breaks |
| `BC101` | renames a table | queries that name it stop working |
| `BC102` | renames a column | queries that name it stop working |
| `BC103` | revokes access someone has | they lose it, on the next query |
| `BC104` | drops a constraint | the table no longer enforces it |
| `MF101` | makes a column NOT NULL | rows without a value would fail it |
| `MF102` | adds a constraint to existing rows | rows that break it would fail it |
| `RW101` | rewrites the table's data | it takes time and compute |
| `LK101` | locks the table while it runs | reads and writes wait (Postgres) |

A code about the change itself sits on the step that renames or drops, not on the
column-mapping step Delta needs before it.

## Making a code an error

```yaml title="stevin.yml"
review:
  DS102: error     # apply refuses a plan that drops a column
  BC103: off       # revokes aren't worth a line here
```

An error stops `apply` before anything runs, and names the codes. `off` leaves the
code out of plans.

## Allowing one on a table

```yaml title="tables/events.yml"
--8<-- "assets/screens/feature-review.yml"
```

`nolint:` lists codes this table's plans may raise. The finding stays in the plan,
marked allowed, so a reviewer still sees it; it is never an error. A destructive step
still needs `--allow-destructive`.

The codes and the idea come from [Atlas' analyzers](https://atlasgo.io/lint/analyzers);
the codes are stevin's own.
