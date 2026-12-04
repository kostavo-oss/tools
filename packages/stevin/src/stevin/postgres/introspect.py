"""Live state of a Postgres database, read into stevin's model.

Everything comes from the system catalogs (`pg_class`, `pg_attribute`,
`pg_constraint`, `pg_policy`, `aclexplode`), in one query per kind per schema:
a schema of three hundred tables is five queries, not fifteen hundred.

What a table has and the model does not cover — an index, a trigger, a policy
stevin did not write, a column default or identity — is said in the table's
`unmodelled` notes, reported and never diffed away (RULES.md, OWN-5).

The ownership marker is a comment on the table's row type: every Postgres table
has a composite type of the same name, nobody reads its comment, and it goes
where the table goes — renamed with it, dropped with it. A table comment is the
user's; this one is stevin's.
https://www.postgresql.org/docs/current/sql-comment.html
"""

from __future__ import annotations

import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass

import sqlglot
from sqlglot import exp
from sqlglot.errors import ParseError, TokenError

from stevin.formerly import MANAGED_PROPERTY
from stevin.introspect import IntrospectionError, LiveSchema, LiveTable, SqlRunner
from stevin.manage import EVERYTHING, Manage
from stevin.model.policy import Policy
from stevin.model.table import (
    Check,
    Constraint,
    ForeignKey,
    Grant,
    PrimaryKey,
    RowFilter,
    Table,
)
from stevin.model.types import Field
from stevin.model.view import Relation
from stevin.postgres.types import (
    MARKER,
    ROW_FILTER_POLICY,
    from_pg_type,
    pg_quote_literal,
)


