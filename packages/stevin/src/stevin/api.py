"""The verbs, for a program that runs stevin as part of something larger.

Each one is what a command does, minus the arguments and the printing:

```python
project  = stevin.Project.find()
resolved = project.resolve(project.target("prod"))
conn     = stevin.Connection.from_target(resolved)

plan = stevin.plan(project, resolved, conn)
if not plan.empty and not plan.is_destructive:
    run = stevin.apply(plan, conn, project=project, target=resolved)
```

The plan comes back as the same frozen `Plan` the CLI renders, so a host can
summarise it, save it, send it somewhere else and apply it there. Everything
here raises `StevinError` and nothing else on purpose.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from fnmatch import fnmatch

from stevin.adopt import Adoption
from stevin.connect import Connection
from stevin.executor import ExecutionResult, Executor, Status
from stevin.history import DeltaHistory, HistoryStore, NoHistory
from stevin.introspect import LiveSchema
from stevin.loader import (
    Diagnostic,
    Project,
    SpecError,
    Specs,
    Target,
    owned_diagnostics,
    shared_names,
    unreferenced_functions,
)
from stevin.manage import EVERYTHING, Manage
from stevin.model.access import Access
from stevin.model.plan import Plan, Step
from stevin.model.table import Table
from stevin.model.view import Relation, View
from stevin.model.volume import Volume
from stevin.owned import DBT, OwnedError, Owners, dbt_refusal, is_dlt_schema
from stevin.planner import build_plan
from stevin.planning import PlanningError, cycles, plan_tables
from stevin.probes import Result
from stevin.review import review


def plan(
    project: Project,
    target: Target,
    connection: Connection,
    *,
    select: Callable[[str], bool] | Sequence[str] | str | None = None,
    check_order: bool = False,
    clone: bool = False,
    parallel: int = 8,
    specs: Specs | None = None,
) -> Plan:
    """What stevin would do to make the live objects match the specs.

    `select` narrows it to some of them, the way `--select` does: a name from
    its last part up to all three — `orders`, `sales.orders`,
    `dev.sales.orders` — or a pattern like `sales.*`, one or several, in any
    case. One that matches no spec raises `PlanningError`; a typo is not an
    empty plan. A predicate over full names is taken as it is.
    `check_order` also compares column order; `clone` takes a zero-copy backup
    of every table a risky step is about to touch.

    `specs` is for a caller that has already read them — to lint them first,
    say — so they aren't read twice.

    Raises `SpecErrors` if a spec can't be read, `SpecError` if a key of
    `owned_elsewhere` or `schemas` has no one name for this target,
    `PlanningError` if the specs
    can't be planned together — two files describing one name, a function spec
    that no mask or row filter names — and `IntrospectionError` if the
    workspace can't be read.
    """
    specs = specs if specs is not None else project.load_specs(target)
    owners = project.owners(target)
    # Read before the workspace is: a `schemas:` key with no one name for this
    # target is an error at the key, never a schema in the target's mode.
    modes = project.modes(target)
    # Two files for one name, a function spec nothing masks or filters with, a
    # spec for dbt's table: refused here rather than in `plan_tables`, which has
    # no files to name — and before `select`, which must not hide any of them.
    refused = (
        *shared_names(specs.files),
        *unreferenced_functions(specs.files),
        *(d for d in owned_diagnostics(specs.files, owners) if d.severity == "error"),
    )
    if refused:
        raise PlanningError("\n".join(f"{d.where}: {d.message}" for d in refused))
    chosen = _selector(select, [relation.name for relation in specs.relations])
    relations = list(specs.relations)
    build = build_plan
    if target.engine == "postgres":
        # here, not at the top: a Databricks-only install has no psycopg
        from stevin.postgres.connect import prepare
        from stevin.postgres.planner import build_postgres_plan

        if clone:
            raise PlanningError(
                "--clone makes a Delta shallow clone, and a Postgres target has none"
            )
        relations = prepare(relations)
        build = build_postgres_plan
    made = plan_tables(
        relations,
        connection.introspector(project.manage, parallel),
        target=target.name,
        tool_version=package_version(),
        mode_for=lambda schema: modes.get(schema.lower(), target.mode),
        check_order=check_order,
        clone=clone,
        select=chosen,
        owned_elsewhere=target.owned_by_the_bundle(),
        manage=project.manage,
        owners=owners,
        build=build,
    )
    # What a reviewer should look at, by the project's rules and each spec's
    # `nolint:` (stevin.review). Part of the plan, so a plan file carries them.
    nolint = {
        relation.name: relation.nolint
        for relation in relations
        if isinstance(relation, Table) and relation.nolint
    }
    return replace(made, findings=review(made, dict(project.review), nolint))


def drift(
    project: Project,
    target: Target,
    connection: Connection,
    *,
    select: Callable[[str], bool] | Sequence[str] | str | None = None,
    parallel: int = 8,
) -> Plan:
    """The plan that would be made right now — for asking whether anything moved.

    Same work as `plan`; the name is the question. An empty plan means the
    workspace matches the specs. What a host does about a plan that isn't
    empty — fail a build, open a pull request, page someone — is its own
    business.
    """
    return plan(project, target, connection, select=select, parallel=parallel)


def access(
    connection: Connection,
    table: str,
    *,
    parallel: int = 8,
) -> Access:
    """Who may see `catalog.schema.table`, and through what. Reads; writes nothing.

    What comes back is the privileges granted on the table and the ones it
    inherits, each with the schema or catalog it is granted on; what narrows a
    read — the table's row filter, its column masks and the ABAC policies in
    scope; and the owner.

    It lists what is granted and what is in scope (`stevin.model.access.LIMITS`
    says the rest): it does not evaluate a policy's condition for a given
    reader, does not resolve who is in a group, cannot run a query as someone
    else, and leaves out `USE CATALOG` and `USE SCHEMA`.

    It takes no `manage`. What a project hands to another tool is what stevin
    doesn't plan or change there; this changes nothing, and shows what is true
    of the table whoever put it there. So grants and policies are always asked
    for. A workspace that refuses to list policies doesn't fail it: the result
    says why (`policies_unread`) and holds the rest.

    Raises `AccessError` for a name that isn't a table in this workspace, and
    `IntrospectionError` if the workspace can't be read.
    """
    from stevin.access import read

    return read(connection.introspector(EVERYTHING, parallel), table)


def validate(project: Project, target: Target) -> tuple[Diagnostic, ...]:
    """Lint every spec, without a workspace. Raises `SpecErrors` if one can't
    be read; what parses but is wrong comes back as diagnostics — and so does
    what is wrong between specs: two files for one name, objects in a cycle."""
    specs = project.load_specs(target)
    try:
        owners: Owners | None = project.owners(target)
        about_owners: tuple[Diagnostic, ...] = ()
    except OwnedError as error:
        # The manifest can't be read: said once, where the project file is.
        owners = None
        about_owners = (Diagnostic("error", str(error), str(project.root)),)
    except SpecError as error:
        # An `owned_elsewhere` key that has no one name for this target.
        owners = None
        about_owners = (Diagnostic("error", error.message, str(error.loc)),)
    try:
        project.modes(target)
        about_modes: tuple[Diagnostic, ...] = ()
    except SpecError as error:
        # A `schemas:` key that has no one name for this target.
        about_modes = (Diagnostic("error", error.message, str(error.loc)),)
    return (
        *specs.diagnostics,
        *cycles(specs.files),
        *about_owners,
        *about_modes,
        *owned_diagnostics(specs.files, owners),
    )


@dataclass(frozen=True, slots=True)
class Listed:
    """One object a spec describes, and whether it is in the workspace.

    `kind` is `table`, `view`, `function`, `schema` or `volume`. `exists` is
    whether an object of that kind is there under that name: nothing is said
    about whether it matches its spec, which is what a plan is for.
    """

    name: str
    kind: str
    exists: bool


def listing(
    project: Project,
    target: Target,
    connection: Connection,
    *,
    select: Callable[[str], bool] | Sequence[str] | str | None = None,
    specs: Specs | None = None,
    parallel: int = 8,
) -> tuple[Listed, ...]:
    """The objects the specs describe for a target, and whether each exists.

    It reads and writes nothing. It diffs nothing either: each schema the specs
    name gets the light read a plan gives the tables it does not describe, with
    no `SHOW CREATE TABLE` and no policies, and the answer is one line per
    spec, in the order the specs were found. `select` narrows it as it does for
    `plan`.

    Raises `SpecErrors` if a spec can't be read, `PlanningError` for a name
    that is not `catalog.schema.name` or a selection that matches no spec, and
    `IntrospectionError` if the workspace can't be read.
    """
    specs = specs if specs is not None else project.load_specs(target)
    relations = specs.relations
    chosen = _selector(select, [relation.name for relation in relations])
    if chosen is not None:
        relations = tuple(r for r in relations if chosen(r.name))
    reader = connection.introspector(project.manage.without_policies(), parallel)
    schemas: dict[tuple[str, str], LiveSchema] = {}
    listed: list[Listed] = []
    for relation in relations:
        kind = kind_of(relation)
        if len(relation.parts) != (2 if kind == "schema" else 3):
            raise PlanningError(
                f"name {relation.name!r} must be "
                + ("catalog.schema" if kind == "schema" else "catalog.schema.name")
            )
        key = (relation.parts[0], relation.parts[1])
        if key not in schemas:
            # No table is read in full: whether it is there is all that is asked.
            schemas[key] = reader.schema(*key, full=())
        found = schemas[key]
        exists = found.exists and (
            kind == "schema" or found.relation(relation.name, kind) is not None
        )
        listed.append(Listed(relation.name, kind, exists))
    return tuple(listed)


def apply(
    plan: Plan,
    connection: Connection,
    *,
    project: Project | None = None,
    target: Target | None = None,
    history: HistoryStore | None = None,
    allow_destructive: bool = False,
    observer: Callable[[Step, Status, str | None], None] | None = None,
) -> ExecutionResult:
    """Run a plan, and record what it did.

    `observer` is told about each step as it resolves — and, while one runs,
    every half minute with status `running` and how long it has been going, so
    a long rewrite is never silence. Ctrl-C while a step runs asks the
    warehouse to cancel the statement before the `KeyboardInterrupt` reaches
    you, and the run is left resumable. From stevin's own runner the interrupt
    is a `stevin.introspect.Interrupted`, which says whether the statement was
    cancelled — it can't be when the interrupt comes before the warehouse has
    answered with the statement's id, and may then still be running.

    The run is written to the project's `history_schema`, unless a host passes
    its own `history` — `MemoryHistory` for a test, its own store otherwise. A
    project with no `history_schema` records nothing and takes no lock; the
    result still says what ran, and `run.restore_points` names the version each
    risky step could be put back to.

    Raises `StalePlan` if the live objects have moved since the plan was made,
    `DestructiveRefused` if it would destroy something and `allow_destructive`
    says nothing, `CannotRun` (`stevin.executor`) if it holds a step without
    SQL, `ExecutionError` for anything else that stops it. A step that
    fails once it is running doesn't raise: the result says which one, so the
    rest of the run is on record.
    """
    store = history if history is not None else history_for(project, target, connection)
    executor = Executor(
        # A step takes as long as it takes; only a read has a budget.
        runner=connection.patient(),
        # The same reading of live state the plan was made with: anything
        # else and the two disagree by what the project handed over.
        introspector=connection.introspector(plan.manage),
        history=store,
        observer=observer or (lambda *_: None),
    )
    return executor.apply(plan, allow_destructive=allow_destructive)


def verify(
    connection: Connection,
    where: str,
    *,
    principal: str = "account users",
    slow: bool = False,
    undrop: bool = True,
    create_policy: bool = False,
    keep: bool = False,
    observer: Callable[[Result], None] | None = None,
) -> tuple[Result, ...]:
    """Settle the Databricks behaviour stevin relies on, in this workspace.

    Unlike everything else here that reads, this one writes: it makes a scratch
    schema, makes tables, views and functions in it, and drops the schema with
    everything in it. `where` is the `catalog.schema` to make — it must not
    already exist — or just a catalog, and stevin names the schema itself.

    Each probe comes back as a `Result`: `held`, `differed` (this workspace does
    something else, and `result.probe.matters` says what that costs), or
    `unknown` (it couldn't be carried out at all). `observer` is called with
    each as it finishes, because a run takes a while.

    `slow` includes the probes that start a Databricks pipeline; `undrop`
    includes the one that needs a second schema which keeps what it drops.
    `create_policy` includes the probes that create an ABAC policy on a scratch
    table of their own, read it back and drop it: without it no policy is
    written, and how a policy reads back here stays unsettled.
    `keep` leaves the schemas behind to look at.

    Raises `StevinError` if the scratch schema can't be made — a probe that
    fails is a result, not an exception.
    """
    from contextlib import ExitStack

    from stevin import probes

    catalog = where.partition(".")[0]
    results: list[Result] = []
    with ExitStack() as stack:
        schema = stack.enter_context(probes.scratch(connection.runner, where, keep=keep))
        made: list[str] = []

        def recoverable() -> str:
            # Made only if a probe asks: a schema that keeps what it drops holds
            # the metastore's table quota for its whole recovery period.
            if not made:
                made.append(
                    stack.enter_context(
                        probes.scratch(
                            connection.runner, catalog, keeps_dropped=True, keep=keep
                        )
                    )
                )
            return made[0]

        bench = probes.Bench(
            runner=connection.runner,
            introspector=connection.introspector(),
            schema=schema,
            principal=principal,
            recoverable=recoverable if undrop else None,
        )
        picked = probes.chosen(
            slow=slow, keeps_dropped=undrop, creates_policy=create_policy
        )
        for result in probes.run(bench, picked):
            if observer is not None:
                observer(result)
            results.append(result)
    return tuple(results)


def adopt(
    project: Project,
    target: Target,
    connection: Connection,
    *,
    select: Callable[[str], bool] | Sequence[str] | str | None = None,
    specs: Specs | None = None,
    parallel: int = 8,
) -> tuple[Adoption, ...]:
    """Rewrite specs to say what is live — drift, back into the files.

    The other direction from `apply`: nothing in the workspace is touched, and
    what comes back is the new text of each spec whose live object has moved,
    with what changed in it. **Nothing is written** — call `adoption.write()`,
    or show the text and let someone decide.

    `select` narrows it to some of the specs, as it does for `plan`; without
    one, every spec the project has is considered, and only the ones that moved
    come back.

    Raises `CannotAdopt` for a spec no file edit can express — a `.sql` spec, or
    a live object of a different kind — `PlanningError` for a selection that
    matches no spec, and `IntrospectionError` if the workspace can't be read.
    """
    from stevin.adopt import adopt as adopt_spec
    from stevin.planning import live_schemas

    specs = specs if specs is not None else project.load_specs(target)
    chosen = _selector(select, [one.table.name for one in specs.files])
    loaded = [one for one in specs.files if chosen is None or chosen(one.table.name)]
    if not loaded:
        return ()
    schemas = live_schemas(
        [one.table for one in loaded],
        connection.introspector(project.manage.without_policies(), parallel),
    )
    adoptions: list[Adoption] = []
    for one in loaded:
        catalog, schema = one.table.parts[0], one.table.parts[1]
        live = schemas[(catalog, schema)].relation(one.table.name, kind_of(one.table))
        if live is None:
            continue  # nothing live to adopt: that is a create, and `apply` does it
        adoption = adopt_spec(
            one,
            live,
            variables=target.variables_map(),
            unresolved=target.unresolved_map(),
            manage=project.manage,
        )
        # An unchanged file with something still planned is worth handing back:
        # a seed's rows are the file's own, and nobody should have to guess why
        # the plan isn't empty.
        if adoption.changed or adoption.remaining:
            adoptions.append(adoption)
    return tuple(adoptions)


def kind_of(relation: Relation) -> str:
    """What a relation is, in the word `LiveSchema.relation` takes."""
    from stevin.model.function import Function
    from stevin.model.schema import Schema
    from stevin.model.view import View

    if isinstance(relation, View):
        return "view"
    if isinstance(relation, Function):
        return "function"
    if isinstance(relation, Volume):
        return "volume"
    if isinstance(relation, Schema):
        return "schema"
    return "table"


def is_stale(plan: Plan, connection: Connection) -> bool:
    """Whether the live objects have moved since this plan was made.

    `apply` refuses a stale plan; this asks first, the same way, so a host can
    plan again before it puts a question to a person. A plan another version
    of stevin saved is stale too, though no table moved.
    """
    from stevin import executor

    return executor.is_stale(plan, connection.introspector(plan.manage))


def history_for(
    project: Project | None, target: Target | None, connection: Connection
) -> HistoryStore:
    """Where this project records what `apply` did — or `NoHistory`.

    A project that names a `history_schema` gets Delta tables in it: a lock, a
    resume and a record of every run. One that names none gets `NoHistory`,
    which keeps nothing and locks nothing; stevin's own state lives on the
    tables themselves either way. A host that wants to insist on a record
    checks `project.history_schema_for(target)` and says so itself.
    """
    if project is None or target is None:
        return NoHistory()
    if getattr(connection, "engine", "databricks") == "postgres":
        # The history tables are Delta tables. Not kept yet for Postgres: a run
        # there records nothing and takes no lock, as without a history schema.
        return NoHistory()
    schema = project.history_schema_for(target)
    if not schema:
        return NoHistory()
    return DeltaHistory(connection.runner, schema)


def _selector(
    select: Callable[[str], bool] | Sequence[str] | str | None,
    names: Sequence[str],
) -> Callable[[str], bool] | None:
    """What a selection means — here and on the command line, which hands its
    `--select` over as it was typed.

    A name counts from its last part up to all three — `orders`,
    `sales.orders`, `dev.sales.orders` — a pattern is a shell's (`sales.*`),
    and neither minds case. One that matches none of `names` is an error, not
    an empty plan. A predicate is the caller's own idea of a match, and is
    taken as it is.
    """
    if select is None:
        return None
    if isinstance(select, str):
        select = [select]
    if not isinstance(select, Sequence):
        return select
    wanted = [pattern.lower() for pattern in select]

    def matches(name: str, pattern: str) -> bool:
        parts = name.lower().split(".")
        return any(
            fnmatch(".".join(parts[start:]), pattern) for start in range(len(parts))
        )

    for pattern in wanted:
        if not any(matches(name, pattern) for name in names):
            raise PlanningError(f"the selection {pattern!r} matches no spec")
    return lambda name: any(matches(name, pattern) for pattern in wanted)


def package_version() -> str:
    """The installed version of stevin, recorded in every plan it makes."""
    from importlib.metadata import PackageNotFoundError
    from importlib.metadata import version as installed

    try:
        return installed("stevin")
    except PackageNotFoundError:  # pragma: no cover - only outside an install
        return "unknown"


@dataclass(frozen=True, slots=True)
class ImportedSchema:
    """What `import_schema` found: specs to write, and what it left alone.

    Iterating gives the specs, which is what most callers want; `skipped` says
    what in the schema stevin doesn't manage and why, so a host can tell
    someone rather than leave them wondering.
    """

    specs: tuple[ImportedSpec, ...] = ()
    skipped: tuple[tuple[str, str], ...] = ()

    def __iter__(self) -> Iterator[ImportedSpec]:
        return iter(self.specs)

    def __len__(self) -> int:
        return len(self.specs)


@dataclass(frozen=True, slots=True)
class ImportedSpec:
    """One spec `import` would write, and what it is about.

    `filename` is what the CLI calls the file; a host that keeps specs
    somewhere else can ignore it and use `relation.name`.
    """

    filename: str
    text: str
    relation: Relation


def import_schema(
    connection: Connection,
    schema: str,
    *,
    manage: Manage = EVERYTHING,
    catalog_variable: str | None = None,
    owned_elsewhere: Mapping[str, str] | None = None,
    spec_format: str = "yaml",
    parallel: int = 8,
    owners: Owners | None = None,
) -> ImportedSchema:
    """Specs for what already exists in `catalog.schema`, as text.

    Nothing is written: a host decides where these go, whether that is a
    directory, a pull request or a review screen. The schema's own spec comes
    first when it has anything to say, then tables, views, the functions their
    masks and row filters name, and volumes. Any other SQL function is listed
    as skipped: a function spec is only for a mask or a row filter.

    Owners are left out — an owner is usually a person's email, and rarely the
    same in two workspaces — as is anything `manage` hands to another tool, and
    anything an Asset Bundle declares (`owned_elsewhere`, which
    `target.owned_by_the_bundle()` gives you). `catalog_variable` writes the
    catalog as `${name}`, so one spec serves every target.

    `owners` (`project.owners(target)`) says whose tables are whose. dbt's are
    skipped and said to be dbt's; a dlt pipeline's — known by the `_dlt_*`
    tables beside them — and any other owner's get a governance-only spec,
    with the tags, grants, masks and row filter they carry and nothing about
    their shape, or are skipped when they carry none.

    Raises `IntrospectionError` if the schema can't be read.
    """
    from stevin.loader import dump_spec
    from stevin.sqlspec import dump_sql_spec, sql_cannot_say

    catalog, _, name = schema.partition(".")
    if not name or "." in name:
        raise PlanningError(f"a schema is named catalog.schema, not {schema!r}")
    reader = connection.introspector(manage.without_policies(), parallel)
    live = reader.schema(catalog, name)
    owned = {key.lower(): value for key, value in (owned_elsewhere or {}).items()}

    def written(relation: Relation, stem: str) -> ImportedSpec:
        reason = sql_cannot_say(relation) if spec_format == "sql" else None
        if spec_format == "sql" and reason is None:
            return ImportedSpec(
                f"{stem}.sql",
                dump_sql_spec(relation, catalog_variable=catalog_variable),
                relation,
            )
        return ImportedSpec(
            f"{stem}.yml",
            dump_spec(relation, catalog_variable=catalog_variable, manage=manage),
            relation,
        )

    specs: list[ImportedSpec] = []
    definition = replace(live.definition, owner=None) if live.definition else None
    if (
        definition is not None
        and definition.name.lower() not in owned
        and (definition.comment or definition.tags or definition.grants)
    ):
        specs.append(written(definition, "_schema"))

    named: set[str] = set()
    for entry in live.tables:
        named.update(c.mask.function for c in entry.table.columns if c.mask)
        if entry.table.row_filter is not None:
            named.add(entry.table.row_filter.function)
    functions = [f for f in live.functions if f.name.lower() in named]
    skipped = [
        *live.skipped,
        *(
            (f.name, "a SQL function no column mask or row filter here names")
            for f in live.functions
            if f.name.lower() not in named
        ),
    ]

    dlt = is_dlt_schema(entry.table.name for entry in live.tables)

    def owner_of(name: str) -> str | None:
        found = owners.owner_of(name) if owners else None
        return found if found is not None or not dlt else "dlt"

    seen: set[str] = set()
    for relation in (
        *(entry.table for entry in live.tables),
        *live.views,
        *functions,
        *live.volumes,
    ):
        if relation.name.lower() in owned:
            continue
        owner = owner_of(relation.name) if isinstance(relation, Table | View) else None
        if owner == DBT:
            skipped.append((relation.name, dbt_refusal(relation.name)))
            continue
        if owner is not None:
            if not isinstance(relation, Table):
                skipped.append((relation.name, f"{owner}'s"))
                continue
            relation = relation.governance_spec()
            if not (
                relation.tags
                or relation.grants
                or relation.row_filter
                or relation.governed_columns
            ):
                skipped.append((relation.name, f"{owner}'s, with nothing to govern"))
                continue
        stem = relation.short_name
        if stem in seen:
            # Functions and volumes don't share a namespace with tables, so one
            # may have a table's name; its file then says what it is.
            stem = f"{stem}.{'volume' if isinstance(relation, Volume) else 'function'}"
        seen.add(stem)
        specs.append(written(replace(relation, owner=None), stem))
    return ImportedSchema(tuple(specs), tuple(skipped))
