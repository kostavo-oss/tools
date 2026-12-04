"""Types and names as Postgres spells them.

A spec keeps one vocabulary — `string`, `bigint`, `timestamp`, `decimal(18,2)` —
and this module says what each is in Postgres, and back. Postgres' own names
(`uuid`, `jsonb`, `text`, `timestamptz`) may be written in a spec for a
Postgres target too; they pass through as they are.

Pure: no connection, no I/O.

https://www.postgresql.org/docs/current/datatype.html
"""

from __future__ import annotations

from stevin.errors import StevinError
from stevin.formerly import MANAGED_PROPERTY
from stevin.model.types import (
    Array,
    Char,
    DataType,
    Decimal,
    Map,
    Primitive,
    Struct,
    Varchar,
)

#: What stevin writes on the row type of a table it made: its ownership marker.
MARKER = f"{MANAGED_PROPERTY}=true"

#: The one row-level security policy stevin writes: a spec's `row_filter`.
ROW_FILTER_POLICY = "stevin_row_filter"

#: Postgres' table privileges, as `aclexplode` names them.
#: https://www.postgresql.org/docs/current/ddl-priv.html
TABLE_PRIVILEGES: tuple[str, ...] = (
    "SELECT",
    "INSERT",
    "UPDATE",
    "DELETE",
    "TRUNCATE",
    "REFERENCES",
    "TRIGGER",
    # Postgres 17 and later: VACUUM, ANALYZE, REINDEX and the like. Lakebase runs
    # 16, 17 and 18; on 16 a grant of it is refused by the database.
    # https://www.postgresql.org/docs/17/ddl-priv.html
    "MAINTAIN",
)


class UnsupportedOnPostgres(StevinError):
    """A spec asks for something a Postgres target cannot have."""


#: A spec's type -> the Postgres type it is created as.
#: `timestamp` is an instant in Unity Catalog, so it is `timestamptz` here;
#: `timestamp_ntz` is the wall-clock one. `tinyint` has no Postgres type of its
#: own and is the smallest integer there is.
TO_POSTGRES: dict[str, str] = {
    "boolean": "boolean",
    "tinyint": "smallint",
    "smallint": "smallint",
    "int": "integer",
    "bigint": "bigint",
    "float": "real",
    "double": "double precision",
    "string": "text",
    "binary": "bytea",
    "date": "date",
    "timestamp": "timestamp with time zone",
    "timestamp_ntz": "timestamp without time zone",
}

#: What `format_type()` says -> the spec's name for it. The inverse of
#: `TO_POSTGRES`, except that `smallint` reads back as `smallint`.
FROM_POSTGRES: dict[str, str] = {
    "boolean": "boolean",
    "smallint": "smallint",
    "integer": "int",
    "bigint": "bigint",
    "real": "float",
    "double precision": "double",
    "text": "string",
    "bytea": "binary",
    "date": "date",
    "timestamp with time zone": "timestamp",
    "timestamp without time zone": "timestamp_ntz",
}

#: The Postgres types a spec may name as they are, and their spellings.
NATIVE: dict[str, str] = {
    "uuid": "uuid",
    "json": "json",
    "jsonb": "jsonb",
    "timestamptz": "timestamp with time zone",
    "inet": "inet",
    "time": "time without time zone",
    "interval": "interval",
}


def pg_quote_ident(name: str) -> str:
    """Double-quote one identifier. Always quotes — never conditionally."""
    if not name:
        raise ValueError("identifier cannot be empty")
    return '"' + name.replace('"', '""') + '"'


def pg_quote_literal(value: str) -> str:
    """A string literal, with its quotes doubled."""
    return "'" + value.replace("'", "''") + "'"


def pg_relation(name: str) -> str:
    """`schema.table` of a `database.schema.table` name, quoted.

    The database is the connection's: Postgres reaches one at a time.
    """
    parts = name.split(".")
    if len(parts) != 3:
        raise ValueError(f"expected database.schema.table, got {name!r}")
    return f"{pg_quote_ident(parts[1])}.{pg_quote_ident(parts[2])}"


def pg_type(data_type: DataType) -> str:
    """The Postgres spelling of a spec's type.

    Raises `UnsupportedOnPostgres` for a nested type: a struct or a map has no
    one Postgres column type, and choosing `jsonb` quietly would make a table
    the spec does not describe.
    """
    match data_type:
        case Primitive(name=name):
            if name in TO_POSTGRES:
                return TO_POSTGRES[name]
            if name in NATIVE:
                return NATIVE[name]
            if name in {"variant", "void"}:
                raise UnsupportedOnPostgres(
                    f"{name} has no Postgres type; use jsonb for semi-structured data"
                )
            # A Postgres type stevin doesn't list (`citext`, `numrange`, …): the
            # database is the judge of whether it exists.
            return name
        case Decimal(precision=precision, scale=scale):
            return f"numeric({precision},{scale})"
        case Varchar(length=length):
            return f"character varying({length})"
        case Char(length=length):
            return f"character({length})"
        case Array(element=element):
            return f"{pg_type(element)}[]"
        case Map() | Struct():
            raise UnsupportedOnPostgres(
                "a struct or a map has no Postgres column type; write the column as jsonb"
            )
    raise UnsupportedOnPostgres(f"unknown type {data_type!r}")  # pragma: no cover


def from_pg_type(formatted: str) -> DataType:
    """A spec's type for what `format_type(atttypid, atttypmod)` returns.

    Reading back what `pg_type` wrote gives the type that was written, so a
    table stevin made never differs from its spec by spelling alone.
    """
    text = formatted.strip().lower()
    if text.endswith("[]"):
        return Array(from_pg_type(text[:-2]))
    if text in FROM_POSTGRES:
        return Primitive(FROM_POSTGRES[text])
    if text.startswith("numeric(") and text.endswith(")"):
        precision, _, scale = text[len("numeric(") : -1].partition(",")
        return Decimal(int(precision), int(scale or 0))
    if text == "numeric":
        # Unconstrained: any precision. The closest a spec can say.
        return Primitive("numeric")
    for prefix, kind in (("character varying(", Varchar), ("character(", Char)):
        if text.startswith(prefix) and text.endswith(")"):
            return kind(int(text[len(prefix) : -1]))
    for name, spelled in NATIVE.items():
        if text == spelled:
            return Primitive(name if name != "timestamptz" else "timestamp")
    return Primitive(text)


#: Type changes Postgres makes without rewriting the table or its indexes:
#: a longer varchar, varchar to text, a wider numeric of the same scale.
#: https://www.postgresql.org/docs/current/sql-altertable.html#SQL-ALTERTABLE-NOTES
def changes_in_place(before: DataType, after: DataType) -> bool:
    """Whether `ALTER COLUMN … TYPE` from `before` to `after` skips the rewrite."""
    match before, after:
        case Varchar(length=old), Varchar(length=new):
            return new >= old
        case Varchar(), Primitive(name="string"):
            return True
        case Decimal(precision=p1, scale=s1), Decimal(precision=p2, scale=s2):
            return s1 == s2 and p2 >= p1
        case Decimal(), Primitive(name="numeric"):
            return True
    return False