@dataclass
class PostgresIntrospector:
    """Reads live state through a `SqlRunner` connected to one database.

    Answers the same questions as `stevin.introspect.Introspector`, so planning
    and `apply` read a Postgres target the way they read a workspace.
    """

    runner: SqlRunner
    manage: Manage = EVERYTHING
    #: The database the connection is in: the first part of every name.
    database: str = ""

    # -- what planning and apply ask --------------------------------------
    def schema(
        self, catalog: str, schema: str, *, full: Collection[str] | None = None
    ) -> LiveSchema:
        """Every table in one schema, as the model. `full` is accepted for the
        same call as a workspace's; every table is read in full, because the
        catalog answers for all of them at once."""
        del full
        self._check_database(catalog)
        found = self.runner.query(
            "SELECT 1 AS present FROM pg_namespace "
            f"WHERE nspname = {pg_quote_literal(schema)}"
        )
        if not found:
            return LiveSchema(catalog, schema, exists=False)
        tables = self._tables(catalog, schema)
        return LiveSchema(catalog, schema, tables=tables)

    def table(self, name: str) -> LiveTable | None:
        catalog, schema, _ = _split(name)
        return self.schema(catalog, schema).get(name)

    def tables(
        self, names: Sequence[str], kinds: Mapping[str, str] | None = None
    ) -> dict[str, Relation | None]:
        return self.state(names, kinds)[0]

    def state(
        self, names: Sequence[str], kinds: Mapping[str, str] | None = None
    ) -> tuple[dict[str, Relation | None], dict[str, tuple[Policy, ...]]]:
        """The named tables, read in one pass per schema. Postgres has no ABAC
        policies, so the second half is always empty."""
        found: dict[str, Relation | None] = {}
        scanned: dict[tuple[str, str], LiveSchema] = {}
        for name in names:
            catalog, schema, _ = _split(name)
            key = (catalog, schema)
            if key not in scanned:
                scanned[key] = self.schema(catalog, schema)
            found[name] = scanned[key].relation(name, (kinds or {}).get(name))
        return found, {}

    def complete(self, live: LiveTable) -> LiveTable:
        return live

    def latest_version(self, name: str) -> int | None:
        """Postgres keeps no versions of a table: there is no restore point, and
        `apply` says so for every risky step rather than skipping it quietly."""
        del name
        return None

    # -- reading -----------------------------------------------------------
    def _check_database(self, catalog: str) -> None:
        if self.database and catalog.lower() != self.database.lower():
            raise IntrospectionError(
                f"this connection is to database {self.database!r}, and a spec names "
                f"{catalog!r}: a Postgres target reaches one database at a time"
            )

    def _tables(self, catalog: str, schema: str) -> tuple[LiveTable, ...]:
        literal = pg_quote_literal(schema)
        rows = self.runner.query(
            "SELECT c.oid::text AS oid, c.relname AS name,"
            " obj_description(c.oid, 'pg_class') AS comment,"
            " obj_description(c.reltype, 'pg_type') AS marker,"
            " pg_get_userbyid(c.relowner) AS owner,"
            " c.relrowsecurity::text AS rls,"
            " c.relkind::text AS kind,"
            " pg_total_relation_size(c.oid)::text AS size"
            " FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace"
            f" WHERE n.nspname = {literal} AND c.relkind IN ('r', 'p')"
            " ORDER BY c.relname"
        )
        if not rows:
            return ()
        columns = self._columns(literal)
        constraints = self._constraints(literal, catalog)
        grants = self._grants(literal)
        policies = self._policies(literal)
        extras = self._extras(literal)
        tables: list[LiveTable] = []
        for row in rows:
            oid, short = str(row["oid"]), str(row["name"])
            name = f"{catalog}.{schema}.{short}"
            fields, notes = columns.get(oid, ([], []))
            owner = str(row["owner"])
            row_filter, policy_notes = _row_filter(policies.get(oid, []), catalog)
            properties: tuple[tuple[str, str], ...] = ()
            if row["marker"] == MARKER:
                properties = ((MANAGED_PROPERTY, "true"),)
            table = Table(
                name=name,
                columns=tuple(fields),
                comment=row["comment"],
                properties=properties,
                constraints=tuple(constraints.get(oid, [])),
                grants=tuple(
                    Grant(principal, tuple(sorted(privileges)))
                    for principal, privileges in sorted(grants.get(oid, {}).items())
                    if principal != owner
                ),
                row_filter=row_filter,
                owner=owner,
            )
            unmodelled = (
                *notes,
                *policy_notes,
                *extras.get(oid, []),
                *(["partitioned"] if row["kind"] == "p" else []),
            )
            tables.append(
                LiveTable(
                    table=table,
                    size_bytes=_as_int(row["size"]),
                    data_format="POSTGRES",
                    unmodelled=tuple(unmodelled),
                )
            )
        return tuple(tables)

    def _columns(self, literal: str) -> dict[str, tuple[list[Field], list[str]]]:
        rows = self.runner.query(
            "SELECT a.attrelid::text AS oid, a.attname AS name,"
            " format_type(a.atttypid, a.atttypmod) AS type,"
            " a.attnotnull::text AS not_null,"
            " col_description(a.attrelid, a.attnum) AS comment,"
            " a.attidentity::text AS identity, a.attgenerated::text AS generated,"
            " pg_get_expr(d.adbin, d.adrelid) AS default_value"
            " FROM pg_attribute a"
            " JOIN pg_class c ON c.oid = a.attrelid"
            " JOIN pg_namespace n ON n.oid = c.relnamespace"
            " LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum"
            f" WHERE n.nspname = {literal} AND c.relkind IN ('r', 'p')"
            " AND a.attnum > 0 AND NOT a.attisdropped"
            " ORDER BY a.attrelid, a.attnum"
        )
        out: dict[str, tuple[list[Field], list[str]]] = {}
        for row in rows:
            fields, notes = out.setdefault(str(row["oid"]), ([], []))
            name = str(row["name"])
            fields.append(
                Field(
                    name=name,
                    type=from_pg_type(str(row["type"])),
                    nullable=row["not_null"] != "true",
                    comment=row["comment"],
                )
            )
            # Not read into the model yet: said, so it is never diffed away.
            if row["identity"]:
                notes.append(f"column {name} is an identity column")
            elif row["generated"]:
                notes.append(f"column {name} is generated")
            elif row["default_value"] is not None:
                notes.append(f"column {name} has a default ({row['default_value']})")
        return out

    def _constraints(self, literal: str, catalog: str) -> dict[str, list[Constraint]]:
        rows = self.runner.query(
            "SELECT con.conrelid::text AS oid, con.conname AS name,"
            " con.contype::text AS kind,"
            " pg_get_expr(con.conbin, con.conrelid) AS expression,"
            " (SELECT string_agg(a.attname, ',' ORDER BY k.ord)"
            "   FROM unnest(con.conkey) WITH ORDINALITY k(num, ord)"
            "   JOIN pg_attribute a ON a.attrelid = con.conrelid AND a.attnum = k.num)"
            "   AS columns,"
            " rn.nspname || '.' || rc.relname AS referenced,"
            " (SELECT string_agg(a.attname, ',' ORDER BY k.ord)"
            "   FROM unnest(con.confkey) WITH ORDINALITY k(num, ord)"
            "   JOIN pg_attribute a ON a.attrelid = con.confrelid AND a.attnum = k.num)"
            "   AS referenced_columns"
            " FROM pg_constraint con"
            " JOIN pg_class c ON c.oid = con.conrelid"
            " JOIN pg_namespace n ON n.oid = c.relnamespace"
            " LEFT JOIN pg_class rc ON rc.oid = con.confrelid"
            " LEFT JOIN pg_namespace rn ON rn.oid = rc.relnamespace"
            f" WHERE n.nspname = {literal} AND con.contype IN ('p', 'c', 'f')"
            " ORDER BY con.conrelid, con.conname"
        )
        out: dict[str, list[Constraint]] = {}
        for row in rows:
            listed = out.setdefault(str(row["oid"]), [])
            columns = (
                tuple(str(row["columns"] or "").split(",")) if row["columns"] else ()
            )
            match row["kind"]:
                case "p":
                    listed.append(PrimaryKey(columns, str(row["name"])))
                case "c":
                    listed.append(
                        Check(str(row["name"]), _unwrap(str(row["expression"])))
                    )
                case "f":
                    referenced = tuple(str(row["referenced_columns"] or "").split(","))
                    listed.append(
                        ForeignKey(
                            columns,
                            f"{catalog}.{row['referenced']}",
                            referenced,
                            str(row["name"]),
                        )
                    )
        return out

    def _grants(self, literal: str) -> dict[str, dict[str, list[str]]]:
        rows = self.runner.query(
            "SELECT c.oid::text AS oid,"
            " CASE WHEN g.grantee = 0 THEN 'PUBLIC' ELSE pg_get_userbyid(g.grantee) END"
            "   AS principal,"
            " g.privilege_type AS privilege"
            " FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace,"
            " LATERAL aclexplode(c.relacl) g"
            f" WHERE n.nspname = {literal} AND c.relkind IN ('r', 'p')"
        )
        out: dict[str, dict[str, list[str]]] = {}
        for row in rows:
            held = out.setdefault(str(row["oid"]), {})
            held.setdefault(str(row["principal"]), []).append(str(row["privilege"]))
        return out

    def _policies(self, literal: str) -> dict[str, list[tuple[str, str | None]]]:
        rows = self.runner.query(
            "SELECT p.polrelid::text AS oid, p.polname AS name,"
            " pg_get_expr(p.polqual, p.polrelid) AS using_expression"
            " FROM pg_policy p"
            " JOIN pg_class c ON c.oid = p.polrelid"
            " JOIN pg_namespace n ON n.oid = c.relnamespace"
            f" WHERE n.nspname = {literal}"
        )
        out: dict[str, list[tuple[str, str | None]]] = {}
        for row in rows:
            out.setdefault(str(row["oid"]), []).append(
                (str(row["name"]), row["using_expression"])
            )
        return out

    def _extras(self, literal: str) -> dict[str, list[str]]:
        """What a table has that stevin doesn't model: indexes beyond its keys,
        and triggers."""
        rows = self.runner.query(
            "SELECT i.indrelid::text AS oid, 'index ' || ic.relname AS what"
            " FROM pg_index i"
            " JOIN pg_class ic ON ic.oid = i.indexrelid"
            " JOIN pg_class c ON c.oid = i.indrelid"
            " JOIN pg_namespace n ON n.oid = c.relnamespace"
            f" WHERE n.nspname = {literal} AND NOT i.indisprimary"
            " AND NOT EXISTS (SELECT 1 FROM pg_constraint con"
            "   WHERE con.conindid = i.indexrelid)"
            " UNION ALL"
            " SELECT t.tgrelid::text, 'trigger ' || t.tgname"
            " FROM pg_trigger t"
            " JOIN pg_class c ON c.oid = t.tgrelid"
            " JOIN pg_namespace n ON n.oid = c.relnamespace"
            f" WHERE n.nspname = {literal} AND NOT t.tgisinternal"
            " ORDER BY 1, 2"
        )
        out: dict[str, list[str]] = {}
        for row in rows:
            out.setdefault(str(row["oid"]), []).append(str(row["what"]))
        return out


