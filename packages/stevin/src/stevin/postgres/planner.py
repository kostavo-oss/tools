"""Changes -> ordered Postgres steps, each with its risk. Pure, as `planner.py` is
(RULES.md, PLAN-1): no connection, no clock, no environment.

The risk classes mean what they mean on Unity Catalog. What Postgres adds is
the lock: a step that holds an ACCESS EXCLUSIVE lock while it scans or rewrites
a table stops every read and write of it for as long as that takes, and the
step says so in a warning. Where a precondition would only make the statement
fail — NULLs in a column about to be NOT NULL, rows a new CHECK rejects — a
precheck refuses the step first and says which.

https://www.postgresql.org/docs/current/sql-altertable.html
https://www.postgresql.org/docs/current/explicit-locking.html
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
from typing import cast

from stevin.model.change import Change
from stevin.model.plan import Plan, Risk, Step, TableDiff
from stevin.model.table import Check, ForeignKey, PrimaryKey, RowFilter, Table
from stevin.model.types import DataType, Field
from stevin.postgres.types import (
    MARKER,
    ROW_FILTER_POLICY,
    changes_in_place,
    pg_quote_ident,
    pg_quote_literal,
    pg_relation,
    pg_type,
)

#: Said of every step that locks a table for as long as it scans or rewrites.
LOCKS = (
    "takes an ACCESS EXCLUSIVE lock for as long as it {what}: every read and "
    "write of the table waits"
)

#: What `MODIFY` and `ALL PRIVILEGES` in a spec mean on a Postgres table, so one
#: grant reads the same on both engines.
PRIVILEGE_ALIASES: dict[str, tuple[str, ...]] = {
    "MODIFY": ("INSERT", "UPDATE", "DELETE"),
    "ALL PRIVILEGES": (
        "SELECT",
        "INSERT",
        "UPDATE",
        "DELETE",
        "TRUNCATE",
        "REFERENCES",
        "TRIGGER",
    ),
}


def build_postgres_plan(
    diffs: Sequence[TableDiff],
    *,
    target: str,
    tool_version: str,
    spec_hash: str,
    state_fingerprint: str,
    clone: bool = False,
    policies_asked: bool = True,
) -> Plan:
    """The Postgres counterpart of `planner.build_plan`, with the same signature.

    `clone` has no Postgres meaning and is refused by `api.plan` before this
    runs; `policies_asked` doesn't apply, Postgres having no ABAC policies.
    """
    del clone, policies_asked
    planner = _PostgresPlanner()
    for diff in diffs:
        planner.plan_table(diff)
    planner.finish()
    steps = tuple(planner.steps)
    return Plan(
        tool_version=tool_version,
        target=target,
        spec_hash=spec_hash,
        state_fingerprint=state_fingerprint,
        diffs=tuple(
            replace(diff, steps=tuple(s for s in steps if s.table == diff.table))
            for diff in diffs
        ),
        steps=steps,
    )


class _PostgresPlanner:
    def __init__(self) -> None:
        self.steps: list[Step] = []
        self._change = -1
        #: How many changes the tables planned so far had.
        self._offset = 0
        self._schemas: set[str] = set()
        #: Foreign keys wait until every table exists.
        self._deferred: list[tuple[int, str, ForeignKey]] = []

    # -- emitting ----------------------------------------------------------
    def emit(
        self,
        table: str,
        title: str,
        risk: Risk,
        *,
        path: str = "",
        sql: str | None = None,
        precheck: str | None = None,
        refusal: str | None = None,
        warnings: tuple[str, ...] = (),
        undo_hint: str | None = None,
        note: str | None = None,
    ) -> None:
        self.steps.append(
            Step(
                id=len(self.steps) + 1,
                table=table,
                title=title,
                risk=risk,
                change=self._change,
                path=path,
                sql=sql,
                precheck=precheck,
                refusal=refusal,
                warnings=warnings,
                undo_hint=undo_hint,
                note=note,
            )
        )

    def cannot(self, change: Change, why: str) -> None:
        """A change stevin won't write SQL for here: a step without SQL, which
        `apply` refuses (RULES.md, RISK-3)."""
        self.emit(
            change.table, f"{change.kind} on Postgres", "meta", path=change.path, note=why
        )

    # -- planning ----------------------------------------------------------
    def plan_table(self, diff: TableDiff) -> None:
        if diff.facts.kind != "table":
            first = self._offset
            self._offset += len(diff.changes)
            for index, change in enumerate(diff.changes):
                self._change = first + index
                self.cannot(
                    change, f"a {diff.facts.kind} spec is not supported on Postgres yet"
                )
            return
        # A step's `change` counts across the whole plan, as `planner.py` counts
        # it: the renderings find a step's change by it.
        first = self._offset
        self._offset += len(diff.changes)
        if not diff.facts.schema_exists:
            self._change = -1
            self._create_schema(diff.table)
        for index, change in enumerate(diff.changes):
            self._change = first + index
            self._plan_change(change, diff)

    def finish(self) -> None:
        for index, table, key in self._deferred:
            self._change = index
            self._add_foreign_key(table, key)

    def _create_schema(self, table: str) -> None:
        schema = table.split(".")[1]
        if schema in self._schemas:
            return
        self._schemas.add(schema)
        self.emit(
            table,
            f"CREATE SCHEMA {schema}",
            "meta",
            sql=f"CREATE SCHEMA IF NOT EXISTS {pg_quote_ident(schema)}",
        )

    def _plan_change(self, change: Change, diff: TableDiff) -> None:
        relation = pg_relation(change.table)
        match change.kind:
            case "create_table":
                assert isinstance(change.after, Table)
                self._create_table(change.after)
            case "drop_table":
                self.emit(
                    change.table,
                    "DROP TABLE",
                    "destructive",
                    sql=f"DROP TABLE {relation}",
                    undo_hint="Postgres keeps no versions: restore from a backup",
                )
            case "claim_table":
                _, schema, short = change.table.split(".")
                self.emit(
                    change.table,
                    "Claim the table",
                    "meta",
                    sql=_marker_sql(change.table),
                    # Postgres lets only a table's owner change it: said before
                    # anything runs, with who owns it, rather than as a failure.
                    precheck=(
                        "SELECT NOT pg_has_role(current_user, c.relowner, 'MEMBER') "
                        "AS blocked FROM pg_class c "
                        "JOIN pg_namespace n ON n.oid = c.relnamespace "
                        f"WHERE n.nspname = {pg_quote_literal(schema)} "
                        f"AND c.relname = {pg_quote_literal(short)}"
                    ),
                    refusal=(
                        "Postgres lets only a table's owner change it, and this "
                        "connection's role does not own it: its owner can hand it "
                        "over with ALTER TABLE … OWNER TO"
                    ),
                )
            case "rename_table":
                assert isinstance(change.before, str)
                old = pg_relation(change.before)
                self.emit(
                    change.table,
                    f"RENAME TABLE from {change.before.split('.')[-1]}",
                    "meta",
                    sql=f"ALTER TABLE {old} RENAME TO "
                    f"{pg_quote_ident(change.table.split('.')[-1])}",
                    warnings=("queries that name the old table stop working",),
                )
            case "set_table_comment":
                self.emit(
                    change.table,
                    "SET table comment",
                    "meta",
                    sql=_comment_sql("TABLE", relation, change.after),
                )
            case "add_column":
                assert isinstance(change.after, Field)
                self._add_column(change.table, change.after)
            case "drop_column":
                self.emit(
                    change.table,
                    f"DROP COLUMN {change.path}",
                    "destructive",
                    path=change.path,
                    sql=f"ALTER TABLE {relation} DROP COLUMN "
                    f"{pg_quote_ident(change.path)}",
                    undo_hint="Postgres keeps no versions: restore from a backup",
                )
            case "rename_column":
                assert isinstance(change.before, str)
                self.emit(
                    change.table,
                    f"RENAME COLUMN {change.before} TO {change.path}",
                    "meta",
                    path=change.path,
                    sql=f"ALTER TABLE {relation} RENAME COLUMN "
                    f"{pg_quote_ident(change.before)} TO {pg_quote_ident(change.path)}",
                    warnings=("queries that name the old column stop working",),
                )
            case "change_type":
                self._change_type(change, relation)
            case "set_nullable":
                self._set_nullable(change, relation)
            case "set_comment":
                self.emit(
                    change.table,
                    f"SET comment on {change.path}",
                    "meta",
                    path=change.path,
                    sql=_comment_sql(
                        "COLUMN",
                        f"{relation}.{pg_quote_ident(change.path)}",
                        change.after,
                    ),
                )
            case "add_constraint":
                if isinstance(change.after, ForeignKey):
                    self._deferred.append((self._change, change.table, change.after))
                else:
                    self._add_constraint(change.table, change.after)
            case "drop_constraint":
                name = getattr(change.before, "name", None)
                if not name:
                    self.cannot(change, "the live constraint has no name to drop it by")
                    return
                self.emit(
                    change.table,
                    f"DROP CONSTRAINT {name}",
                    "meta",
                    sql=f"ALTER TABLE {relation} DROP CONSTRAINT {pg_quote_ident(name)}",
                    warnings=("the table no longer enforces it",),
                )
            case "grant":
                assert isinstance(change.after, tuple)
                self.emit(
                    change.table,
                    f"GRANT {', '.join(change.after)} TO {change.path}",
                    "meta",
                    path=change.path,
                    sql=f"GRANT {', '.join(change.after)} ON TABLE {relation} "
                    f"TO {_principal(change.path)}",
                )
            case "revoke":
                assert isinstance(change.before, tuple)
                self.emit(
                    change.table,
                    f"REVOKE {', '.join(change.before)} FROM {change.path}",
                    "meta",
                    path=change.path,
                    sql=f"REVOKE {', '.join(change.before)} ON TABLE {relation} "
                    f"FROM {_principal(change.path)}",
                )
            case "set_row_filter":
                self._row_filter(change.table, change.after)
            case "set_owner":
                assert isinstance(change.after, str)
                self.emit(
                    change.table,
                    f"SET OWNER {change.after}",
                    "meta",
                    sql=f"ALTER TABLE {relation} OWNER TO {pg_quote_ident(change.after)}",
                )
            case _:
                self.cannot(change, f"{change.kind} is not supported on Postgres yet")

    # -- the steps ---------------------------------------------------------
    def _create_table(self, table: Table) -> None:
        relation = pg_relation(table.name)
        lines = [_column_sql(column) for column in table.columns]
        for constraint in table.constraints:
            if isinstance(constraint, PrimaryKey):
                lines.append(_primary_key_sql(table.name, constraint))
            elif isinstance(constraint, Check):
                lines.append(
                    f"CONSTRAINT {pg_quote_ident(constraint.name)} "
                    f"CHECK ({constraint.expression})"
                )
        body = ",\n  ".join(lines)
        self.emit(
            table.name,
            "CREATE TABLE",
            "meta",
            sql=f"CREATE TABLE {relation} (\n  {body}\n);\n{_marker_sql(table.name)}",
        )
        if table.comment:
            self.emit(
                table.name,
                "SET table comment",
                "meta",
                sql=_comment_sql("TABLE", relation, table.comment),
            )
        for column in table.columns:
            if column.comment:
                self.emit(
                    table.name,
                    f"SET comment on {column.name}",
                    "meta",
                    path=column.name,
                    sql=_comment_sql(
                        "COLUMN",
                        f"{relation}.{pg_quote_ident(column.name)}",
                        column.comment,
                    ),
                )
        for grant in table.grants:
            self.emit(
                table.name,
                f"GRANT {', '.join(grant.privileges)} TO {grant.principal}",
                "meta",
                path=grant.principal,
                sql=f"GRANT {', '.join(grant.privileges)} ON TABLE {relation} "
                f"TO {_principal(grant.principal)}",
            )
        if table.row_filter is not None:
            self._row_filter(table.name, table.row_filter)
        if table.owner:
            self.emit(
                table.name,
                f"SET OWNER {table.owner}",
                "meta",
                sql=f"ALTER TABLE {relation} OWNER TO {pg_quote_ident(table.owner)}",
            )
        for constraint in table.constraints:
            if isinstance(constraint, ForeignKey):
                self._deferred.append((self._change, table.name, constraint))

    def _add_column(self, table: str, column: Field) -> None:
        relation = pg_relation(table)
        name = pg_quote_ident(column.name)
        self.emit(
            table,
            f"ADD COLUMN {column.name}",
            "meta",
            path=column.name,
            sql=f"ALTER TABLE {relation} ADD COLUMN {name} {pg_type(column.type)}",
        )
        if not column.nullable:
            # Added as NULL and then made NOT NULL, so a table with rows refuses
            # before anything runs rather than half way, and says why.
            self.emit(
                table,
                f"SET NOT NULL on {column.name}",
                "meta",
                path=column.name,
                sql=f"ALTER TABLE {relation} ALTER COLUMN {name} SET NOT NULL",
                precheck=f"SELECT EXISTS (SELECT 1 FROM {relation}) AS blocked",
                refusal=(
                    f"the table has rows, and none has a value for {column.name}: "
                    "add it nullable, fill it, then make it NOT NULL"
                ),
            )
        if column.comment:
            self.emit(
                table,
                f"SET comment on {column.name}",
                "meta",
                path=column.name,
                sql=_comment_sql("COLUMN", f"{relation}.{name}", column.comment),
            )

    def _change_type(self, change: Change, relation: str) -> None:
        name = pg_quote_ident(change.path)
        # a change_type's before and after are always types (differ.py)
        before, wanted = cast("DataType", change.before), cast("DataType", change.after)
        after = pg_type(wanted)
        in_place = changes_in_place(before, wanted)
        self.emit(
            change.table,
            f"CHANGE TYPE of {change.path} to {after}",
            "meta" if in_place else "rewrite",
            path=change.path,
            sql=f"ALTER TABLE {relation} ALTER COLUMN {name} TYPE {after} "
            f"USING {name}::{after}",
            warnings=(
                ()
                if in_place
                else (
                    LOCKS.format(what="rewrites the table and its indexes"),
                    "a value that does not convert fails the statement, "
                    "and nothing changes",
                )
            ),
        )

    def _set_nullable(self, change: Change, relation: str) -> None:
        name = pg_quote_ident(change.path)
        if change.after is True:
            self.emit(
                change.table,
                f"DROP NOT NULL on {change.path}",
                "meta",
                path=change.path,
                sql=f"ALTER TABLE {relation} ALTER COLUMN {name} DROP NOT NULL",
            )
            return
        self.emit(
            change.table,
            f"SET NOT NULL on {change.path}",
            "meta",
            path=change.path,
            sql=f"ALTER TABLE {relation} ALTER COLUMN {name} SET NOT NULL",
            precheck=(
                f"SELECT EXISTS (SELECT 1 FROM {relation} WHERE {name} IS NULL) "
                "AS blocked"
            ),
            refusal=f"some rows have no value for {change.path}: fill them first",
            warnings=(LOCKS.format(what="scans the table"),),
        )

    def _add_constraint(self, table: str, constraint: object) -> None:
        relation = pg_relation(table)
        if isinstance(constraint, PrimaryKey):
            columns = ", ".join(pg_quote_ident(c) for c in constraint.columns)
            self.emit(
                table,
                "ADD PRIMARY KEY",
                "meta",
                sql=f"ALTER TABLE {relation} ADD {_primary_key_sql(table, constraint)}",
                precheck=(
                    f"SELECT EXISTS (SELECT 1 FROM {relation} GROUP BY {columns} "
                    f"HAVING count(*) > 1) AS blocked"
                ),
                refusal="some rows share a key: the primary key would not hold",
                warnings=(LOCKS.format(what="builds the key's index"),),
            )
        elif isinstance(constraint, Check):
            self.emit(
                table,
                f"ADD CHECK {constraint.name}",
                "meta",
                sql=f"ALTER TABLE {relation} ADD CONSTRAINT "
                f"{pg_quote_ident(constraint.name)} CHECK ({constraint.expression})",
                precheck=(
                    f"SELECT EXISTS (SELECT 1 FROM {relation} "
                    f"WHERE NOT ({constraint.expression})) AS blocked"
                ),
                refusal=f"some rows break {constraint.name}: fix them first",
                warnings=(LOCKS.format(what="checks every row"),),
            )

    def _add_foreign_key(self, table: str, key: ForeignKey) -> None:
        relation = pg_relation(table)
        name = key.name or f"{table.split('.')[-1]}_{'_'.join(key.columns)}_fkey"
        columns = ", ".join(pg_quote_ident(c) for c in key.columns)
        referenced = ", ".join(pg_quote_ident(c) for c in key.referenced_columns)
        self.emit(
            table,
            f"ADD FOREIGN KEY {name}",
            "meta",
            sql=f"ALTER TABLE {relation} ADD CONSTRAINT {pg_quote_ident(name)} "
            f"FOREIGN KEY ({columns}) REFERENCES {pg_relation(key.references)} "
            f"({referenced})",
            warnings=(
                "checks every row, and blocks writes to both tables while it does",
            ),
        )

    def _row_filter(self, table: str, row_filter: object) -> None:
        relation = pg_relation(table)
        if not isinstance(row_filter, RowFilter):
            self.emit(
                table,
                "DROP row filter",
                "meta",
                sql=f"DROP POLICY IF EXISTS {pg_quote_ident(ROW_FILTER_POLICY)} "
                f"ON {relation}",
            )
            return
        function = pg_relation(row_filter.function)
        _, schema, name = row_filter.function.split(".")
        arguments = ", ".join(pg_quote_ident(c) for c in row_filter.columns)
        policy = pg_quote_ident(ROW_FILTER_POLICY)
        # FOR ALL with WITH CHECK (true): reads, updates and deletes see only the
        # rows the function lets through, and an insert is not filtered — what a
        # row filter does on Unity Catalog. The table's owner is not subject to
        # it unless FORCE ROW LEVEL SECURITY is set, which stevin leaves alone.
        # https://www.postgresql.org/docs/current/sql-createpolicy.html
        self.emit(
            table,
            f"SET row filter {name}",
            "meta",
            sql=(
                f"ALTER TABLE {relation} ENABLE ROW LEVEL SECURITY;\n"
                f"DROP POLICY IF EXISTS {policy} ON {relation};\n"
                f"CREATE POLICY {policy} ON {relation} FOR ALL TO PUBLIC "
                f"USING ({function}({arguments})) WITH CHECK (true)"
            ),
            precheck=(
                "SELECT NOT EXISTS (SELECT 1 FROM pg_proc p "
                "JOIN pg_namespace n ON n.oid = p.pronamespace "
                f"WHERE n.nspname = {pg_quote_literal(schema)} "
                f"AND p.proname = {pg_quote_literal(name)}) AS blocked"
            ),
            refusal=f"the function {schema}.{name} is not there: create it first",
        )


def normalise_privileges(privileges: Sequence[str]) -> tuple[str, ...]:
    """A spec's privileges as Postgres names them: `MODIFY` and `ALL PRIVILEGES`
    expanded, the rest upper-cased, sorted and without repeats."""
    out: set[str] = set()
    for privilege in privileges:
        upper = " ".join(privilege.upper().split())
        out.update(PRIVILEGE_ALIASES.get(upper, (upper,)))
    return tuple(sorted(out))


def _column_sql(column: Field) -> str:
    not_null = " NOT NULL" if not column.nullable else ""
    return f"{pg_quote_ident(column.name)} {pg_type(column.type)}{not_null}"


def _primary_key_sql(table: str, key: PrimaryKey) -> str:
    name = key.name or f"{table.split('.')[-1]}_pkey"
    columns = ", ".join(pg_quote_ident(c) for c in key.columns)
    return f"CONSTRAINT {pg_quote_ident(name)} PRIMARY KEY ({columns})"


def _comment_sql(kind: str, target: str, comment: object) -> str:
    value = "NULL" if comment is None else pg_quote_literal(str(comment))
    return f"COMMENT ON {kind} {target} IS {value}"


def _marker_sql(table: str) -> str:
    """Mark the table as stevin's: a comment on its row type."""
    return f"COMMENT ON TYPE {pg_relation(table)} IS {pg_quote_literal(MARKER)}"


def _principal(name: str) -> str:
    return "PUBLIC" if name.upper() == "PUBLIC" else pg_quote_ident(name)
