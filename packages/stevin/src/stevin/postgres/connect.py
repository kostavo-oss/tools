"""How stevin reaches a Postgres database, and what a spec may ask of one.

The connection follows libpq: `PGHOST`, `PGPORT`, `PGDATABASE`, `PGUSER`,
`PGPASSWORD`, `PGSSLMODE`, or a `PGSERVICE` entry. For Lakebase the password is
an OAuth token, from `databricks database generate-database-credential`, and
the user is the identity it was made for.
https://www.postgresql.org/docs/current/libpq-envars.html
https://docs.databricks.com/aws/en/oltp/instances/authentication

Every statement runs in autocommit: one step is one transaction, so a step
that is several statements — a row filter's three — happens whole or not at all.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from stevin.connect import NotConnected
from stevin.errors import StevinError
from stevin.introspect import Row
from stevin.manage import EVERYTHING, Manage
from stevin.model.table import Table
from stevin.model.view import Relation
from stevin.postgres.introspect import PostgresIntrospector
from stevin.postgres.planner import normalise_privileges
from stevin.postgres.types import TABLE_PRIVILEGES, UnsupportedOnPostgres, pg_type

if TYPE_CHECKING:
    from stevin.loader import Target


class PostgresRunner:
    """Runs one statement at a time, in autocommit, and returns its rows."""

    def __init__(self, conninfo: str = "", **kwargs: Any) -> None:
        try:
            import psycopg
        except ImportError as error:  # pragma: no cover - depends on the install
            raise NotConnected(
                "a Postgres target needs psycopg: install stevin[postgres]"
            ) from error
        try:
            self._conn = psycopg.connect(conninfo, autocommit=True, **kwargs)
        except psycopg.Error as error:
            raise NotConnected(f"couldn't connect to Postgres: {error}") from error

    @property
    def database(self) -> str:
        return str(self._conn.info.dbname)

    def query(self, statement: str) -> tuple[Row, ...]:
        with self._conn.cursor() as cursor:
            cursor.execute(statement.encode())
            if cursor.description is None:
                return ()
            names = [column.name for column in cursor.description]
            return tuple(
                {name: _text(value) for name, value in zip(names, row, strict=True)}
                for row in cursor.fetchall()
            )

    def close(self) -> None:
        self._conn.close()


def _text(value: object) -> str | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


class PostgresConnection:
    """A Postgres database, answering what `stevin.Connection` answers."""

    engine = "postgres"

    def __init__(self, *, runner: Any = None, conninfo: str = "") -> None:
        self._runner = runner if runner is not None else PostgresRunner(conninfo)
        self.database: str = getattr(self._runner, "database", "")

    @classmethod
    def from_target(cls, target: Target, **_: object) -> PostgresConnection:
        return cls()

    @property
    def runner(self) -> Any:
        return self._runner

    def patient(self) -> Any:
        return self._runner

    def introspector(
        self, manage: Manage = EVERYTHING, parallel: int = 8
    ) -> PostgresIntrospector:
        del parallel
        return PostgresIntrospector(self._runner, manage, self.database)

    def __repr__(self) -> str:
        return f"PostgresConnection(database={self.database!r})"


def prepare(relations: Sequence[Relation]) -> list[Relation]:
    """The specs as a Postgres target reads them, or every reason it can't.

    Grants are spelled as Postgres spells them (`MODIFY` is INSERT, UPDATE and
    DELETE), so one spec reads the same on both engines. What only Unity
    Catalog has — tags, masks, clustering, Delta properties — is refused, all
    of it at once, rather than planned as something it is not.
    """
    problems: list[str] = []
    prepared: list[Relation] = []
    for relation in relations:
        if not isinstance(relation, Table):
            problems.append(
                f"{relation.name}: a {type(relation).__name__.lower()} spec is not "
                "supported on Postgres yet"
            )
            continue
        problems.extend(_unsupported(relation))
        grants = []
        for grant in relation.grants:
            privileges = normalise_privileges(grant.privileges)
            unknown = sorted(set(privileges) - set(TABLE_PRIVILEGES))
            if unknown:
                problems.append(
                    f"{relation.name}: {', '.join(unknown)} is not a Postgres table "
                    "privilege "
                    f"(they are {', '.join(TABLE_PRIVILEGES)}, MODIFY and ALL PRIVILEGES)"
                )
            grants.append(replace(grant, privileges=privileges))
        prepared.append(replace(relation, grants=tuple(grants)))
    if problems:
        raise UnsupportedOnPostgres(
            "these specs ask for what a Postgres target can't have:\n"
            + "\n".join(f"  {problem}" for problem in problems)
        )
    return prepared


def _unsupported(table: Table) -> list[str]:
    name = table.name
    found: list[str] = []
    if len(name.split(".")) != 3:
        found.append(f"{name}: name it database.schema.table")
    checks: Mapping[str, object] = {
        "tags": table.tags,
        "properties": table.properties,
        "cluster_by": table.cluster_by or table.cluster_auto,
        "partitioned_by": table.partitioned_by,
        "seed": table.seed,
    }
    found.extend(
        f"{name}: {key} is Unity Catalog's" for key, value in checks.items() if value
    )
    for column in table.columns:
        where = f"{name}.{column.name}"
        if column.tags:
            found.append(f"{where}: column tags are Unity Catalog's")
        if column.mask is not None:
            found.append(f"{where}: Postgres has no column masks; expose a view instead")
        if column.identity or column.generated or column.default:
            found.append(
                f"{where}: identity, generated and default are not supported yet"
            )
        try:
            pg_type(column.type)
        except StevinError as error:
            found.append(f"{where}: {error}")
    return found
