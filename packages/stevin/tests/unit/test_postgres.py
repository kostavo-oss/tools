"""A Postgres target — Lakebase or any other — behind the same specs.

Offline: the types both ways, the steps the Postgres planner writes and the
risks it gives them, what a spec may not ask of Postgres, how a check
expression reads back, and what the loader does differently for a Postgres
target. That Postgres agrees is `tests/postgres/`, against a real database.
"""

from __future__ import annotations

import textwrap
from pathlib import Path
from typing import Any

import pytest

from stevin.differ import diff, ownership
from stevin.introspect import LiveTable
from stevin.loader import SpecError, load_spec, load_spec_text
from stevin.model.plan import TableDiff, TableFacts
from stevin.model.table import Check, Grant, PrimaryKey, RowFilter, Table
from stevin.model.types import Decimal, Field, Mask, Primitive, Struct, Varchar
from stevin.postgres.connect import prepare
from stevin.postgres.introspect import PostgresIntrospector, _unwrap
from stevin.postgres.planner import build_postgres_plan, normalise_privileges
from stevin.postgres.types import (
    MARKER,
    UnsupportedOnPostgres,
    changes_in_place,
    from_pg_type,
    pg_quote_ident,
    pg_relation,
    pg_type,
)

NAME = "platform.app.sessions"


def table(*columns: Field, **kwargs: Any) -> Table:
    return Table(name=NAME, columns=columns, **kwargs)


def plan_for(desired: Table, live: Table | None, *, schema_exists: bool = True):
    # as planning does: the claim first, then what differs
    changes = (*ownership(desired, live), *diff(desired, live))
    facts = TableFacts(NAME, exists=live is not None, schema_exists=schema_exists)
    return build_postgres_plan(
        [TableDiff(NAME, changes, facts, desired=desired, live=live)],
        target="lakebase",
        tool_version="test",
        spec_hash="s",
        state_fingerprint="f",
    )


def managed(live: Table) -> Table:
    return Table(
        name=live.name,
        columns=live.columns,
        constraints=live.constraints,
        grants=live.grants,
        row_filter=live.row_filter,
        properties=(("deltaplan.managed", "true"),),
    )


# -- types -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("spec", "postgres"),
    [
        (Primitive("string"), "text"),
        (Primitive("bigint"), "bigint"),
        (Primitive("int"), "integer"),
        (Primitive("double"), "double precision"),
        (Primitive("timestamp"), "timestamp with time zone"),
        (Primitive("timestamp_ntz"), "timestamp without time zone"),
        (Primitive("uuid"), "uuid"),
        (Primitive("jsonb"), "jsonb"),
        (Decimal(18, 2), "numeric(18,2)"),
        (Varchar(2), "character varying(2)"),
    ],
)
def test_a_type_reads_back_as_it_was_written(spec, postgres) -> None:
    # RULES.md: PG-2.
    assert pg_type(spec) == postgres
    assert from_pg_type(postgres) == spec


def test_a_nested_type_is_refused_rather_than_made_jsonb() -> None:
    # RULES.md: PG-1.
    with pytest.raises(UnsupportedOnPostgres, match="jsonb"):
        pg_type(Struct((Field("a", Primitive("int")),)))


def test_every_identifier_is_double_quoted() -> None:
    # RULES.md: PG-5.
    assert pg_quote_ident('we"ird') == '"we""ird"'
    assert pg_relation("platform.app.Orders") == '"app"."Orders"'
    plan = plan_for(table(Field("id", Primitive("int"))), None)
    for step in plan.steps:
        assert "`" not in (step.sql or "")


# -- what a spec may ask -----------------------------------------------------


def test_what_only_unity_catalog_has_is_refused_all_at_once() -> None:
    # RULES.md: PG-1.
    spec = table(
        Field("email", Primitive("string"), mask=Mask("platform.sec.mask_email")),
        Field("a", Primitive("int"), tags=(("pii", "x"),)),
        cluster_by=("a",),
    )
    with pytest.raises(UnsupportedOnPostgres) as raised:
        prepare([spec])
    message = str(raised.value)
    assert "column masks" in message
    assert "column tags" in message
    assert "cluster_by" in message


def test_modify_means_insert_update_and_delete() -> None:
    # RULES.md: PG-1.
    assert normalise_privileges(["select", "MODIFY"]) == (
        "DELETE",
        "INSERT",
        "SELECT",
        "UPDATE",
    )
    (prepared,) = prepare(
        [table(Field("a", Primitive("int")), grants=(Grant("svc", ("MODIFY",)),))]
    )
    assert isinstance(prepared, Table)
    assert prepared.grants == (Grant("svc", ("DELETE", "INSERT", "UPDATE")),)


# -- the steps ---------------------------------------------------------------