_CALL = re.compile(r"^\s*([\w\".]+)\s*\((.*)\)\s*$", re.DOTALL)


def _row_filter(
    policies: list[tuple[str, str | None]], catalog: str
) -> tuple[RowFilter | None, list[str]]:
    """stevin's policy as a row filter, and every other policy as a note."""
    row_filter: RowFilter | None = None
    notes: list[str] = []
    for name, expression in policies:
        if name != ROW_FILTER_POLICY:
            notes.append(f"row-level security policy {name}")
            continue
        match = _CALL.match(expression or "")
        if match is None:
            notes.append(f"row-level security policy {name} ({expression})")
            continue
        function = match.group(1).replace('"', "")
        if function.count(".") == 1:
            function = f"{catalog}.{function}"
        arguments = tuple(
            part.strip().strip('"') for part in match.group(2).split(",") if part.strip()
        )
        row_filter = RowFilter(function, arguments)
    return row_filter, notes


def _unwrap(expression: str) -> str:
    """A check as a spec would write it.

    `pg_get_expr` wraps it in parentheses and spells out the casts Postgres
    added itself: `amount >= 0` comes back as `(amount >= (0)::numeric)`, and
    `country = 'NL'` on a varchar as `((country)::text = 'NL'::text)`. Those
    casts are taken off — on a literal always, on a column when it is to text —
    so a check stevin wrote reads back as it was written. One the spec writes
    with such a cast itself would compare unequal: said in its rule.
    """
    text = expression.strip()
    try:
        parsed = sqlglot.parse_one(text, read="postgres")
    except (ParseError, TokenError):
        parsed = None
    if parsed is not None and not isinstance(parsed, exp.Command):
        # A node replaced is not walked into again, so the walk is repeated
        # until nothing changes: `((0)::numeric)` takes two.
        for _ in range(8):
            before = parsed.sql()
            parsed = parsed.transform(_implicit_cast_removed)
            if parsed.sql() == before:
                break
        text = parsed.sql(dialect="databricks")
    while text.startswith("(") and text.endswith(")") and _balanced(text[1:-1]):
        text = text[1:-1].strip()
    return text


