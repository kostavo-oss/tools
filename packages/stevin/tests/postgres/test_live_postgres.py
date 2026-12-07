"""Postgres agrees with what stevin plans for it.

Against a real Postgres — a local one, or a Lakebase instance — and only when
`STEVIN_POSTGRES_TEST` says which: a libpq connection string to a database this
suite may make and drop schemas in, as a role that may create them. The other
settings come from libpq's environment as usual. Without it every test here is
skipped, so `pytest tests/unit` and CI never reach a database.

Each test makes its own schema, `stevin_test_<random>`, and drops it after.
Roles named in grants must exist: the suite makes `stevin_test_reader` if it
can, and skips the access test if it can't.
"""

from __future__ import annotations

import os
import textwrap
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest

import stevin
from stevin.executor import DestructiveRefused

DSN = os.environ.get("STEVIN_POSTGRES_TEST")
pytestmark = pytest.mark.skipif(DSN is None, reason="STEVIN_POSTGRES_TEST is not set")


@pytest.fixture
def connection() -> Iterator[object]:
    from stevin.postgres.connect import PostgresConnection

    conn = PostgresConnection(conninfo=DSN or "")
    yield conn
    conn.runner.close()


@pytest.fixture
def schema(connection) -> Iterator[str]:
    name = f"stevin_test_{uuid.uuid4().hex[:8]}"
    yield name
    connection.runner.query("ROLLBACK")  # a test that failed inside BEGIN
    connection.runner.query(f'DROP SCHEMA IF EXISTS "{name}" CASCADE')


def project(tmp_path: Path, database: str, schema: str, *specs: str) -> stevin.Project:
    (tmp_path / "tables").mkdir(exist_ok=True)
    (tmp_path / "stevin.yml").write_text(
        textwrap.dedent(
            f"""\
            specs: [tables]
            targets:
              pg:
                engine: postgres
                mode: strict
                default: true
                vars: {{db: {database}, schema: {schema}}}
            """
        ),
        encoding="utf-8",
    )
    for spec in (tmp_path / "tables").glob("*.yml"):
        spec.unlink()
    for index, text in enumerate(specs):
        (tmp_path / "tables" / f"t{index}.yml").write_text(
            textwrap.dedent(text), encoding="utf-8"
        )
    return stevin.Project.load(tmp_path / "stevin.yml")


def plan_and_apply(found: stevin.Project, connection, **kwargs):
    target = found.target("pg")
    plan = stevin.plan(found, target, connection)
    result = stevin.apply(plan, connection, project=found, target=target, **kwargs)
    return plan, result


SESSIONS = """\
table: ${db}.${schema}.sessions
comment: App sessions
columns:
  - {name: id, type: uuid, nullable: false}
  - {name: amount, type: "decimal(18,2)"}
  - {name: started_at, type: timestamp}
constraints:
  - primary_key: [id]
  - check: {name: positive, expression: "amount >= 0"}
"""


def test_a_table_is_made_and_a_second_plan_is_empty(tmp_path, connection, schema) -> None:
    # RULES.md: PG-2, PG-3.
    found = project(tmp_path, connection.database, schema, SESSIONS)
    _, result = plan_and_apply(found, connection)
    assert result.ok
    again = stevin.plan(found, found.target("pg"), connection)
    assert again.steps == ()


def test_postgres_refuses_what_the_precheck_said_it_would(
    tmp_path, connection, schema
) -> None:
    # RULES.md: PG-4.
    found = project(tmp_path, connection.database, schema, SESSIONS)
    plan_and_apply(found, connection)
    connection.runner.query(
        f'INSERT INTO "{schema}".sessions VALUES (gen_random_uuid(), 1, now())'
    )
    grown = SESSIONS.replace(
        "  - {name: started_at, type: timestamp}\n",
        "  - {name: started_at, type: timestamp}\n"
        "  - {name: device, type: string, nullable: false}\n",
    )
    found = project(tmp_path, connection.database, schema, grown)
    _, result = plan_and_apply(found, connection)
    assert not result.ok
    assert "refused before running" in (result.error or "")


def test_a_rewrite_runs_and_a_drop_needs_its_flag(tmp_path, connection, schema) -> None:
    # RULES.md: PG-4.
    found = project(tmp_path, connection.database, schema, SESSIONS)
    plan_and_apply(found, connection)
    changed = (
        SESSIONS.replace("type: timestamp}", "type: timestamp_ntz}")
        .replace('  - {name: amount, type: "decimal(18,2)"}\n', "")
        .replace('  - check: {name: positive, expression: "amount >= 0"}\n', "")
    )
    found = project(tmp_path, connection.database, schema, changed)
    with pytest.raises(DestructiveRefused):
        plan_and_apply(found, connection)
    plan, result = plan_and_apply(found, connection, allow_destructive=True)
    assert result.ok
    assert {step.risk for step in plan.steps} >= {"rewrite", "destructive"}


def test_a_row_filter_filters_reads(tmp_path, connection, schema) -> None:
    # RULES.md: PG-6.
    run = connection.runner.query
    try:
        run(
            "DO $$ BEGIN CREATE ROLE stevin_test_reader; "
            "EXCEPTION WHEN duplicate_object THEN NULL; END $$"
        )
        # to read as it: Postgres 16 gives the creator of a role no membership
        run("GRANT stevin_test_reader TO current_user")
    except Exception as error:  # noqa: BLE001 - not every test role may create roles
        pytest.skip(f"can't make a role to read with: {error}")
    run(f'CREATE SCHEMA "{schema}"')
    run(
        f'CREATE FUNCTION "{schema}".only_nl(country text) RETURNS boolean '
        "LANGUAGE sql STABLE AS $$ SELECT country = 'NL' $$"
    )
    spec = """\
    table: ${db}.${schema}.orders
    columns:
      - {name: country, type: string}
    grants:
      - {principal: stevin_test_reader, privileges: [SELECT]}
    row_filter:
      function: ${db}.${schema}.only_nl
      columns: [country]
    """
    found = project(tmp_path, connection.database, schema, spec)
    _, result = plan_and_apply(found, connection)
    assert result.ok
    run(f"INSERT INTO \"{schema}\".orders VALUES ('NL'), ('BE')")
    run(f'GRANT USAGE ON SCHEMA "{schema}" TO stevin_test_reader')
    run("BEGIN")
    run("SET LOCAL ROLE stevin_test_reader")
    rows = run(f"SELECT string_agg(country, ',') AS seen FROM \"{schema}\".orders")
    run("COMMIT")
    assert rows[0]["seen"] == "NL"
    assert stevin.plan(found, found.target("pg"), connection).steps == ()