def test_a_new_table_is_created_and_marked_in_its_schema() -> None:
    # RULES.md: PG-3.
    spec = table(
        Field("id", Primitive("uuid"), nullable=False),
        Field("amount", Decimal(18, 2)),
        constraints=(PrimaryKey(("id",)), Check("positive", "amount >= 0")),
    )
    plan = plan_for(spec, None, schema_exists=False)
    first, create = plan.steps[0], plan.steps[1]
    assert first.sql == 'CREATE SCHEMA IF NOT EXISTS "app"'
    assert create.sql is not None
    assert '"id" uuid NOT NULL' in create.sql
    assert 'CONSTRAINT "sessions_pkey" PRIMARY KEY ("id")' in create.sql
    assert f'COMMENT ON TYPE "app"."sessions" IS \'{MARKER}\'' in create.sql


def test_a_table_without_the_marker_is_claimed_only_by_its_owner() -> None:
    # RULES.md: PG-3.
    live = table(Field("id", Primitive("int")))
    plan = plan_for(table(Field("id", Primitive("int"))), live)
    (claim,) = plan.steps
    assert claim.title == "Claim the table"
    assert claim.precheck is not None and "pg_has_role" in claim.precheck
    assert claim.refusal is not None and "owner" in claim.refusal


def test_a_type_change_postgres_makes_in_place_is_meta() -> None:
    # RULES.md: PG-4.
    assert changes_in_place(Varchar(2), Varchar(10))
    assert changes_in_place(Decimal(18, 2), Decimal(20, 2))
    assert not changes_in_place(Decimal(18, 2), Decimal(18, 4))
    live = managed(table(Field("amount", Decimal(18, 2))))
    (step,) = plan_for(table(Field("amount", Decimal(20, 2))), live).steps
    assert step.risk == "meta"
    assert step.warnings == ()


def test_a_rewrite_says_it_locks_the_table() -> None:
    # RULES.md: PG-4.
    live = managed(table(Field("at", Primitive("timestamp"))))
    (step,) = plan_for(table(Field("at", Primitive("timestamp_ntz"))), live).steps
    assert step.risk == "rewrite"
    assert any("ACCESS EXCLUSIVE" in warning for warning in step.warnings)
    assert step.sql is not None and "USING" in step.sql


def test_not_null_on_rows_without_a_value_is_refused_before_it_runs() -> None:
    # RULES.md: PG-4.
    live = managed(table(Field("id", Primitive("int"))))
    added = table(
        Field("id", Primitive("int")),
        Field("device", Primitive("string"), nullable=False),
    )
    steps = plan_for(added, live).steps
    assert [s.title for s in steps] == ["ADD COLUMN device", "SET NOT NULL on device"]
    assert (
        steps[1].precheck == 'SELECT EXISTS (SELECT 1 FROM "app"."sessions") AS blocked'
    )
    tightened = table(Field("id", Primitive("int"), nullable=False))
    (step,) = plan_for(tightened, live).steps
    assert step.precheck is not None and '"id" IS NULL' in step.precheck


def test_a_new_check_refuses_rows_that_break_it() -> None:
    # RULES.md: PG-4.
    live = managed(table(Field("amount", Primitive("int"))))
    spec = table(
        Field("amount", Primitive("int")), constraints=(Check("positive", "amount >= 0"),)
    )
    (step,) = plan_for(spec, live).steps
    assert step.precheck is not None and "WHERE NOT (amount >= 0)" in step.precheck


def test_dropping_a_column_is_destructive() -> None:
    # RULES.md: PG-4.
    live = managed(table(Field("id", Primitive("int")), Field("old", Primitive("int"))))
    (step,) = plan_for(table(Field("id", Primitive("int"))), live).steps
    assert step.risk == "destructive"


def test_a_row_filter_is_one_policy_that_filters_reads_not_inserts() -> None:
    # RULES.md: PG-6.
    spec = table(
        Field("country", Primitive("string")),
        row_filter=RowFilter("platform.governance.only_own", ("country",)),
    )
    live = managed(table(Field("country", Primitive("string"))))
    (step,) = plan_for(spec, live).steps
    assert step.sql is not None
    assert "ENABLE ROW LEVEL SECURITY" in step.sql
    assert 'CREATE POLICY "stevin_row_filter"' in step.sql
    assert 'USING ("governance"."only_own"("country")) WITH CHECK (true)' in step.sql
    assert step.precheck is not None and "pg_proc" in step.precheck