def _implicit_cast_removed(node: exp.Expression) -> exp.Expression:
    """One of Postgres' own spellings taken back to what a spec writes: an
    implicit cast, `x = ANY (ARRAY[…])` for `x IN (…)`, and the parentheses it
    puts round every predicate (never round an AND or an OR, where they mean
    something)."""
    if isinstance(node, exp.Cast):
        inner = node.this
        while isinstance(inner, exp.Paren):
            inner = inner.this
        if isinstance(inner, exp.Literal):
            return inner
        if isinstance(inner, exp.Column) and node.to.is_type(
            exp.DataType.Type.TEXT, exp.DataType.Type.VARCHAR
        ):
            return inner
    if isinstance(node, exp.EQ) and isinstance(node.expression, exp.Any):
        listed = node.expression.this
        while isinstance(listed, exp.Paren):
            listed = listed.this
        if isinstance(listed, exp.Array):
            return exp.In(this=node.this, expressions=list(listed.expressions))
    if isinstance(node, exp.Paren) and not isinstance(node.this, exp.Connector):
        return node.this
    return node


def _balanced(text: str) -> bool:
    depth = 0
    for char in text:
        depth += {"(": 1, ")": -1}.get(char, 0)
        if depth < 0:
            return False
    return depth == 0


def _split(name: str) -> tuple[str, str, str]:
    parts = name.split(".")
    if len(parts) != 3:
        raise IntrospectionError(f"expected database.schema.table, got {name!r}")
    return parts[0], parts[1], parts[2]


def _as_int(value: object) -> int | None:
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return None