def test_a_step_counts_its_change_across_the_plan() -> None:
    # RULES.md: PG-3.
    one = managed(table(Field("a", Primitive("int"))))
    other_name = "platform.app.other"
    other = Table(other_name, (Field("b", Primitive("int")),), properties=one.properties)
    diffs = [
        TableDiff(
            NAME,
            diff(table(Field("a", Primitive("bigint"))), one),
            TableFacts(NAME),
            live=one,
        ),
        TableDiff(
            other_name,
            diff(Table(other_name, (Field("b", Primitive("bigint")),)), other),
            TableFacts(other_name),
            live=other,
        ),
    ]
    plan = build_postgres_plan(
        diffs, target="t", tool_version="v", spec_hash="s", state_fingerprint="f"
    )
    assert [step.change for step in plan.steps] == [0, 1]


# -- reading -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("printed", "written"),
    [
        ("(amount >= (0)::numeric)", "amount >= 0"),
        ("((country)::text = 'NL'::text)", "country = 'NL'"),
        (
            "((tier IS NULL) OR (tier = ANY (ARRAY['free'::text, 'plus'::text])))",
            "tier IS NULL OR tier IN ('free', 'plus')",
        ),
        ("((a > 0) AND ((b < 1) OR (c = 2)))", "a > 0 AND (b < 1 OR c = 2)"),
    ],
)
def test_a_check_reads_back_as_a_spec_writes_it(printed: str, written: str) -> None:
    # RULES.md: PG-2.
    assert _unwrap(printed) == written


class _Rows:
    """Answers each catalog query by a word only it has."""

    def __init__(self, answers: dict[str, list[dict[str, str | None]]]) -> None:
        self.answers = answers
        self.asked: list[str] = []

    def query(self, statement: str):
        self.asked.append(statement)
        for key, rows in self.answers.items():
            if key in statement:
                return tuple(rows)
        raise AssertionError(f"unexpected query: {statement[:80]}")


def test_the_marker_and_the_policy_are_read_back_into_the_model() -> None:
    # RULES.md: PG-3, PG-6.
    rows = _Rows(
        {
            "FROM pg_namespace WHERE": [{"present": "1"}],
            "c.relkind::text AS kind": [
                {
                    "oid": "1",
                    "name": "sessions",
                    "comment": None,
                    "marker": MARKER,
                    "owner": "dbt",
                    "rls": "true",
                    "kind": "r",
                    "size": "8192",
                }
            ],
            "FROM pg_attribute a": [
                {
                    "oid": "1",
                    "name": "country",
                    "type": "text",
                    "not_null": "true",
                    "comment": None,
                    "identity": "",
                    "generated": "",
                    "default_value": None,
                }
            ],
            "FROM pg_constraint con": [],
            "aclexplode": [
                {"oid": "1", "principal": "dbt", "privilege": "SELECT"},
                {"oid": "1", "principal": "analysts", "privilege": "SELECT"},
            ],
            "FROM pg_policy p": [
                {
                    "oid": "1",
                    "name": "stevin_row_filter",
                    "using_expression": "governance.f(country)",
                },
                {"oid": "1", "name": "someone_elses", "using_expression": "true"},
            ],
            "FROM pg_index i": [],
        }
    )
    live = PostgresIntrospector(rows, database="platform").schema("platform", "app")
    found = live.get(NAME)
    assert isinstance(found, LiveTable)
    assert found.table.managed
    assert found.table.grants == (Grant("analysts", ("SELECT",)),)
    assert found.table.row_filter == RowFilter("platform.governance.f", ("country",))
    assert "row-level security policy someone_elses" in found.unmodelled


def test_another_database_is_refused() -> None:
    # RULES.md: PG-1.
    reader = PostgresIntrospector(_Rows({}), database="platform")
    with pytest.raises(Exception, match="one database at a time"):
        reader.schema("other", "app")


# -- the loader --------------------------------------------------------------

GRANTING = """\
table: platform.app.sessions
columns:
  - {name: id, type: uuid}
grants:
  - {principal: svc, privileges: [SELECT, INSERT]}
"""


def test_postgres_privileges_are_taken_only_for_a_postgres_target(tmp_path: Path) -> None:
    # RULES.md: PG-1.
    path = tmp_path / "t.yml"
    loaded = load_spec_text(GRANTING, path, engine="postgres")
    assert isinstance(loaded, Table)
    assert loaded.grants == (Grant("svc", ("SELECT", "INSERT")),)
    with pytest.raises(SpecError, match="unknown privilege 'INSERT'"):
        load_spec_text(GRANTING, path)


CONTRACT = """\
apiVersion: v3.1.0
kind: DataContract
id: 7c1e2f9a-0b44-4d2e-8a11-3e5f6a7b8c90
name: customers
version: 1.0.0
status: active
schema:
  - name: customers
    properties:
      - {name: customer_id, logicalType: string, physicalType: uuid, primaryKey: true}
      - {name: email, logicalType: string, classification: pii}
"""


def test_a_contract_reads_for_postgres_without_its_tags(tmp_path: Path) -> None:
    # RULES.md: PG-7.
    (tmp_path / "customers.odcs.yaml").write_text(CONTRACT, encoding="utf-8")
    spec = tmp_path / "customers.yml"
    spec.write_text(
        textwrap.dedent(
            """\
            table: platform.app.customers
            from_contract: customers.odcs.yaml
            """
        ),
        encoding="utf-8",
    )
    on_postgres = load_spec(spec, engine="postgres")
    assert isinstance(on_postgres, Table)
    by_name = {column.name: column for column in on_postgres.columns}
    assert by_name["customer_id"].type == Primitive("uuid")
    assert by_name["email"].tags == ()
    assert any("classifications on email" in note for note in on_postgres.contract_notes)
    prepare([on_postgres])  # nothing left that Postgres can't have

    on_databricks = load_spec(spec)
    assert isinstance(on_databricks, Table)
    by_name = {column.name: column for column in on_databricks.columns}
    assert by_name["customer_id"].type == Primitive("string")
    assert by_name["email"].tags != ()


# -- Lakebase through the workspace --------------------------------------------


def test_a_lakebase_target_is_a_postgres_one(tmp_path: Path) -> None:
    # RULES.md: PG-8.
    from stevin.loader import Lakebase, Project

    (tmp_path / "stevin.yml").write_text(
        textwrap.dedent(
            """\
            targets:
              shop:
                default: true
                lakebase:
                  endpoint: projects/shop/branches/production/endpoints/primary
            """
        ),
        encoding="utf-8",
    )
    target = Project.load(tmp_path / "stevin.yml").target("shop")
    assert target.engine == "postgres"
    assert target.lakebase == Lakebase(
        endpoint="projects/shop/branches/production/endpoints/primary"
    )


@pytest.mark.parametrize(
    "lakebase",
    [
        "{}",
        "{endpoint: projects/a/branches/b/endpoints/c, instance: shop}",
        "{instance: shop, color: blue}",
    ],
)
def test_lakebase_names_one_endpoint_or_one_instance(
    tmp_path: Path, lakebase: str
) -> None:
    # RULES.md: PG-8.
    from stevin.loader import Project

    (tmp_path / "stevin.yml").write_text(
        f"targets:\n  shop:\n    lakebase: {lakebase}\n", encoding="utf-8"
    )
    with pytest.raises(SpecError):
        Project.load(tmp_path / "stevin.yml")


class _Workspace:
    """Answers what `lakebase_settings` asks of a workspace client."""

    def __init__(self, host: str | None = "ep.database.example.com") -> None:
        from types import SimpleNamespace as NS

        self.asked: list[tuple[str, object]] = []
        hosts = NS(host=host)
        credential = NS(token="tok-123")

        def get_endpoint(name: str):
            self.asked.append(("get_endpoint", name))
            return NS(status=NS(hosts=hosts))

        def endpoint_credential(endpoint: str):
            self.asked.append(("credential", endpoint))
            return credential

        def get_instance(name: str):
            self.asked.append(("get_instance", name))
            return NS(read_write_dns=host)

        def instance_credential(*, instance_names: list[str], request_id: str):
            self.asked.append(("credential", tuple(instance_names)))
            assert request_id
            return credential

        self.postgres = NS(
            get_endpoint=get_endpoint, generate_database_credential=endpoint_credential
        )
        self.database = NS(
            get_database_instance=get_instance,
            generate_database_credential=instance_credential,
        )
        self.current_user = NS(me=lambda: NS(user_name="me@example.com"))


def test_lakebase_host_user_and_token_come_from_the_workspace() -> None:
    # RULES.md: PG-8.
    from stevin.loader import Lakebase
    from stevin.postgres.connect import lakebase_settings

    workspace = _Workspace()
    name = "projects/shop/branches/production/endpoints/primary"
    settings = lakebase_settings(Lakebase(endpoint=name, database="shop"), workspace)
    assert settings == {
        "host": "ep.database.example.com",
        "user": "me@example.com",
        "password": "tok-123",
        "dbname": "shop",
        "sslmode": "require",
    }
    assert ("credential", name) in workspace.asked

    provisioned = _Workspace()
    settings = lakebase_settings(Lakebase(instance="shop"), provisioned)
    assert settings["dbname"] == "databricks_postgres"
    assert ("credential", ("shop",)) in provisioned.asked


def test_a_lakebase_endpoint_without_a_host_is_said() -> None:
    # RULES.md: PG-8.
    from stevin.connect import NotConnected
    from stevin.loader import Lakebase
    from stevin.postgres.connect import lakebase_settings

    with pytest.raises(NotConnected, match="no host"):
        lakebase_settings(Lakebase(instance="shop"), _Workspace(host=None))
