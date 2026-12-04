"""YAML in, model out.

This is where the project file and the spec files are read, and the only place
that validates a spec. Everything downstream can assume a well-formed model.
How the modules fit together, and which of them change a workspace, is in
`docs/how-it-works.md`.

Specs are read through the YAML *node* tree rather than plain `safe_load`, so
every error can point at the file, line and column it came from, and unknown keys
are caught where they were written.
"""

from __future__ import annotations

import csv
import io
import re
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Literal, TypeAlias

import yaml
from yaml.nodes import MappingNode, Node, ScalarNode, SequenceNode

from stevin import formerly
from stevin.bundle import (
    WAREHOUSE_VARIABLE,
    Bundle,
    BundleError,
    BundleResource,
    BundleTarget,
    ask_cli,
    read_bundle,
)
from stevin.contract import (
    ROLES_KEY,
    ContractError,
    read_contract,
    role_grants,
    role_names,
)
from stevin.errors import StevinError
from stevin.manage import ASPECT_OF, EVERYTHING, MANAGEABLE, Manage, strip
from stevin.model.function import Function, Parameter
from stevin.model.plan import Severity as ReviewSeverity
from stevin.model.schema import Schema
from stevin.model.table import (
    MAINTAINED_PROPERTIES,
    MANAGED_PROPERTY,
    PREREQUISITE_PROPERTIES,
    Check,
    Constraint,
    ForeignKey,
    Grant,
    PrimaryKey,
    RowFilter,
    Seed,
    Table,
    is_bookkeeping,
    is_platform_default,
)
from stevin.model.types import (
    Array,
    Char,
    Column,
    DataType,
    Decimal,
    Field,
    GovernedColumn,
    Identity,
    Map,
    Mask,
    Primitive,
    Struct,
    Varchar,
    render_type,
    seed_literal,
)
from stevin.model.view import Relation, View
from stevin.model.volume import Volume
from stevin.owned import (
    DBT,
    Owners,
    combined,
    dbt_refusal,
    read_manifest,
)
from stevin.review import CODES, SEVERITIES
from stevin.sql import (
    FUNCTION_PRIVILEGES,
    POSTGRES_TABLE_PRIVILEGES,
    SCHEMA_PRIVILEGES,
    TABLE_PRIVILEGES,
    VOLUME_PRIVILEGES,
    privilege_sql,
    referenced_columns,
)
from stevin.typeparser import TypeParseError, parse_type

SPEC_SUFFIXES = (".yml", ".yaml", ".sql")
CONFIG_NAMES = ("stevin.yml", "stevin.yaml")
#: Every name a project file is found under: today's, then the ones it had
#: before the rename (`formerly`), so a project doesn't stop at an upgrade.
FOUND_AS = (*CONFIG_NAMES, *formerly.CONFIG_NAMES)
#: `${name}`, or `${var.name}` — the spelling a bundle uses for the same thing.
#: Dotted names are a bundle's resources: `${resources.schemas.sales.name}`.
VARIABLE = re.compile(
    r"\$\{(?:var\.)?([A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*)\}"
)

#: Why a bundle's unknowns stay unknown to `validate`, which runs nothing.
NOT_ASKED = "`validate` reads the bundle file and doesn't ask the Databricks CLI"

Mode: TypeAlias = Literal["additive", "strict"]
Engine: TypeAlias = Literal["databricks", "postgres"]
Severity: TypeAlias = Literal["error", "warning"]


@dataclass(frozen=True, slots=True)
class Loc:
    """Where in a file something was written."""

    file: Path
    line: int  # 1-based
    column: int  # 1-based

    def __str__(self) -> str:
        # Forward slashes everywhere: a message reads the same on Windows as in
        # the docs, and every editor and terminal there takes them.
        return f"{self.file.as_posix()}:{self.line}:{self.column}"


class SpecError(StevinError):
    """A spec that doesn't hold up. Always carries a location."""

    def __init__(self, message: str, loc: Loc) -> None:
        self.message = message
        self.loc = loc
        super().__init__(f"{loc}: {message}")


class SpecErrors(StevinError):
    """Every spec that couldn't be read, not just the first one.

    A host shows them all at once, with `file:line:column` on each, so one run
    tells someone everything they have to fix.
    """

    def __init__(self, errors: Sequence[SpecError]) -> None:
        self.errors = tuple(errors)
        super().__init__("\n".join(str(error) for error in self.errors))


@dataclass(frozen=True, slots=True)
class Specs:
    """The specs of a project, read for one target.

    `relations` are the objects to plan with, in the order the files were
    found. `diagnostics` is what linting them said — every severity — and
    `errors` the ones that stop a plan.
    """

    files: tuple[LoadedSpec, ...] = ()
    diagnostics: tuple[Diagnostic, ...] = ()

    @property
    def relations(self) -> tuple[Relation, ...]:
        return tuple(spec.table for spec in self.files)

    @property
    def errors(self) -> tuple[Diagnostic, ...]:
        return tuple(d for d in self.diagnostics if d.severity == "error")

    def __iter__(self) -> Iterator[LoadedSpec]:
        return iter(self.files)

    def __len__(self) -> int:
        return len(self.files)


@dataclass(frozen=True, slots=True)
class Diagnostic:
    """Something `validate` wants to say about a spec that parsed."""

    severity: Severity
    message: str
    where: str

    def __str__(self) -> str:
        return f"{self.where}: {self.severity}: {self.message}"


@dataclass(frozen=True, slots=True)
class Lakebase:
    """Which Lakebase database a Postgres target is: stevin asks the workspace
    for its host and a fresh OAuth token, so nothing has to be exported first.

    `endpoint` names a Lakebase Autoscaling compute endpoint
    (`projects/<p>/branches/<b>/endpoints/<e>`); `instance` a Lakebase
    Provisioned instance. One of the two.
    https://docs.databricks.com/aws/en/oltp/
    """

    endpoint: str | None = None
    instance: str | None = None
    #: The Postgres database; Lakebase makes `databricks_postgres` for you.
    database: str = "databricks_postgres"


@dataclass(frozen=True, slots=True)
class Target:
    """A named deployment: which workspace, and what the specs are rendered with.

    `profile` names a `~/.databrickscfg` profile, because dev and prod are
    usually different workspaces; without one, `host` (from a bundle) or the
    Databricks SDK's own defaults apply (environment variables, then the DEFAULT
    profile).

    From a bundle, `unresolved` holds the variables that have no value without
    a workspace, with the reason, and `warehouse_lookup` the name of a warehouse
    to find once connected.
    """

    name: str
    variables: tuple[tuple[str, str], ...] = ()
    warehouse_id: str | None = None
    mode: Mode = "additive"
    profile: str | None = None
    host: str | None = None
    unresolved: tuple[tuple[str, str], ...] = ()
    warehouse_lookup: str | None = None
    #: The catalogs, schemas and volumes a bundle declares: a spec may name one,
    #: and stevin leaves the object itself to the bundle.
    resources: tuple[BundleResource, ...] = ()
    #: What the target is: a Databricks workspace, or a Postgres database —
    #: Lakebase or any other — reached through libpq (`stevin.postgres`).
    engine: Engine = "databricks"
    #: A Lakebase database to connect to through the workspace, for a Postgres
    #: target; without it a Postgres target uses libpq's environment.
    lakebase: Lakebase | None = None

    def variables_map(self) -> dict[str, str]:
        """The target's variables, and what a bundle's resources are called —
        `${resources.schemas.sales.name}`, the bundle's own spelling."""
        references: dict[str, str] = {}
        for resource in self.resources:
            references |= resource.references()
        return references | dict(self.variables)

    def owned_by_the_bundle(self) -> dict[str, str]:
        """Full name -> what declares it, for every object the bundle owns."""
        return {
            resource.full_name.lower(): f"{resource.singular} {resource.key!r}"
            for resource in self.resources
            if resource.full_name is not None
        }

    def unresolved_map(self) -> dict[str, str]:
        return dict(self.unresolved)


@dataclass(frozen=True, slots=True)
class Project:
    """A `stevin.yml` and the specs it points at.

    `history_schema` and the keys of `schema_modes` are kept as written, `${var}`
    and all, and resolved per target — the same project serves every catalog.
    """

    root: Path
    spec_paths: tuple[Path, ...]
    targets: tuple[Target, ...]
    history_schema: str | None = None
    schema_modes: tuple[tuple[str, Mode], ...] = ()
    #: Where each of those keys was written, for a message about one of them.
    schema_modes_locs: tuple[tuple[str, Loc], ...] = ()
    #: The target to use when none is named: the only one, or the one marked
    #: `default: true` here or in the bundle.
    default_target: str | None = None
    bundle: Path | None = None
    #: What this project leaves to another tool.
    manage: Manage = EVERYTHING
    #: The targets as `stevin.yml` itself declared them, kept so a bundle
    #: target can be merged again when the Databricks CLI answers for it.
    own_targets: tuple[Target, ...] = ()
    #: `owned_elsewhere:` as written — `catalog.schema.table` patterns, `*` for
    #: any part, `${var}` and all — and who owns what they cover.
    owned_elsewhere: tuple[tuple[str, str], ...] = ()
    #: Where each of those keys was written, for a message about one of them.
    owned_elsewhere_locs: tuple[tuple[str, Loc], ...] = ()
    #: `dbt: manifest:` — where dbt wrote `manifest.json`, so what dbt builds is
    #: dbt's. Read when a plan is made, not when the project is.
    dbt_manifest: Path | None = None
    #: `contract_roles:` as written, `${var}` and all: a role a data contract
    #: names, to the principals it means. None when the file has no such key,
    #: which is not the same as an empty one: without the key no role is read.
    contract_roles: tuple[tuple[str, tuple[str, ...]], ...] | None = None
    #: Where each role was written, for a message about one of them.
    contract_roles_locs: tuple[tuple[str, Loc], ...] = ()
    #: `review:` — a severity per review code (`stevin.review`).
    review: tuple[tuple[str, ReviewSeverity], ...] = ()

    @classmethod
    def load(cls, path: Path | str, environ: Mapping[str, str] | None = None) -> Project:
        """Read a `stevin.yml`. Raises `SpecError` if it can't be read.

        `environ` supplies a bundle's `BUNDLE_VAR_<name>` overrides; without it
        nothing is read from the environment, so loading stays a function of
        its arguments.
        """
        return load_project(Path(path), environ)

    @classmethod
    def find(
        cls, start: Path | str | None = None, environ: Mapping[str, str] | None = None
    ) -> Project:
        """The project this directory is in, looking upwards for the file.

        Raises `FileNotFoundError` when there is none above `start` (the
        working directory by default).
        """
        return cls.load(find_project_file(Path(start) if start else Path.cwd()), environ)

    def target(self, name: str) -> Target:
        """The target as the files declare it. Raises `KeyError` if there is no
        such target; `resolve` turns it into one you can connect with."""
        for candidate in self.targets:
            if candidate.name == name:
                return candidate
        known = ", ".join(t.name for t in self.targets) or "none defined"
        raise KeyError(f"unknown target {name!r} (known targets: {known})")

    @property
    def default(self) -> Target:
        """The target to use when none is named. Raises `KeyError` if the
        project has more than one and marks none of them `default: true`."""
        if self.default_target is None:
            known = ", ".join(t.name for t in self.targets) or "none defined"
            raise KeyError(f"no default target (known targets: {known})")
        return self.target(self.default_target)

    def resolve(
        self,
        target: Target,
        *,
        profile: str | None = None,
        bundle_config: Mapping[str, object] | None = None,
        executable: str = "databricks",
    ) -> Target:
        """`target` with its bundle resolved: variables, lookups, real names.

        With `bundle_config` — the mapping
        `databricks bundle validate -o json -t <target>` prints, which a host
        that just deployed already holds — nothing is run. Without it the
        Databricks CLI is asked, with `profile` if given.

        Raises `BundleError` when the CLI is there and fails, carrying what it
        said: a bundle that doesn't resolve has no names to plan against, and
        guessing from the file would mean planning against names a deploy would
        never use. On a machine with no CLI at all, the file stands in as it
        always has, and what only the CLI could have settled stays unknown.

        A project without a bundle gets its target back unchanged.
        """
        if self.bundle is None:
            return target
        own = next((t for t in self.own_targets if t.name == target.name), None)
        if bundle_config is not None:
            entry = Bundle.from_resolved(bundle_config, self.bundle).targets[0]
            return _from_bundle(replace(entry, name=target.name), own)
        answer = ask_cli(
            self.bundle,
            target.name,
            profile=profile or target.profile,
            executable=executable,
        )
        if answer.target is None:
            if answer.installed:
                raise BundleError(
                    f"the bundle {self.bundle.name} doesn't resolve for target "
                    f"{target.name!r}: {answer.error}"
                )
            return _because(target, answer.error)
        return _from_bundle(answer.target, own)

    def load_specs(self, target: Target) -> Specs:
        """Every spec in the project, read for one target.

        Raises `SpecErrors` if any of them can't be read — all of them at once,
        so one run says everything that has to be fixed. What parses but is
        wrong comes back as `diagnostics` instead, because that is a judgement
        about a spec rather than a refusal to read it.
        """
        variables = target.variables_map()
        unresolved = target.unresolved_map()
        files: list[LoadedSpec] = []
        failures: list[SpecError] = []
        diagnostics: list[Diagnostic] = []
        try:
            roles = self.roles(target)
        except SpecError as error:
            raise SpecErrors([error]) from error
        for path in spec_files(self):
            try:
                relation = load_spec(
                    path, variables, unresolved, self.manage, roles, target.engine
                )
            except SpecError as error:
                failures.append(error)
                continue
            files.append(LoadedSpec(path, relation))
            diagnostics.extend(
                d
                for d in validate_spec(relation, str(path))
                if not _native_to(target.engine, d)
            )
        if failures:
            raise SpecErrors(failures)
        diagnostics.extend((*shared_names(files), *unreferenced_functions(files)))
        return Specs(tuple(files), tuple(diagnostics))

    def roles(self, target: Target) -> dict[str, tuple[str, ...]] | None:
        """`contract_roles:` for one target: a role to the principals it means,
        with the target's variables in. None when the file has no such key, and
        a contract's roles are then not read.

        Raises `SpecError`, at the role, when a reference has no value for this
        target or a principal comes out empty: a principal that was quietly
        left out would be a grant the file asks for and nobody gets.
        """
        if self.contract_roles is None:
            return None
        locs = dict(self.contract_roles_locs)
        variables = target.variables_map()
        unresolved = target.unresolved_map()
        roles: dict[str, tuple[str, ...]] = {}
        for role, principals in self.contract_roles:
            loc = locs.get(role) or Loc(self.root / CONFIG_NAMES[0], 1, 1)
            filled: list[str] = []
            for principal in principals:
                try:
                    value = substitute(principal, variables, unresolved).strip()
                except KeyError as error:
                    raise SpecError(
                        f"{ROLES_KEY}, role {role!r}, for target {target.name!r}: "
                        f"{error.args[0]}",
                        loc,
                    ) from error
                if not value:
                    raise SpecError(
                        f"{ROLES_KEY}, role {role!r}: {principal} is empty for "
                        f"target {target.name!r}. Name a principal, or write `[]` "
                        "for nobody",
                        loc,
                    )
                filled.append(value)
            roles[role] = tuple(dict.fromkeys(filled))
        return roles

    def history_schema_for(self, target: Target) -> str | None:
        if self.history_schema is None:
            return None
        return substitute(self.history_schema, target.variables_map())

    def owners(self, target: Target) -> Owners:
        """Who owns what, for one target: the dbt manifest's names, then
        `owned_elsewhere`'s patterns with the target's variables in.

        A key is split into its three parts first, outside any `${…}`, and each
        part is filled in on its own: what a reference stands for is one name,
        never more parts and never a `*`. Raises `SpecError`, at the key, when
        a reference has no value for this target or its value is not one name:
        a pattern that was quietly left out would let stevin claim a table the
        file gives to another tool. Raises `OwnedError` when a manifest is named
        and can't be read.
        """
        locs = dict(self.owned_elsewhere_locs)
        patterns: list[tuple[str, str]] = []
        for pattern, owner in self.owned_elsewhere:
            loc = locs.get(pattern) or Loc(self.root / CONFIG_NAMES[0], 1, 1)
            parts = _filled_key(
                "owned_elsewhere", "catalog.schema.table", pattern, target, loc
            )
            patterns.append((".".join(parts).lower(), owner))
        manifest = read_manifest(self.dbt_manifest) if self.dbt_manifest else Owners()
        return combined(manifest, Owners(patterns=tuple(patterns)))

    def modes(self, target: Target) -> dict[str, Mode]:
        """`schemas:` for one target: `catalog.schema`, in lower case, to its mode.

        A key is split into its two parts first, outside any `${…}`, and each
        part is filled in on its own, as a key of `owned_elsewhere` is. Raises
        `SpecError`, at the key, when a reference has no value for this target
        or its value is not one name: a key that was quietly left out would give
        its schema the target's mode, and under a `strict` target that drops
        what the file says to keep.
        """
        locs = dict(self.schema_modes_locs)
        modes: dict[str, Mode] = {}
        for pattern, mode in self.schema_modes:
            loc = locs.get(pattern) or Loc(self.root / CONFIG_NAMES[0], 1, 1)
            parts = _filled_key("schemas", "catalog.schema", pattern, target, loc)
            modes.setdefault(".".join(parts).lower(), mode)
        return modes

    def mode_for(self, target: Target, schema: str) -> Mode:
        """`strict` or `additive` for one `catalog.schema`, under one target.

        A schema listed under `schemas:` gets its own mode; any other gets the
        target's. Raises `SpecError` as `modes` does.
        """
        return self.modes(target).get(schema.lower(), target.mode)


@dataclass(frozen=True, slots=True)
class LoadedSpec:
    """A table or view, and the file it came from.

    `table` because Unity Catalog calls a view a kind of table, and so does the
    rest of stevin's vocabulary.
    """

    path: Path
    table: Relation


# ---------------------------------------------------------------------------
# node plumbing
# ---------------------------------------------------------------------------


def substitute(
    text: str,
    variables: Mapping[str, str],
    unresolved: Mapping[str, str] | None = None,
) -> str:
    """Replace `${name}` from `variables`. An undefined name is a KeyError —
    saying why, when `unresolved` knows."""

    def replace(match: re.Match[str]) -> str:
        name = match.group(1)
        if name in variables:
            return variables[name]
        if unresolved and name in unresolved:
            reason = unresolved[name]
            if not name.startswith("resources."):
                advice = "set it under this target's vars in stevin.yml"
            elif NOT_ASKED in reason:
                advice = "`stevin plan` does ask it — or write the name out here"
            elif "Databricks CLI" in reason:
                # The CLI already said what went wrong; don't talk over it.
                advice = "fix that, or write the name out here"
            else:
                advice = (
                    "install the Databricks CLI so stevin can ask what it "
                    "deploys under, or write the name out here"
                )
            raise KeyError(
                f"variable ${{{name}}} comes from the bundle but {reason}; {advice}"
            )
        known = ", ".join(sorted(variables)) or "none defined"
        raise KeyError(f"undefined variable ${{{name}}} (known: {known})")

    return VARIABLE.sub(replace, text)


def key_parts(text: str) -> tuple[str, ...]:
    """A dotted key as its parts, split on the dots outside any `${…}`.

    `${catalog}.${resources.schemas.raw.name}.*` is three parts: the dots inside
    a reference belong to the reference.
    """
    parts: list[str] = []
    start = 0
    for found in re.finditer(r"\$\{[^}]*\}|\.", text):
        if found.group() == ".":
            parts.append(text[start : found.start()])
            start = found.end()
    parts.append(text[start:])
    return tuple(parts)


def _filled_key(
    what: str, shape: str, pattern: str, target: Target, loc: Loc
) -> tuple[str, ...]:
    """The parts of one key of `what`, each filled in for `target`.

    The key is split outside any `${…}` first, so a reference is one part
    whatever dots it holds, and stands for one name. Raises `SpecError` at
    `loc` for a reference with no value for this target, and for a value that
    is empty or holds a dot or a `*`.
    """
    variables = target.variables_map()
    unresolved = target.unresolved_map()
    parts: list[str] = []
    for part in key_parts(pattern):
        try:
            value = substitute(part, variables, unresolved)
        except KeyError as error:
            raise SpecError(
                f"{what} key {pattern!r}, for target {target.name!r}: {error.args[0]}",
                loc,
            ) from error
        if "${" in part and (not value or "." in value or "*" in value):
            raise SpecError(
                f"{what} key {pattern!r}: {part} is {value!r} for "
                f"target {target.name!r}, and a reference stands for one "
                f"part of {shape} — a name with no dot and no "
                "*; write the parts out, or use a reference to each",
                loc,
            )
        parts.append(value)
    return tuple(parts)


@dataclass(frozen=True, slots=True)
class _Ctx:
    file: Path
    variables: tuple[tuple[str, str], ...] = ()
    unresolved: tuple[tuple[str, str], ...] = ()
    #: Leave `${var}` alone. The project file is read before any target is
    #: chosen, so its variables can only be resolved later.
    raw: bool = False
    #: What this project hands to another tool; those keys are refused here.
    manage: Manage = EVERYTHING
    #: The project's `contract_roles:` for this target: a role to its
    #: principals. None when the project has no such key, or there is no project.
    contract_roles: tuple[tuple[str, tuple[str, ...]], ...] | None = None
    #: The target's engine: a Postgres table takes Postgres' privileges too.
    engine: Engine = "databricks"

    def loc(self, node: Node) -> Loc:
        mark = node.start_mark
        return Loc(self.file, mark.line + 1, mark.column + 1)

    def variables_map(self) -> dict[str, str]:
        return dict(self.variables)


def not_utf8(path: Path, error: UnicodeDecodeError) -> SpecError:
    """A file that isn't UTF-8, as an error on the line its first bad byte is on.

    An editor that saved a file as Latin-1 made a mistake in a file, and it
    reads like any other: where, and what to do.
    """
    data, at = error.object, error.start
    line = data.count(b"\n", 0, at) + 1
    column = at - data.rfind(b"\n", 0, at)
    return SpecError(
        f"this file isn't UTF-8 (byte 0x{data[at]:02x} here isn't): save it as UTF-8",
        Loc(path, line, column),
    )


def _compose(path: Path) -> Node | None:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as error:
        raise SpecError(f"cannot read spec: {error}", Loc(path, 1, 1)) from error
    except UnicodeDecodeError as error:
        raise not_utf8(path, error) from error
    return _compose_text(text, path)


def _compose_text(text: str, path: Path) -> Node | None:
    try:
        return yaml.compose(text, Loader=yaml.SafeLoader)
    except yaml.MarkedYAMLError as error:
        mark = error.problem_mark
        loc = Loc(path, mark.line + 1 if mark else 1, mark.column + 1 if mark else 1)
        raise SpecError(error.problem or "invalid YAML", loc) from error
    except yaml.YAMLError as error:
        raise SpecError(f"invalid YAML: {error}", Loc(path, 1, 1)) from error


def _mapping(ctx: _Ctx, node: Node, what: str) -> dict[str, tuple[Node, Loc]]:
    if not isinstance(node, MappingNode):
        raise SpecError(f"{what} must be a mapping", ctx.loc(node))
    items: dict[str, tuple[Node, Loc]] = {}
    for key_node, value_node in node.value:
        if not isinstance(key_node, ScalarNode):
            raise SpecError("keys must be plain strings", ctx.loc(key_node))
        key = str(key_node.value)
        if key in items:
            raise SpecError(f"duplicate key {key!r}", ctx.loc(key_node))
        items[key] = (value_node, ctx.loc(key_node))
    return items


def _known_keys(
    items: dict[str, tuple[Node, Loc]],
    *,
    allowed: set[str],
    what: str,
    manage: Manage = EVERYTHING,
) -> None:
    permitted = manage.keys(allowed)
    for key, (_, loc) in items.items():
        if key in permitted:
            continue
        if key in allowed:
            # A real key, handed to another tool: say that, rather than
            # pretending stevin never heard of it.
            aspect = ASPECT_OF[key]
            raise SpecError(
                f"{key!r} isn't stevin's in this project: stevin.yml has "
                f"`manage.{aspect}: false`, so {aspect} are set somewhere else. "
                "Remove the key here, or manage them with stevin",
                loc,
            )
        options = ", ".join(sorted(permitted))
        raise SpecError(
            f"unknown key {key!r} in {what} (expected one of: {options})", loc
        )


def _require(
    ctx: _Ctx,
    items: dict[str, tuple[Node, Loc]],
    node: Node,
    key: str,
    what: str,
) -> Node:
    if key not in items:
        raise SpecError(f"{what} needs a {key!r} key", ctx.loc(node))
    return items[key][0]


def _sequence(ctx: _Ctx, node: Node, what: str) -> list[Node]:
    if not isinstance(node, SequenceNode):
        raise SpecError(f"{what} must be a list", ctx.loc(node))
    return list(node.value)


def _scalar(ctx: _Ctx, node: Node, what: str) -> ScalarNode:
    if not isinstance(node, ScalarNode):
        raise SpecError(f"{what} must be a single value", ctx.loc(node))
    return node


def _substitute(ctx: _Ctx, text: str, loc: Loc) -> str:
    if ctx.raw:
        return text
    try:
        return substitute(text, ctx.variables_map(), dict(ctx.unresolved))
    except KeyError as error:
        message = str(error.args[0])
        if not ctx.variables:
            message = message.replace("none defined", "none defined for this target")
        raise SpecError(message, loc) from error


def _string(ctx: _Ctx, node: Node, what: str) -> str:
    scalar = _scalar(ctx, node, what)
    if scalar.tag != "tag:yaml.org,2002:str":
        raise SpecError(
            f"{what} must be a string — quote it if you mean {scalar.value!r}",
            ctx.loc(node),
        )
    return _substitute(ctx, str(scalar.value), ctx.loc(node))


def _bool(ctx: _Ctx, node: Node, what: str) -> bool:
    scalar = _scalar(ctx, node, what)
    if scalar.tag != "tag:yaml.org,2002:bool":
        raise SpecError(f"{what} must be true or false", ctx.loc(node))
    return str(scalar.value).lower() in {"true", "yes", "on"}


def _string_map(ctx: _Ctx, node: Node, what: str) -> tuple[tuple[str, str], ...]:
    items = _mapping(ctx, node, what)
    return tuple(
        (key, _string(ctx, value_node, f"{what} value for {key!r}"))
        for key, (value_node, _) in items.items()
    )


def _settable_map(
    ctx: _Ctx, node: Node, what: str
) -> tuple[tuple[tuple[str, str], ...], tuple[str, ...]]:
    """Tags or properties: what to set, and what must not be there.

    `pii: null` (or `~`) removes a key — leaving it out only stops managing it.
    An empty value is an error rather than a removal, so a line typed halfway
    can't delete a tag.
    """
    pairs: list[tuple[str, str]] = []
    removed: list[str] = []
    for key, (value_node, _) in _mapping(ctx, node, what).items():
        if (
            isinstance(value_node, ScalarNode)
            and value_node.tag == "tag:yaml.org,2002:null"
        ):
            if str(value_node.value).lower() not in {"null", "~"}:
                raise SpecError(
                    f"{what}: {key!r} has no value — give one, or write `null` to "
                    "remove it",
                    ctx.loc(value_node),
                )
            if key == MANAGED_PROPERTY:
                raise SpecError(
                    f"{key} can't be removed: it is how stevin knows a table is its own",
                    ctx.loc(value_node),
                )
            removed.append(key)
            continue
        pairs.append((key, _string(ctx, value_node, f"{what} value for {key!r}")))
    return tuple(pairs), tuple(removed)


def _owner(ctx: _Ctx, items: dict[str, tuple[Node, Loc]]) -> str | None:
    """`owner:` — a user, group or service principal, as Unity Catalog names it."""
    if "owner" not in items:
        return None
    owner = _string(ctx, items["owner"][0], "owner").strip()
    if not owner:
        raise SpecError("owner can't be empty", ctx.loc(items["owner"][0]))
    return owner


def _settable(
    pairs: tuple[tuple[str, str], ...], removed: tuple[str, ...]
) -> dict[str, str | None]:
    """The other way round: a map with `null` for what must not be there."""
    return {**dict(pairs), **dict.fromkeys(removed)}


def _string_list(ctx: _Ctx, node: Node, what: str) -> tuple[str, ...]:
    return tuple(
        _string(ctx, item, f"{what} entry") for item in _sequence(ctx, node, what)
    )


# ---------------------------------------------------------------------------
# types
# ---------------------------------------------------------------------------

# Every key set a spec's objects accept. `stevin.spec_schema` builds the
# editor's JSON Schema from these, so the two can't disagree.
TYPE_KEYS = {"struct", "array", "map"}
ARRAY_KEYS = {"element", "contains_null"}
MAP_KEYS = {"key", "value"}
IDENTITY_KEYS = {"generated", "start", "increment"}
MASK_KEYS = {"function", "using_columns"}
ROW_FILTER_KEYS = {"function", "columns"}
CHECK_KEYS = {"name", "expression"}
FOREIGN_KEY_KEYS = {"columns", "references", "referenced_columns", "name"}
PRIMARY_KEY_KEYS = {"columns", "name"}
PARAMETER_KEYS = {"name", "type"}
GRANT_KEYS = {"principal", "privileges"}

FIELD_KEYS = {
    "name",
    "type",
    "nullable",
    "comment",
    "renamed_from",
    "using",
    "tags",
    "mask",
    "identity",
    "generated",
    "default",
}


def _depth(text: str) -> int:
    """How many `(` and `<` in a type are still open at its end."""
    return sum((c in "(<") - (c in ")>") for c in text)


def _whole_types(
    ctx: _Ctx, node: Node, items: dict[str, tuple[Node, Loc]], *keys: str
) -> None:
    """Refuse a type that flow style cut in two, and say how to write it.

    Inside `{ }` a comma ends the entry, so `{name: a, type: decimal(18,2)}` is a
    type `decimal(18` followed by a key `2)` that has no value. Left alone, that is
    an unknown key in a field, which says nothing of the cause. `keys` are the keys
    of this mapping that hold a type.
    """
    if not (isinstance(node, MappingNode) and node.flow_style):
        return
    names = list(items)
    for key in keys:
        value = items[key][0] if key in items else None
        if not isinstance(value, ScalarNode) or value.style is not None:
            continue
        text = str(value.value)
        for rest in names[names.index(key) + 1 :]:
            if _depth(text) <= 0:
                break
            piece = items[rest][0]
            if not (isinstance(piece, ScalarNode) and piece.value == ""):
                break
            text += f",{rest}"
            if _depth(text) == 0:
                raise SpecError(
                    "a type with a comma has to be quoted inside { }: write "
                    f'`{key}: "{text}"` (in flow style YAML reads the comma as the '
                    "end of the entry)",
                    ctx.loc(value),
                )


def _read_type(ctx: _Ctx, node: Node, what: str) -> DataType:
    """A type is either a Databricks type string or the nested YAML form."""
    if isinstance(node, ScalarNode):
        text = _string(ctx, node, what)
        try:
            return parse_type(text)
        except TypeParseError as error:
            raise SpecError(str(error), ctx.loc(node)) from error

    items = _mapping(ctx, node, what)
    _known_keys(items, allowed=TYPE_KEYS, what=what)
    if len(items) != 1:
        raise SpecError(
            f"{what} must name exactly one of struct, array or map", ctx.loc(node)
        )
    kind, (value_node, _) = next(iter(items.items()))
    match kind:
        case "struct":
            fields = tuple(
                _read_field(ctx, item)
                for item in _sequence(ctx, value_node, "struct fields")
            )
            return Struct(fields)
        case "array":
            return _read_array(ctx, value_node)
        case _:
            return _read_map(ctx, value_node)


def _read_array(ctx: _Ctx, node: Node) -> Array:
    if isinstance(node, ScalarNode):
        return Array(_read_type(ctx, node, "array element"))
    items = _mapping(ctx, node, "array")
    _whole_types(ctx, node, items, "element")
    _known_keys(items, allowed=ARRAY_KEYS, what="array")
    element_node = _require(ctx, items, node, "element", "an array")
    contains_null = True
    if "contains_null" in items:
        contains_null = _bool(ctx, items["contains_null"][0], "contains_null")
    return Array(_read_type(ctx, element_node, "array element"), contains_null)


def _read_map(ctx: _Ctx, node: Node) -> Map:
    items = _mapping(ctx, node, "map")
    _whole_types(ctx, node, items, "key", "value")
    _known_keys(items, allowed=MAP_KEYS, what="map")
    key_node = _require(ctx, items, node, "key", "a map")
    value_node = _require(ctx, items, node, "value", "a map")
    return Map(
        _read_type(ctx, key_node, "map key"),
        _read_type(ctx, value_node, "map value"),
    )


def _read_field(ctx: _Ctx, node: Node) -> Field:
    items = _mapping(ctx, node, "a field")
    _whole_types(ctx, node, items, "type")
    _known_keys(items, allowed=FIELD_KEYS, what="a field", manage=ctx.manage)
    name = _string(ctx, _require(ctx, items, node, "name", "a field"), "field name")
    field_type = _read_type(
        ctx, _require(ctx, items, node, "type", f"field {name!r}"), f"type of {name!r}"
    )
    nullable = True
    if "nullable" in items:
        nullable = _bool(ctx, items["nullable"][0], f"nullable of {name!r}")
    comment = None
    if "comment" in items:
        comment = _string(ctx, items["comment"][0], f"comment of {name!r}")
    renamed_from = None
    if "renamed_from" in items:
        renamed_from = _string(ctx, items["renamed_from"][0], f"renamed_from of {name!r}")
    using = None
    if "using" in items:
        using = _string(ctx, items["using"][0], f"using of {name!r}")
    tags: tuple[tuple[str, str], ...] = ()
    removed_tags: tuple[str, ...] = ()
    if "tags" in items:
        tags, removed_tags = _settable_map(ctx, items["tags"][0], f"tags of {name!r}")
    mask = None
    if "mask" in items:
        mask = _read_mask(ctx, items["mask"][0])
    identity = None
    if "identity" in items:
        identity = _read_identity(ctx, items["identity"][0])
    generated = None
    if "generated" in items:
        generated = _string(ctx, items["generated"][0], f"generated of {name!r}")
    default = None
    if "default" in items:
        default = _string(ctx, items["default"][0], f"default of {name!r}")
    return Field(
        name,
        field_type,
        nullable=nullable,
        comment=comment,
        renamed_from=renamed_from,
        using=using,
        tags=tags,
        removed_tags=removed_tags,
        mask=mask,
        identity=identity,
        generated=generated,
        default=default,
    )


def _read_identity(ctx: _Ctx, node: Node) -> Identity:
    """`identity: always`, `by_default`, or `{generated: …, start: …, increment: …}`."""

    def kind(value_node: Node) -> bool:
        value = _string(ctx, value_node, "identity").lower().replace(" ", "_")
        if value not in {"always", "by_default"}:
            raise SpecError(
                f"identity is 'always' or 'by_default', not {value!r}",
                ctx.loc(value_node),
            )
        return value == "always"

    if isinstance(node, ScalarNode):
        return Identity(always=kind(node))
    items = _mapping(ctx, node, "an identity")
    _known_keys(items, allowed=IDENTITY_KEYS, what="an identity")
    always = kind(items["generated"][0]) if "generated" in items else True
    start = _integer(ctx, items["start"][0], "start") if "start" in items else 1
    increment = (
        _integer(ctx, items["increment"][0], "increment") if "increment" in items else 1
    )
    if increment == 0:
        raise SpecError(
            "an identity can't increment by 0", ctx.loc(items["increment"][0])
        )
    return Identity(always, start, increment)


def _integer(ctx: _Ctx, node: Node, what: str) -> int:
    scalar = _scalar(ctx, node, what)
    if scalar.tag != "tag:yaml.org,2002:int":
        raise SpecError(f"{what} must be a whole number", ctx.loc(node))
    return int(str(scalar.value))


def _read_function(ctx: _Ctx, node: Node, what: str) -> str:
    function = _string(ctx, node, what)
    if len(function.split(".")) != 3:
        raise SpecError(
            f"{what} must be a catalog.schema.function name, not {function!r}",
            ctx.loc(node),
        )
    return function


def _read_mask(ctx: _Ctx, node: Node) -> Mask:
    """`mask: cat.sch.fn`, or `{function: …, using_columns: […]}`."""
    if isinstance(node, ScalarNode):
        return Mask(_read_function(ctx, node, "mask"))
    items = _mapping(ctx, node, "a mask")
    _known_keys(items, allowed=MASK_KEYS, what="a mask")
    function = _read_function(
        ctx, _require(ctx, items, node, "function", "a mask"), "mask function"
    )
    using: tuple[str, ...] = ()
    if "using_columns" in items:
        using = _string_list(ctx, items["using_columns"][0], "using_columns")
    return Mask(function, using)


def _read_row_filter(ctx: _Ctx, node: Node) -> RowFilter:
    items = _mapping(ctx, node, "a row filter")
    _known_keys(items, allowed=ROW_FILTER_KEYS, what="a row filter")
    function = _read_function(
        ctx, _require(ctx, items, node, "function", "a row filter"), "row filter function"
    )
    columns = _string_list(
        ctx, _require(ctx, items, node, "columns", "a row filter"), "columns"
    )
    return RowFilter(function, columns)


# ---------------------------------------------------------------------------
# specs
# ---------------------------------------------------------------------------

TABLE_KEYS = {
    "table",
    "from_contract",
    "port",
    "comment",
    "cluster_by",
    "tags",
    "properties",
    "columns",
    "constraints",
    "grants",
    "row_filter",
    "seed",
    "renamed_from",
    "owner",
    "partitioned_by",
    "nolint",
}


def _read_constraint(ctx: _Ctx, node: Node) -> Constraint:
    items = _mapping(ctx, node, "a constraint")
    if len(items) != 1:
        raise SpecError("a constraint names exactly one kind", ctx.loc(node))
    kind, (value_node, key_loc) = next(iter(items.items()))
    match kind:
        case "primary_key":
            return _read_primary_key(ctx, value_node)
        case "check":
            check_items = _mapping(ctx, value_node, "a check constraint")
            _known_keys(check_items, allowed=CHECK_KEYS, what="a check")
            name_node = _require(ctx, check_items, value_node, "name", "a check")
            expr_node = _require(ctx, check_items, value_node, "expression", "a check")
            return Check(
                _string(ctx, name_node, "check name"),
                _string(ctx, expr_node, "check expression"),
            )
        case "foreign_key":
            return _read_foreign_key(ctx, value_node)
        case _:
            raise SpecError(
                f"unknown constraint {kind!r} (expected primary_key, check or "
                "foreign_key)",
                key_loc,
            )


def _read_foreign_key(ctx: _Ctx, node: Node) -> ForeignKey:
    items = _mapping(ctx, node, "a foreign key")
    _known_keys(
        items,
        allowed=FOREIGN_KEY_KEYS,
        what="a foreign key",
    )
    columns = _string_list(
        ctx, _require(ctx, items, node, "columns", "a foreign key"), "columns"
    )
    references_node = _require(ctx, items, node, "references", "a foreign key")
    references = _string(ctx, references_node, "references")
    if len(references.split(".")) != 3:
        raise SpecError(
            f"references must be catalog.schema.table, not {references!r}",
            ctx.loc(references_node),
        )
    referenced = _string_list(
        ctx,
        _require(ctx, items, node, "referenced_columns", "a foreign key"),
        "referenced_columns",
    )
    if len(referenced) != len(columns):
        raise SpecError(
            f"a foreign key on {len(columns)} column(s) must reference "
            f"{len(columns)}, not {len(referenced)}",
            ctx.loc(node),
        )
    name = _string(ctx, items["name"][0], "name") if "name" in items else None
    return ForeignKey(columns, references, referenced, name)


def _read_primary_key(ctx: _Ctx, node: Node) -> PrimaryKey:
    if isinstance(node, SequenceNode):
        return PrimaryKey(_string_list(ctx, node, "primary_key"))
    items = _mapping(ctx, node, "a primary key")
    _known_keys(items, allowed=PRIMARY_KEY_KEYS, what="a primary key")
    columns_node = _require(ctx, items, node, "columns", "a primary key")
    name = None
    if "name" in items:
        name = _string(ctx, items["name"][0], "primary key name")
    return PrimaryKey(_string_list(ctx, columns_node, "primary_key columns"), name)


VIEW_KEYS = {"view", "query", "comment", "tags", "properties", "grants", "owner"}


def load_spec(
    path: Path,
    variables: Mapping[str, str] | None = None,
    unresolved: Mapping[str, str] | None = None,
    manage: Manage = EVERYTHING,
    contract_roles: Mapping[str, tuple[str, ...]] | None = None,
    engine: Engine = "databricks",
) -> Relation:
    """Read one spec file: a table, or — with a `view:` or `function:` key — one
    of those. A `.sql` file is a CREATE statement, read by `stevin.sqlspec`.

    `contract_roles` is `Project.roles` for the target: with it, the roles of a
    data contract a spec points at become grants on the table."""
    if path.suffix.lower() == ".sql":
        # Imported here: sqlspec builds on this module's variables and errors.
        from stevin.sqlspec import load_sql_spec

        return load_sql_spec(path, variables, unresolved)
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as error:
        raise SpecError(f"cannot read spec: {error}", Loc(path, 1, 1)) from error
    except UnicodeDecodeError as error:
        raise not_utf8(path, error) from error
    return load_spec_text(
        text, path, variables, unresolved, manage, contract_roles, engine=engine
    )


def load_spec_text(
    text: str,
    path: Path,
    variables: Mapping[str, str] | None = None,
    unresolved: Mapping[str, str] | None = None,
    manage: Manage = EVERYTHING,
    contract_roles: Mapping[str, tuple[str, ...]] | None = None,
    *,
    engine: Engine = "databricks",
) -> Relation:
    """The same, from text that isn't on disk yet — what `adopt` checks its own
    work with. `path` is only for the errors, which still name a file and a line.
    """
    ctx = _Ctx(
        path,
        tuple(sorted((variables or {}).items())),
        tuple(sorted((unresolved or {}).items())),
        manage=manage,
        contract_roles=(
            tuple(contract_roles.items()) if contract_roles is not None else None
        ),
        engine=engine,
    )
    node = _compose_text(text, path)
    if node is None:
        raise SpecError("spec file is empty", Loc(path, 1, 1))
    items = _mapping(ctx, node, "a spec")
    if "view" in items:
        return _read_view(ctx, node, items)
    if "function" in items:
        return _read_function_spec(ctx, node, items)
    if "schema" in items:
        return _read_schema_spec(ctx, items)
    if "volume" in items:
        return _read_volume_spec(ctx, items)
    if "table" not in items:
        raise SpecError(
            "a spec needs a 'table', 'view', 'function', 'schema' or 'volume' key",
            ctx.loc(node),
        )
    return _read_table(ctx, node, items)


def load_table(path: Path, variables: dict[str, str] | None = None) -> Table:
    """Read one spec file that must describe a table."""
    spec = load_spec(path, variables)
    if not isinstance(spec, Table):
        kind = (
            "view"
            if isinstance(spec, View)
            else "schema"
            if isinstance(spec, Schema)
            else "volume"
            if isinstance(spec, Volume)
            else "function"
        )
        raise SpecError(f"this spec describes a {kind}, not a table", Loc(path, 1, 1))
    return spec


FUNCTION_KEYS = {
    "function",
    "parameters",
    "returns",
    "body",
    "comment",
    "grants",
    "owner",
}
SCHEMA_KEYS = {"schema", "comment", "tags", "grants", "owner"}
VOLUME_KEYS = {"volume", "comment", "tags", "grants", "owner"}


def _read_volume_spec(ctx: _Ctx, items: dict[str, tuple[Node, Loc]]) -> Volume:
    _known_keys(items, allowed=VOLUME_KEYS, what="a volume spec", manage=ctx.manage)
    name = _string(ctx, items["volume"][0], "volume name")
    comment = _string(ctx, items["comment"][0], "comment") if "comment" in items else None
    tags: tuple[tuple[str, str], ...] = ()
    removed_tags: tuple[str, ...] = ()
    if "tags" in items:
        tags, removed_tags = _settable_map(ctx, items["tags"][0], "tags")
    grants: tuple[Grant, ...] = ()
    if "grants" in items:
        grants = _read_grants(ctx, items["grants"][0], allowed=VOLUME_PRIVILEGES)
    return Volume(
        name, comment, tags, grants, removed_tags=removed_tags, owner=_owner(ctx, items)
    )


def _read_schema_spec(ctx: _Ctx, items: dict[str, tuple[Node, Loc]]) -> Schema:
    _known_keys(items, allowed=SCHEMA_KEYS, what="a schema spec", manage=ctx.manage)
    name = _string(ctx, items["schema"][0], "schema name")
    comment = _string(ctx, items["comment"][0], "comment") if "comment" in items else None
    tags: tuple[tuple[str, str], ...] = ()
    removed_tags: tuple[str, ...] = ()
    if "tags" in items:
        tags, removed_tags = _settable_map(ctx, items["tags"][0], "tags")
    grants: tuple[Grant, ...] = ()
    if "grants" in items:
        grants = _read_grants(ctx, items["grants"][0], allowed=SCHEMA_PRIVILEGES)
    return Schema(
        name, comment, tags, grants, removed_tags=removed_tags, owner=_owner(ctx, items)
    )


def _read_function_spec(
    ctx: _Ctx, node: Node, items: dict[str, tuple[Node, Loc]]
) -> Function:
    _known_keys(items, allowed=FUNCTION_KEYS, what="a function spec", manage=ctx.manage)
    name = _string(ctx, items["function"][0], "function name")
    parameters: list[Parameter] = []
    if "parameters" in items:
        for item in _sequence(ctx, items["parameters"][0], "parameters"):
            entry = _mapping(ctx, item, "a parameter")
            _whole_types(ctx, item, entry, "type")
            _known_keys(entry, allowed=PARAMETER_KEYS, what="a parameter")
            parameter_name = _string(
                ctx, _require(ctx, entry, item, "name", "a parameter"), "parameter name"
            )
            parameter_type = _read_type(
                ctx,
                _require(ctx, entry, item, "type", "a parameter"),
                f"type of {parameter_name!r}",
            )
            parameters.append(Parameter(parameter_name, parameter_type))
    returns = _read_type(
        ctx, _require(ctx, items, node, "returns", "a function spec"), "returns"
    )
    body_node = _require(ctx, items, node, "body", "a function spec")
    body = _string(ctx, body_node, "body")
    if not body.strip():
        raise SpecError("a function's body cannot be empty", ctx.loc(body_node))
    comment = _string(ctx, items["comment"][0], "comment") if "comment" in items else None
    grants: tuple[Grant, ...] = ()
    if "grants" in items:
        grants = _read_grants(ctx, items["grants"][0], allowed=FUNCTION_PRIVILEGES)
    return Function(
        name,
        tuple(parameters),
        returns,
        body,
        comment,
        grants,
        owner=_owner(ctx, items),
    )


def _read_view(ctx: _Ctx, node: Node, items: dict[str, tuple[Node, Loc]]) -> View:
    _known_keys(items, allowed=VIEW_KEYS, what="a view spec", manage=ctx.manage)
    name = _string(ctx, items["view"][0], "view name")
    query = _string(ctx, _require(ctx, items, node, "query", "a view spec"), "query")
    if not query.strip():
        raise SpecError("a view's query cannot be empty", ctx.loc(items["query"][0]))
    comment = None
    if "comment" in items:
        comment = _string(ctx, items["comment"][0], "view comment")
    properties: tuple[tuple[str, str], ...] = ()
    removed_properties: tuple[str, ...] = ()
    if "properties" in items:
        properties, removed_properties = _settable_map(
            ctx, items["properties"][0], "properties"
        )
    tags: tuple[tuple[str, str], ...] = ()
    removed_tags: tuple[str, ...] = ()
    if "tags" in items:
        tags, removed_tags = _settable_map(ctx, items["tags"][0], "tags")
    grants: tuple[Grant, ...] = ()
    if "grants" in items:
        grants = _read_grants(ctx, items["grants"][0])
    return View(
        name,
        query,
        comment,
        properties,
        tags,
        grants,
        removed_properties=removed_properties,
        removed_tags=removed_tags,
        owner=_owner(ctx, items),
    )


def _read_table(ctx: _Ctx, node: Node, items: dict[str, tuple[Node, Loc]]) -> Table:
    _known_keys(items, allowed=TABLE_KEYS, what="a spec", manage=ctx.manage)

    name = _string(ctx, _require(ctx, items, node, "table", "a spec"), "table name")
    columns, governed = _read_columns(ctx, node, items)
    contract = None
    if "from_contract" in items:
        contract = _contract_shape(ctx, items, name, columns, governed)
        columns, governed = contract.columns, ()
    elif "port" in items:
        raise SpecError(
            "`port` names an object in a data contract, so it goes with `from_contract`",
            items["port"][1],
        )
    if not columns:
        # A governance-only spec: the shape is another tool's.
        for key in SHAPE_KEYS & set(items):
            raise SpecError(
                f"a spec without the columns' types governs a table another tool "
                f"makes — tags, grants, masks, a row filter, an owner — so it "
                f"can't say {key!r}",
                items[key][1],
            )

    comment = None
    if "comment" in items:
        comment = _string(ctx, items["comment"][0], "table comment")
    cluster_by: tuple[str, ...] = ()
    cluster_auto = False
    if "cluster_by" in items:
        cluster_node = items["cluster_by"][0]
        if isinstance(cluster_node, ScalarNode):
            if _string(ctx, cluster_node, "cluster_by").lower() != "auto":
                raise SpecError(
                    "cluster_by is a list of columns, or `auto` for automatic "
                    "liquid clustering",
                    ctx.loc(cluster_node),
                )
            cluster_auto = True
        else:
            cluster_by = _string_list(ctx, cluster_node, "cluster_by")
    partitioned_by: tuple[str, ...] | None = None
    if "partitioned_by" in items:
        partitioned_by = _string_list(ctx, items["partitioned_by"][0], "partitioned_by")
    properties: tuple[tuple[str, str], ...] = ()
    removed_properties: tuple[str, ...] = ()
    if "properties" in items:
        properties, removed_properties = _settable_map(
            ctx, items["properties"][0], "properties"
        )
    tags: tuple[tuple[str, str], ...] = ()
    removed_tags: tuple[str, ...] = ()
    if "tags" in items:
        tags, removed_tags = _settable_map(ctx, items["tags"][0], "tags")
    constraints: tuple[Constraint, ...] = ()
    if "constraints" in items:
        constraints = tuple(
            _read_constraint(ctx, item)
            for item in _sequence(ctx, items["constraints"][0], "constraints")
        )
    if contract is not None:
        # What the contract says and the spec didn't: the key, the enums, the
        # relationships, the description, the tags. A spec's tag of the same
        # name wins.
        constraints = contract.constraints
        # Layout is the spec's to decide: the contract's partitioning is what
        # the table gets unless the spec says its own, or clusters instead.
        if (
            contract.partitioned_by
            and "partitioned_by" not in items
            and not cluster_by
            and not cluster_auto
        ):
            partitioned_by = contract.partitioned_by
        if comment is None:
            comment = contract.comment
        tags = tuple({**dict(contract.tags), **dict(tags)}.items())
    grants: tuple[Grant, ...] = ()
    if "grants" in items:
        grants = _read_grants(ctx, items["grants"][0])
    own_grants: tuple[Grant, ...] | None = None
    if contract is not None and contract.grants:
        # The contract's roles, as grants beside the spec's own: a principal
        # both name gets what they give together.
        own_grants = grants
        grants = _grants_together(grants, contract.grants)
    row_filter = None
    if "row_filter" in items:
        row_filter = _read_row_filter(ctx, items["row_filter"][0])
    renamed_from = None
    if "renamed_from" in items:
        renamed_from = _string(ctx, items["renamed_from"][0], "renamed_from")
        if "." not in renamed_from:
            # Just the old table name: it was in the same schema.
            renamed_from = f"{name.rsplit('.', 1)[0]}.{renamed_from}"

    seed = _read_seed(ctx, items["seed"][0], columns) if "seed" in items else None

    contract_notes = contract.notes if contract is not None else ()
    if contract is not None and ctx.engine == "postgres":
        # A contract is shared between engines. What it classifies becomes a
        # column tag on Unity Catalog; Postgres has no tags, so on a Postgres
        # target it is left out and said, rather than refusing the contract.
        tagged = [column.name for column in columns if column.tags]
        if tagged:
            columns = tuple(replace(column, tags=()) for column in columns)
            contract_notes = (
                *contract_notes,
                f"the contract's classifications on {', '.join(tagged)} are tags on "
                "Unity Catalog; Postgres has none, so they are left out here",
            )

    return Table(
        name=name,
        columns=columns,
        comment=comment,
        cluster_by=cluster_by,
        cluster_auto=cluster_auto,
        partitioned_by=partitioned_by,
        nolint=_read_nolint(ctx, items["nolint"][0]) if "nolint" in items else (),
        properties=properties,
        tags=tags,
        constraints=constraints,
        grants=grants,
        row_filter=row_filter,
        seed=seed,
        renamed_from=renamed_from,
        removed_properties=removed_properties,
        removed_tags=removed_tags,
        owner=_owner(ctx, items),
        governed_columns=governed,
        from_contract=contract.written if contract is not None else None,
        contract_port=contract.port if contract is not None else None,
        contract_notes=contract_notes,
        own_grants=own_grants,
    )


def _grants_together(*several: tuple[Grant, ...]) -> tuple[Grant, ...]:
    """Grants from more than one place as one list: a principal once, with
    every privilege any of them gives it."""
    privileges: dict[str, set[str]] = {}
    for grants in several:
        for grant in grants:
            privileges.setdefault(grant.principal, set()).update(grant.privileges)
    return tuple(
        Grant(principal, tuple(sorted(found))) for principal, found in privileges.items()
    )


#: What a spec whose shape comes from a data contract can't say itself: the
#: shape is the contract's. Clustering, partitioning and properties are layout,
#: not shape, and stay the spec's.
CONTRACT_SHAPE_KEYS = {"constraints", "seed", "renamed_from"}


@dataclass(frozen=True, slots=True)
class _ContractShape:
    """A table's shape as a spec took it from a data contract."""

    written: str
    port: str | None
    columns: tuple[Column, ...]
    #: The key, then a CHECK per enum, then a foreign key per relationship.
    constraints: tuple[Constraint, ...]
    partitioned_by: tuple[str, ...]
    comment: str | None
    tags: tuple[tuple[str, str], ...]
    notes: tuple[str, ...]
    #: What the contract's roles grant, when the project says who they are.
    grants: tuple[Grant, ...] = ()


def _contract_shape(
    ctx: _Ctx,
    items: dict[str, tuple[Node, Loc]],
    name: str,
    columns: tuple[Column, ...],
    governed: tuple[GovernedColumn, ...],
) -> _ContractShape:
    """`from_contract:` — the shape from an ODCS data contract beside the spec.

    The spec names the table, as every spec does; `port` names the object in the
    contract, and defaults to the table's own name. Columns in the spec may only
    carry a mask, tags or a comment on top of the contract's columns: the shape
    lives in the contract.
    """
    contract_node, contract_loc = items["from_contract"]
    written = _string(ctx, contract_node, "from_contract")
    shown = Path(written).as_posix()
    for key in CONTRACT_SHAPE_KEYS & set(items):
        raise SpecError(
            f"the shape lives in the contract {shown}, so the spec can't say {key!r}",
            items[key][1],
        )
    if columns:
        raise SpecError(
            f"the shape lives in the contract {shown}: columns here may carry a "
            "mask, tags or a comment, and no type",
            items["columns"][1],
        )
    port = None
    if "port" in items:
        port = _string(ctx, items["port"][0], "port")
    try:
        contract = read_contract(
            ctx.file.parent / written,
            shown,
            native=POSTGRES_TYPES if ctx.engine == "postgres" else frozenset(),
        )
        found = (
            contract.object(port)
            if port is not None
            else contract.object_or_only(name.split(".")[-1])
        )
        # Roles are read only in a project that says who they are. Where it
        # does, every role has an answer or the spec is refused.
        granted = (
            role_grants(contract, dict(ctx.contract_roles))
            if ctx.contract_roles is not None
            else ()
        )
    except ContractError as error:
        if port is None and "describes no table" in str(error):
            # The table's name is the default; say so when it isn't there.
            raise SpecError(
                f"{error} — name the contract's object with `port:`", contract_loc
            ) from error
        raise SpecError(str(error), contract_loc) from error
    by_name = {column.name.casefold(): column for column in found.columns}
    for spec_column in governed:
        if spec_column.name.casefold() not in by_name:
            raise SpecError(
                f"column {spec_column.name!r} isn't in the contract's "
                f"{found.name!r} (it has: {', '.join(c.name for c in found.columns)})",
                items["columns"][1],
            )
    governed_by = {g.name.casefold(): g for g in governed}
    merged = tuple(
        _with_governance(column, governed_by.get(column.name.casefold()))
        for column in found.columns
    )
    # A contract's objects live in one schema — a server names one — so a
    # relationship to another of them is a foreign key into this table's own.
    schema = name.rsplit(".", 1)[0]
    constraints: tuple[Constraint, ...] = (
        *((found.primary_key,) if found.primary_key is not None else ()),
        *found.checks,
        *(
            ForeignKey(ref.columns, f"{schema}.{ref.to}", ref.to_columns)
            for ref in found.references
        ),
    )
    notes = [f"{shown}: {note}" for note in found.notes]
    if ctx.contract_roles is None and contract.roles:
        named = ", ".join(role_names(contract)) or "without a name"
        notes.append(
            f"{shown} names roles ({named}) and stevin makes no grant from them: "
            f"it reads a contract's roles only when stevin.yml says who they are, "
            f"under `{ROLES_KEY}:`"
        )
    return _ContractShape(
        written,
        port,
        merged,
        constraints,
        found.partitioned_by,
        found.comment,
        found.tags,
        tuple(notes),
        granted,
    )


def _with_governance(column: Column, spec: GovernedColumn | None) -> Column:
    """A contract's column with what the spec adds to it on top."""
    if spec is None:
        return column
    return replace(
        column,
        comment=spec.comment if spec.comment is not None else column.comment,
        tags=tuple({**dict(column.tags), **dict(spec.tags)}.items()),
        removed_tags=spec.removed_tags,
        mask=spec.mask,
    )


#: What a spec says about a table's shape — and so what a governance-only spec,
#: one for a table another tool makes, has no business saying.
SHAPE_KEYS = {
    "cluster_by",
    "partitioned_by",
    "properties",
    "constraints",
    "seed",
    "renamed_from",
}
GOVERNED_COLUMN_KEYS = {"name", "comment", "tags", "mask"}


def _read_columns(
    ctx: _Ctx, node: Node, items: dict[str, tuple[Node, Loc]]
) -> tuple[tuple[Column, ...], tuple[GovernedColumn, ...]]:
    """A spec's columns: typed, or — for a table another tool makes — names
    with what governs them and no type. All of one kind, or an error."""
    if "columns" not in items:
        return (), ()
    columns_node = items["columns"][0]
    entries = _sequence(ctx, columns_node, "columns")
    if not entries:
        raise SpecError("a spec needs at least one column", ctx.loc(columns_node))
    typed = ["type" in _mapping(ctx, entry, "a column") for entry in entries]
    if all(typed):
        return tuple(_read_field(ctx, entry) for entry in entries), ()
    if any(typed):
        first = next(
            entry for entry, has_type in zip(entries, typed, strict=True) if not has_type
        )
        raise SpecError(
            "a spec says every column's type, or none of them (a spec without "
            "types governs a table another tool makes)",
            ctx.loc(first),
        )
    return (), tuple(_read_governed_column(ctx, entry) for entry in entries)


def _read_governed_column(ctx: _Ctx, node: Node) -> GovernedColumn:
    items = _mapping(ctx, node, "a column")
    _known_keys(
        items, allowed=GOVERNED_COLUMN_KEYS, what="a governed column", manage=ctx.manage
    )
    name = _string(ctx, _require(ctx, items, node, "name", "a column"), "column name")
    comment = None
    if "comment" in items:
        comment = _string(ctx, items["comment"][0], f"comment of {name!r}")
    tags: tuple[tuple[str, str], ...] = ()
    removed_tags: tuple[str, ...] = ()
    if "tags" in items:
        tags, removed_tags = _settable_map(ctx, items["tags"][0], f"tags of {name!r}")
    mask = _read_mask(ctx, items["mask"][0]) if "mask" in items else None
    return GovernedColumn(
        name, comment=comment, tags=tags, removed_tags=removed_tags, mask=mask
    )


#: A seed is reference data. Past this it is a dataset, and belongs in a
#: pipeline — `COPY INTO` from a volume, not a literal in a statement.
SEED_LIMIT = 1000


def _read_seed(ctx: _Ctx, node: Node, columns: tuple[Column, ...]) -> Seed:
    """`seed:` — a CSV beside the spec, or the rows written out here.

    Read now rather than at apply time, so a missing file, an unknown column or
    a value of the wrong shape is a spec error with a line number, like
    everything else.
    """
    if isinstance(node, ScalarNode):
        return _seed_from_file(ctx, node, columns)
    rows = _sequence(ctx, node, "seed")
    if not rows:
        raise SpecError("a seed with no rows says nothing; leave it out", ctx.loc(node))
    names: list[str] = []
    for item in rows:
        for key in _mapping(ctx, item, "a seed row"):
            if key not in names:
                names.append(key)
    _seed_columns(ctx, node, names, columns)
    values: list[tuple[str | None, ...]] = []
    for item in rows:
        entry = _mapping(ctx, item, "a seed row")
        values.append(
            tuple(
                _seed_value(ctx, entry[name][0]) if name in entry else None
                for name in names
            )
        )
    return _seed(ctx, node, tuple(names), tuple(values), columns, source=None)


def _seed_from_file(ctx: _Ctx, node: Node, columns: tuple[Column, ...]) -> Seed:
    """The CSV a spec points at, read relative to the spec itself."""
    where = _string(ctx, node, "seed")
    path = (ctx.file.parent / where).resolve()
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as error:
        raise SpecError(
            f"cannot read the seed {where}: {error}", ctx.loc(node)
        ) from error
    except UnicodeDecodeError as error:
        raise SpecError(
            f"cannot read the seed {where}: it isn't UTF-8 — save it as UTF-8",
            ctx.loc(node),
        ) from error
    reader = csv.reader(io.StringIO(text))
    try:
        header = next(reader)
    except StopIteration:
        raise SpecError(f"the seed {where} is empty", ctx.loc(node)) from None
    names = [name.strip() for name in header]
    _seed_columns(ctx, node, names, columns)
    rows: list[tuple[str | None, ...]] = []
    for line in reader:
        if not any(cell.strip() for cell in line):
            continue
        if len(line) != len(names):
            raise SpecError(
                f"the seed {where} has a row with {len(line)} values where its "
                f"header has {len(names)}",
                ctx.loc(node),
            )
        # An empty cell is NULL; a quoted empty string stays a string, which csv
        # can't tell us — so a seed says NULL by leaving the cell out entirely.
        rows.append(tuple(cell if cell != "" else None for cell in line))
    if not rows:
        raise SpecError(f"the seed {where} has no rows", ctx.loc(node))
    return _seed(ctx, node, tuple(names), tuple(rows), columns, source=where)


def _seed_columns(
    ctx: _Ctx, node: Node, names: Sequence[str], columns: tuple[Column, ...]
) -> None:
    """Every name a seed sets has to be a column of the table, and a plain one.

    A struct, array or map would have to be built from a literal, and a literal
    stevin wrote from text is exactly the wrong place to be clever.
    """
    declared = {column.name: column for column in columns}
    for name in names:
        column = declared.get(name)
        if column is None:
            known = ", ".join(declared) or "none"
            raise SpecError(
                f"the seed sets {name!r}, which this table has no column for "
                f"(it has: {known})",
                ctx.loc(node),
            )
        if not isinstance(column.type, Primitive | Decimal | Char | Varchar):
            raise SpecError(
                f"the seed sets {name!r}, which is "
                f"{render_type(column.type)} — a seed only writes plain values",
                ctx.loc(node),
            )


def _seed(
    ctx: _Ctx,
    node: Node,
    names: tuple[str, ...],
    rows: tuple[tuple[str | None, ...], ...],
    columns: tuple[Column, ...],
    *,
    source: str | None,
) -> Seed:
    if len(rows) > SEED_LIMIT:
        raise SpecError(
            f"a seed loads at most {SEED_LIMIT} rows, and this one has "
            f"{len(rows)}. Past that it is a dataset: load it with a pipeline, "
            "and let stevin keep the table's shape",
            ctx.loc(node),
        )
    # Every value has to be writable as a literal of its column's type. Checked
    # here rather than when the statement is built, so a bad one is a spec error
    # with a line number instead of a surprise at apply time.
    types = {column.name: column.type for column in columns}
    for number, row in enumerate(rows, start=1):
        for name, value in zip(names, row, strict=True):
            try:
                seed_literal(value, types[name])
            except ValueError as error:
                where = f" of {source}" if source else ""
                raise SpecError(
                    f"the seed sets {name} to something it can't hold, in row "
                    f"{number}{where}: {error}",
                    ctx.loc(node),
                ) from error
    return Seed(names, rows, source=source)


def _seed_value(ctx: _Ctx, node: Node) -> str | None:
    """One value from an inline row, as text.

    Whatever YAML made of it — a number, a boolean, a date — is taken as it was
    written, because the column's type decides what it means. A YAML `null` is
    SQL NULL.
    """
    if not isinstance(node, ScalarNode):
        raise SpecError("a seed value is a single value", ctx.loc(node))
    if node.tag.endswith(":null"):
        return None
    return str(node.value)


def _read_grants(
    ctx: _Ctx, node: Node, *, allowed: frozenset[str] = TABLE_PRIVILEGES
) -> tuple[Grant, ...]:
    if ctx.engine == "postgres" and allowed is TABLE_PRIVILEGES:
        # MODIFY still reads as INSERT, UPDATE and DELETE (stevin.postgres).
        allowed = TABLE_PRIVILEGES | POSTGRES_TABLE_PRIVILEGES
    grants: list[Grant] = []
    seen: set[str] = set()
    for item in _sequence(ctx, node, "grants"):
        entry = _mapping(ctx, item, "a grant")
        _known_keys(entry, allowed=GRANT_KEYS, what="a grant")
        principal = _string(
            ctx, _require(ctx, entry, item, "principal", "a grant"), "principal"
        )
        if principal in seen:
            raise SpecError(
                f"{principal!r} is granted twice — list its privileges once",
                ctx.loc(item),
            )
        seen.add(principal)
        privileges_node = _require(ctx, entry, item, "privileges", "a grant")
        privileges: list[str] = []
        for privilege_node in _sequence(ctx, privileges_node, "privileges"):
            raw = _string(ctx, privilege_node, "privilege")
            try:
                privileges.append(privilege_sql(raw, allowed))
            except ValueError as error:
                raise SpecError(str(error), ctx.loc(privilege_node)) from error
        grants.append(Grant(principal, tuple(privileges)))
    return tuple(grants)


# ---------------------------------------------------------------------------
# project config
# ---------------------------------------------------------------------------

CONFIG_KEYS = {
    "version",
    "specs",
    "targets",
    "history_schema",
    "schemas",
    "bundle",
    "manage",
    "owned_elsewhere",
    "dbt",
    "contract_roles",
    "review",
}
DBT_KEYS = {"manifest"}
TARGET_KEYS = {
    "vars",
    "warehouse_id",
    "mode",
    "profile",
    "default",
    "engine",
    "lakebase",
}
#: What a target's `lakebase:` may say.
LAKEBASE_KEYS = {"endpoint", "instance", "database"}
#: What `engine:` on a target may say.
ENGINES = ("databricks", "postgres")


def find_project_file(start: Path) -> Path:
    """Walk up from `start` looking for a `stevin.yml`.

    A file under the project file's former name is found too, in the same
    directory and after today's — so where both exist, `stevin.yml` is the one.
    """
    for directory in [start, *start.parents]:
        for name in FOUND_AS:
            candidate = directory / name
            if candidate.is_file():
                return candidate
    raise FileNotFoundError(
        f"no {CONFIG_NAMES[0]} found in {start} or any parent directory"
    )


def project_file(root: Path) -> Path:
    """The project file in `root`, under whichever of its names it has."""
    for name in FOUND_AS:
        if (root / name).is_file():
            return root / name
    return root / CONFIG_NAMES[0]


def load_project(path: Path, environ: Mapping[str, str] | None = None) -> Project:
    """Read a `stevin.yml` — and the bundle it names, if any.

    `environ` supplies a bundle's `BUNDLE_VAR_<name>` overrides; it is passed in
    rather than read here so that loading stays a function of its arguments.
    """
    ctx = _Ctx(path, raw=True)
    node = _compose(path)
    if node is None:
        raise SpecError("config file is empty", Loc(path, 1, 1))
    items = _mapping(ctx, node, "the config")
    _known_keys(items, allowed=CONFIG_KEYS, what="the config")

    root = path.parent
    spec_paths: tuple[Path, ...] = (root / "tables",)
    if "specs" in items:
        spec_paths = tuple(
            root / entry for entry in _string_list(ctx, items["specs"][0], "specs")
        )
    history_schema = None
    if "history_schema" in items:
        history_schema = _string(ctx, items["history_schema"][0], "history_schema")

    targets: list[Target] = []
    target_locs: dict[str, Loc] = {}
    if "targets" in items:
        for name, (target_node, key_loc) in _mapping(
            ctx, items["targets"][0], "targets"
        ).items():
            targets.append(_read_target(ctx, name, target_node))
            target_locs[name] = key_loc

    bundle_path: Path | None = None
    marked = [
        t.name
        for t, default in zip(targets, _defaults(ctx, items), strict=True)
        if default
    ]
    default_target = marked[0] if marked else None
    own_targets: tuple[Target, ...] = ()
    if "bundle" in items:
        bundle_node = items["bundle"][0]
        bundle_path = root / _string(ctx, bundle_node, "bundle")
        try:
            bundle = read_bundle(bundle_path, environ)
        except BundleError as error:
            raise SpecError(str(error), ctx.loc(bundle_node)) from error
        for target in targets:
            if bundle.target(target.name) is None:
                known = ", ".join(t.name for t in bundle.targets)
                raise SpecError(
                    f"target {target.name!r} isn't in the bundle (its targets: {known})",
                    target_locs[target.name],
                )
        own_targets = tuple(targets)
        own = {target.name: target for target in targets}
        targets = [_from_bundle(entry, own.get(entry.name)) for entry in bundle.targets]
        default_target = default_target or bundle.default
    if default_target is None and len(targets) == 1:
        default_target = targets[0].name

    schema_modes: list[tuple[str, Mode]] = []
    schema_modes_locs: list[tuple[str, Loc]] = []
    if "schemas" in items:
        for schema, (mode_node, key_loc) in _mapping(
            ctx, items["schemas"][0], "schemas"
        ).items():
            parts = key_parts(schema)
            if len(parts) != 2 or not all(parts):
                raise SpecError(
                    f"schemas are keyed catalog.schema, e.g. ${{catalog}}.sales — "
                    f"not {schema!r}",
                    key_loc,
                )
            schema_modes.append((schema, _read_mode(ctx, mode_node)))
            schema_modes_locs.append((schema, key_loc))

    manage = _read_manage(ctx, items["manage"][0]) if "manage" in items else EVERYTHING

    owned_elsewhere: list[tuple[str, str]] = []
    owned_elsewhere_locs: list[tuple[str, Loc]] = []
    if "owned_elsewhere" in items:
        for pattern, (owner_node, key_loc) in _mapping(
            ctx, items["owned_elsewhere"][0], "owned_elsewhere"
        ).items():
            parts = key_parts(pattern)
            if len(parts) != 3 or not all(parts):
                raise SpecError(
                    "owned_elsewhere is keyed catalog.schema.table, with * for any "
                    f"part — e.g. ${{catalog}}.silver.* — not {pattern!r}",
                    key_loc,
                )
            owner = _string(ctx, owner_node, f"the owner of {pattern!r}").strip()
            if not owner:
                raise SpecError(
                    f"say who owns {pattern!r}: dbt, dlt, a team's name, or unknown",
                    ctx.loc(owner_node),
                )
            owned_elsewhere.append((pattern, owner))
            owned_elsewhere_locs.append((pattern, key_loc))

    dbt_manifest: Path | None = None
    if "dbt" in items:
        dbt_items = _mapping(ctx, items["dbt"][0], "dbt")
        _known_keys(dbt_items, allowed=DBT_KEYS, what="dbt")
        manifest_node = _require(ctx, dbt_items, items["dbt"][0], "manifest", "dbt")
        dbt_manifest = root / _string(ctx, manifest_node, "dbt.manifest")

    contract_roles: list[tuple[str, tuple[str, ...]]] | None = None
    contract_roles_locs: list[tuple[str, Loc]] = []
    if ROLES_KEY in items:
        if not manage.manages("grants"):
            raise SpecError(
                f"`{ROLES_KEY}` makes grants from a data contract's roles, and "
                "`manage.grants: false` says grants are set somewhere else. Take "
                "one of the two out",
                items[ROLES_KEY][1],
            )
        contract_roles = []
        for role, (principals_node, key_loc) in _mapping(
            ctx, items[ROLES_KEY][0], ROLES_KEY
        ).items():
            what = f"the principals of role {role!r}"
            principals = (
                _string_list(ctx, principals_node, what)
                if isinstance(principals_node, SequenceNode)
                else (_string(ctx, principals_node, what),)
            )
            if not all(principal.strip() for principal in principals):
                raise SpecError(
                    f"{ROLES_KEY}: role {role!r} has an empty principal. Name a "
                    "user, a group or a service principal, or write `[]` for nobody",
                    ctx.loc(principals_node),
                )
            contract_roles.append((role, principals))
            contract_roles_locs.append((role, key_loc))

    return Project(
        root=root,
        spec_paths=spec_paths,
        targets=tuple(targets),
        history_schema=history_schema,
        schema_modes=tuple(schema_modes),
        schema_modes_locs=tuple(schema_modes_locs),
        default_target=default_target,
        bundle=bundle_path,
        own_targets=own_targets,
        manage=manage,
        owned_elsewhere=tuple(owned_elsewhere),
        owned_elsewhere_locs=tuple(owned_elsewhere_locs),
        dbt_manifest=dbt_manifest,
        contract_roles=tuple(contract_roles) if contract_roles is not None else None,
        contract_roles_locs=tuple(contract_roles_locs),
        review=_read_review(ctx, items["review"][0]) if "review" in items else (),
    )


def _read_review(ctx: _Ctx, node: Node) -> tuple[tuple[str, ReviewSeverity], ...]:
    """`review:` — a review code to `error`, `warning` or `off`."""
    out: list[tuple[str, ReviewSeverity]] = []
    for code, (value, loc) in _mapping(ctx, node, "review").items():
        if code not in CODES:
            raise SpecError(
                f"review: {code!r} is not a review code (they are {', '.join(CODES)})",
                loc,
            )
        # YAML 1.1 reads a bare `off` as false: that is what it means here.
        if isinstance(value, ScalarNode) and value.value.lower() in {
            "off",
            "false",
            "no",
        }:
            severity = "off"
        else:
            severity = _string(ctx, value, code)
        if severity not in SEVERITIES:
            raise SpecError(
                f"review: {code} must be one of {', '.join(SEVERITIES)}, "
                f"not {severity!r}",
                ctx.loc(value),
            )
        out.append((code, severity))
    return tuple(out)


def _read_nolint(ctx: _Ctx, node: Node) -> tuple[str, ...]:
    """`nolint:` on a table — review codes this table's plan may raise."""
    codes = _string_list(ctx, node, "nolint")
    for code in codes:
        if code not in CODES:
            raise SpecError(
                f"nolint: {code!r} is not a review code (they are {', '.join(CODES)})",
                ctx.loc(node),
            )
    return tuple(codes)


def _defaults(ctx: _Ctx, items: dict[str, tuple[Node, Loc]]) -> list[bool]:
    """Which of the config's own targets say `default: true`, in order."""
    if "targets" not in items:
        return []
    found: list[bool] = []
    for name, (node, _) in _mapping(ctx, items["targets"][0], "targets").items():
        entry = _mapping(ctx, node, f"target {name!r}")
        found.append("default" in entry and _bool(ctx, entry["default"][0], "default"))
    if sum(found) > 1:
        raise SpecError(
            "only one target can be the default", ctx.loc(items["targets"][0])
        )
    return found


def as_deployed(
    project: Project, target: Target, *, executable: str = "databricks"
) -> Target:
    """`target` as the Databricks CLI resolves the project's bundle for it.

    A bundle's real values are the CLI's: it fills in every `${var.…}`, runs
    `lookup:` variables against the workspace, and names each object the way a
    deploy would. So it is asked first, once per command.

    Raises `BundleError`, with the CLI's own words, when the CLI is there and
    fails — without credentials, say: a bundle that doesn't resolve has no
    names to plan against. What stevin read from the file stands in only on
    a machine with no CLI at all. `Project.resolve` is the same thing, and
    says more about it.

    `stevin.yml` keeps the last word either way: its `vars`, `profile` and
    `mode` go on top of whatever the bundle says.
    """
    return project.resolve(target, executable=executable)


def as_written(target: Target) -> Target:
    """`target` as the bundle *file* has it — for `validate`, which runs nothing.

    Asking the Databricks CLI is a workspace and a network. So what only the
    CLI could settle stays unknown here, and a spec that uses it is told that
    this command didn't ask, rather than to install something.
    """
    return _because(target, NOT_ASKED)


def _because(target: Target, reason: str | None) -> Target:
    """`target`, with the reason the CLI gave attached to what stayed unknown.

    Whatever only the bundle's CLI could have settled is unknown here, and the
    message a spec gets should say what actually happened — "two profiles match
    this host", not "install the Databricks CLI" when it is installed.
    """
    if reason is None:
        return target
    return replace(
        target,
        unresolved=tuple(
            (name, f"{was}; {reason}" if name.startswith("resources.") else was)
            for name, was in target.unresolved
        ),
    )


def _from_bundle(entry: BundleTarget, own: Target | None) -> Target:
    """A bundle target, with what stevin.yml says about it on top.

    stevin.yml wins where both speak: its `vars` override the bundle's
    variables, its `profile` the bundle's workspace. `warehouse_id` falls back to
    the bundle's variable of that name.
    """
    variables = dict(entry.variables)
    if own is not None:
        variables |= own.variables_map()
    unresolved = {k: v for k, v in entry.unresolved if k not in variables}
    for resource in entry.resources:
        if resource.unreadable is not None:
            for reference in resource.reference_names():
                unresolved.setdefault(reference, resource.unreadable)
    warehouse_id = own.warehouse_id if own else None
    lookup = None
    if warehouse_id is None:
        warehouse_id = variables.get(WAREHOUSE_VARIABLE)
        lookup = entry.warehouse_lookup if warehouse_id is None else None
    return Target(
        name=entry.name,
        variables=tuple(sorted(variables.items())),
        warehouse_id=warehouse_id,
        mode=own.mode if own else "additive",
        profile=(own.profile if own else None) or entry.profile,
        host=entry.host,
        unresolved=tuple(sorted(unresolved.items())),
        warehouse_lookup=lookup,
        resources=entry.resources,
    )


def _read_manage(ctx: _Ctx, node: Node) -> Manage:
    """`manage:` — what stevin looks after here, and what it leaves alone.

    Everything is managed unless this says otherwise, so a project that says
    nothing behaves as it always did.
    """
    elsewhere: list[str] = []
    for aspect, (value_node, key_loc) in _mapping(ctx, node, "manage").items():
        if aspect not in MANAGEABLE:
            known = ", ".join(sorted(MANAGEABLE))
            raise SpecError(
                f"stevin can't hand over {aspect!r} (it can hand over: {known})",
                key_loc,
            )
        if not _bool(ctx, value_node, f"manage.{aspect}"):
            elsewhere.append(aspect)
    return Manage(tuple(sorted(elsewhere)))


def _read_mode(ctx: _Ctx, node: Node) -> Mode:
    raw = _string(ctx, node, "mode")
    if raw not in {"additive", "strict"}:
        raise SpecError(
            f"mode must be 'additive' or 'strict', not {raw!r}", ctx.loc(node)
        )
    return "additive" if raw == "additive" else "strict"


def _read_target(ctx: _Ctx, name: str, node: Node) -> Target:
    items = _mapping(ctx, node, f"target {name!r}")
    _known_keys(items, allowed=TARGET_KEYS, what=f"target {name!r}")
    variables: tuple[tuple[str, str], ...] = ()
    if "vars" in items:
        variables = _string_map(ctx, items["vars"][0], f"vars of target {name!r}")
    warehouse_id = None
    if "warehouse_id" in items:
        warehouse_id = _string(ctx, items["warehouse_id"][0], "warehouse_id")
    mode: Mode = "additive"
    if "mode" in items:
        mode = _read_mode(ctx, items["mode"][0])
    profile = None
    if "profile" in items:
        profile = _string(ctx, items["profile"][0], "profile")
    engine: Engine = "databricks"
    if "engine" in items:
        raw = _string(ctx, items["engine"][0], "engine")
        if raw not in ENGINES:
            raise SpecError(
                f"engine must be one of {', '.join(ENGINES)}, not {raw!r}",
                ctx.loc(items["engine"][0]),
            )
        engine = "postgres" if raw == "postgres" else "databricks"
    lakebase = None
    if "lakebase" in items:
        lakebase = _read_lakebase(ctx, items["lakebase"][0])
        if "engine" in items and engine != "postgres":
            raise SpecError(
                "a lakebase target is a Postgres one: drop engine, or say postgres",
                ctx.loc(items["engine"][0]),
            )
        engine = "postgres"
    return Target(
        name, variables, warehouse_id, mode, profile, engine=engine, lakebase=lakebase
    )


def _read_lakebase(ctx: _Ctx, node: Node) -> Lakebase:
    items = _mapping(ctx, node, "lakebase")
    _known_keys(items, allowed=LAKEBASE_KEYS, what="lakebase")
    found = {
        key: _string(ctx, items[key][0], key)
        for key in sorted(LAKEBASE_KEYS)
        if key in items
    }
    if ("endpoint" in found) == ("instance" in found):
        raise SpecError(
            "lakebase needs one of endpoint (Autoscaling: projects/<p>/branches/<b>/"
            "endpoints/<e>) or instance (Provisioned), not both",
            ctx.loc(node),
        )
    return Lakebase(
        endpoint=found.get("endpoint"),
        instance=found.get("instance"),
        database=found.get("database", "databricks_postgres"),
    )


def spec_files(project: Project) -> tuple[Path, ...]:
    """Every spec file a project points at, in a stable order.

    Raises `SpecError` naming the project file when one of its `specs:` entries
    isn't there — a typo in that list is a mistake in a file, like any other,
    and deserves the same kind of message rather than a traceback.
    """
    found: list[Path] = []
    for entry in project.spec_paths:
        if entry.is_dir():
            for suffix in SPEC_SUFFIXES:
                found.extend(sorted(entry.rglob(f"*{suffix}")))
        elif entry.is_file():
            found.append(entry)
        else:
            where = project_file(project.root)
            try:
                shown = entry.relative_to(project.root)
            except ValueError:  # pragma: no cover - an absolute path elsewhere
                shown = entry
            raise SpecError(
                f"`specs:` points at {shown.as_posix()}, which isn't there. Make "
                "it, or take it out of the list",
                Loc(where, 1, 1),
            )
    return tuple(sorted(set(found)))


def load_specs(project: Project, target: Target) -> tuple[LoadedSpec, ...]:
    """Load every spec in a project, rendered for one target."""
    variables = target.variables_map()
    unresolved = target.unresolved_map()
    roles = project.roles(target)
    return tuple(
        LoadedSpec(
            path,
            load_spec(path, variables, unresolved, project.manage, roles, target.engine),
        )
        for path in spec_files(project)
    )


#: Type names Postgres has and Unity Catalog doesn't: not misspelt on a
#: Postgres target (`stevin.postgres.types.NATIVE`).
POSTGRES_TYPES = frozenset(
    {"uuid", "json", "jsonb", "timestamptz", "inet", "time", "interval"}
)


def _native_to(engine: Engine, diagnostic: Diagnostic) -> bool:
    """Whether a warning about an unknown type names one the engine has."""
    if engine != "postgres" or "unknown type" not in diagnostic.message:
        return False
    return any(f"unknown type {name!r}" in diagnostic.message for name in POSTGRES_TYPES)


# ---------------------------------------------------------------------------
# linting
# ---------------------------------------------------------------------------

# Liquid clustering takes at most four columns — verified live
# (DELTA_CLUSTER_BY_INVALID_NUM_COLUMNS). The limit has moved before.
# https://docs.databricks.com/aws/en/delta/clustering
MAX_CLUSTER_COLUMNS = 4


def shared_names(
    files: Sequence[LoadedSpec], shown: Callable[[Path], str] = Path.as_posix
) -> tuple[Diagnostic, ...]:
    """Two files that describe one name: an error on the later, naming the first.

    Two specs for one table planned two creates — the second a no-op — and then,
    once the table was there, a drop of every column the second file lacked.
    Names are compared the way the catalog compares them, whatever their case
    and after variables, and across kinds: Unity Catalog lets a function share
    a table's name, but a plan is keyed by name, so stevin doesn't.
    """
    first: dict[str, Path] = {}
    found: list[Diagnostic] = []
    for loaded in files:
        name = loaded.table.name.lower()
        if name not in first:
            first[name] = loaded.path
            continue
        found.append(
            Diagnostic(
                "error",
                f"{name} is described here and in {shown(first[name])}. stevin keys "
                "a plan by name, so one name takes one spec: remove one, or rename it",
                shown(loaded.path),
            )
        )
    return tuple(found)


UNREFERENCED_FUNCTION = (
    "a function spec is only for a column mask or row filter; general SQL "
    "functions belong to your transformation tool"
)


def unreferenced_functions(
    files: Sequence[LoadedSpec], shown: Callable[[Path], str] = Path.as_posix
) -> tuple[Diagnostic, ...]:
    """A function spec that no column mask or row filter in the project names.

    A function spec exists so the function a mask or a row filter needs is
    created in the same plan, before the tables that use it. Any other SQL
    function is a transformation tool's business — or a bundle's — and a spec
    for one is refused rather than quietly kept, so stevin doesn't become the
    place UDFs accumulate. Names are compared as the catalog compares them.
    """
    named: set[str] = set()
    for loaded in files:
        if not isinstance(loaded.table, Table):
            continue
        named.update(c.mask.function for c in loaded.table.columns if c.mask)
        named.update(c.mask.function for c in loaded.table.governed_columns if c.mask)
        if loaded.table.row_filter is not None:
            named.add(loaded.table.row_filter.function)
    return tuple(
        Diagnostic(
            "error",
            f"{loaded.table.name} is named by no column mask or row filter in this "
            f"project: {UNREFERENCED_FUNCTION}",
            shown(loaded.path),
        )
        for loaded in files
        if isinstance(loaded.table, Function) and loaded.table.name.lower() not in named
    )


def owned_diagnostics(
    files: Sequence[LoadedSpec],
    owners: Owners | None,
    shown: Callable[[Path], str] = Path.as_posix,
) -> tuple[Diagnostic, ...]:
    """What the project's own files say about whose table a spec names.

    A spec for a table that is dbt's is an error: dbt's config carries grants
    and tags, and a `table` materialisation recreates the table, so two writers
    would fight. A spec with no columns' types — one that governs a table
    another tool makes — is a warning when nothing here says whose it is: the
    plan will accept it if the table turns out to be a dlt pipeline's, and
    refuse it otherwise. A spec with types for a table the files give an owner
    is an error too: the shape is theirs.
    """
    found: list[Diagnostic] = []
    for loaded in files:
        spec = loaded.table
        if not isinstance(spec, Table | View):
            continue
        owner = owners.owner_of(spec.name) if owners else None
        if owner == DBT:
            found.append(Diagnostic("error", dbt_refusal(spec.name), shown(loaded.path)))
        elif isinstance(spec, Table) and spec.governance_only:
            if owner is None:
                found.append(
                    Diagnostic(
                        "warning",
                        f"{spec.name} has no columns' types, so it governs a table "
                        "another tool makes — nothing here says whose; the plan "
                        "accepts it if the table is a dlt pipeline's, and otherwise "
                        "asks you to name the owner in owned_elsewhere",
                        shown(loaded.path),
                    )
                )
        elif owner is not None:
            from stevin.owned import shape_refusal

            found.append(
                Diagnostic("error", shape_refusal(spec.name, owner), shown(loaded.path))
            )
    return tuple(found)


def validate_spec(spec: Relation, where: str) -> tuple[Diagnostic, ...]:
    """Lint a table, a view, a function or a schema."""
    if isinstance(spec, View):
        return validate_view(spec, where)
    if isinstance(spec, Function):
        return validate_function(spec, where)
    if isinstance(spec, Schema):
        return validate_schema(spec, where)
    if isinstance(spec, Volume):
        return validate_volume(spec, where)
    return validate_table(spec, where)


def validate_volume(volume: Volume, where: str) -> tuple[Diagnostic, ...]:
    if len(volume.parts) != 3:
        return (
            Diagnostic(
                "error",
                f"volume name {volume.name!r} must be catalog.schema.volume",
                where,
            ),
        )
    return ()


def validate_schema(schema: Schema, where: str) -> tuple[Diagnostic, ...]:
    if len(schema.parts) != 2:
        return (
            Diagnostic(
                "error", f"schema name {schema.name!r} must be catalog.schema", where
            ),
        )
    return ()


def _not_null_in_collections(
    data_type: DataType, path: str, *, inside: bool
) -> list[str]:
    """Paths of NOT NULL fields that sit inside an array or a map."""
    found: list[str] = []
    match data_type:
        case Struct(fields=fields):
            for field in fields:
                here = f"{path}.{field.name}"
                if inside and not field.nullable:
                    found.append(here)
                found.extend(_not_null_in_collections(field.type, here, inside=inside))
        case Array(element=element):
            found.extend(
                _not_null_in_collections(element, f"{path}.element", inside=True)
            )
        case Map(key=key, value=value):
            found.extend(_not_null_in_collections(key, f"{path}.key", inside=True))
            found.extend(_not_null_in_collections(value, f"{path}.value", inside=True))
        case _:
            pass
    return found


def validate_function(function: Function, where: str) -> tuple[Diagnostic, ...]:
    found: list[Diagnostic] = []
    if len(function.parts) != 3:
        found.append(
            Diagnostic(
                "error",
                f"function name {function.name!r} must be catalog.schema.function",
                where,
            )
        )
    names = [p.name.casefold() for p in function.parameters]
    for name in sorted({n for n in names if names.count(n) > 1}):
        found.append(Diagnostic("error", f"parameter {name!r} is declared twice", where))
    return tuple(found)


def validate_view(view: View, where: str) -> tuple[Diagnostic, ...]:
    found: list[Diagnostic] = []
    if len(view.parts) != 3:
        found.append(
            Diagnostic(
                "error",
                f"view name {view.name!r} must be catalog.schema.view "
                "(three parts, after variable substitution)",
                where,
            )
        )
    if VARIABLE.search(view.query):
        found.append(
            Diagnostic("error", "the query still contains an unsubstituted ${…}", where)
        )
    return tuple(found)


def validate_table(table: Table, where: str) -> tuple[Diagnostic, ...]:
    """Lint a spec that already parsed. Offline: no workspace, no network."""
    found: list[Diagnostic] = []

    def error(message: str) -> None:
        found.append(Diagnostic("error", message, where))

    def warn(message: str) -> None:
        found.append(Diagnostic("warning", message, where))

    if len(table.parts) != 3:
        error(
            f"table name {table.name!r} must be catalog.schema.table "
            "(three parts, after variable substitution)"
        )
    for note in table.contract_notes:
        warn(note)
    if table.governance_only:
        # Nothing here names a column the spec itself declares; what it
        # governs is checked against the live table when the plan is made.
        return tuple(found)
    for key, _ in table.properties:
        if key in MAINTAINED_PROPERTIES:
            error(f"property {key!r} is maintained by Delta itself; don't declare it")
    if table.renamed_from is not None:
        old = table.renamed_from.split(".")
        if table.renamed_from == table.name:
            error("renamed_from names the table itself")
        elif len(old) != 3:
            error(
                f"renamed_from {table.renamed_from!r} must be the old table's name, "
                "alone or as catalog.schema.table"
            )
        elif old[:2] != table.name.split(".")[:2]:
            # Unity Catalog can move a table to another schema of the same
            # catalog (verified live), but stevin plans a schema at a time: a
            # table renamed from elsewhere would be read as missing and created.
            error(
                "renamed_from must be in the same schema: a rename can't move a "
                "table to another schema or catalog"
            )

    # Delta column names ignore case, so `id` and `ID` are the same column.
    seen: set[str] = set()
    for column in table.columns:
        if column.name.casefold() in seen:
            error(f"duplicate column {column.name!r} (column names ignore case)")
        seen.add(column.name.casefold())

    for column in table.columns:
        _lint_field(column, column.name, table, error, warn)
        for path in _not_null_in_collections(column.type, column.name, inside=False):
            # Verified live: DELTA_NESTED_NOT_NULL_CONSTRAINT.
            error(
                f"{path} is NOT NULL inside an array or map, which Delta doesn't "
                "support — only a struct's own fields can be NOT NULL"
            )
    names = {column.name.casefold() for column in table.columns}
    for check in table.checks():
        for missing in sorted(referenced_columns(check.expression) - names):
            error(f"check {check.name!r} uses {missing!r}, which isn't a column")
    for column in table.columns:
        if column.generated is None:
            continue
        for missing in sorted(referenced_columns(column.generated) - names):
            error(
                f"generated column {column.name!r} uses {missing!r}, which isn't a column"
            )

    for name in table.cluster_by:
        if name.casefold() not in seen:
            error(f"cluster_by column {name!r} is not in the spec")
    for name in table.partitioned_by or ():
        if name.casefold() not in seen:
            error(f"partitioned_by column {name!r} is not in the spec")
    if table.partitioned_by and (table.cluster_by or table.cluster_auto):
        # SPECIFY_CLUSTER_BY_WITH_PARTITIONED_BY_IS_NOT_ALLOWED — verified live.
        error(
            "partitioned_by and cluster_by together: Delta takes one or the other. "
            "Liquid clustering is the one Databricks recommends"
        )
    if table.row_filter is not None:
        for name in table.row_filter.columns:
            if name.casefold() not in seen:
                error(f"row filter column {name!r} is not in the spec")
    if len(table.cluster_by) > MAX_CLUSTER_COLUMNS:
        warn(
            f"{len(table.cluster_by)} clustering columns; Databricks takes at most "
            f"{MAX_CLUSTER_COLUMNS}"
        )

    primary_key = table.primary_key()
    if primary_key is not None:
        for name in primary_key.columns:
            column = table.column(name)
            if column is None:
                error(f"primary key column {name!r} is not in the spec")
            elif column.nullable:
                # https://docs.databricks.com/aws/en/tables/constraints
                error(f"primary key column {name!r} must be declared nullable: false")
    if len([c for c in table.constraints if isinstance(c, PrimaryKey)]) > 1:
        error("a table can have at most one primary key")

    for key in table.foreign_keys():
        for name in key.columns:
            if table.column(name) is None:
                error(f"foreign key column {name!r} is not in the spec")

    check_names = [check.name for check in table.checks()]
    for name in check_names:
        if check_names.count(name) > 1:
            error(f"duplicate check constraint {name!r}")

    return tuple(found)


def _lint_field(
    field: Field,
    path: str,
    table: Table,
    error: Callable[[str], None],
    warn: Callable[[str], None],
) -> None:
    if field.tags and "." in path:
        error(f"{path}: tags go on columns, not on fields inside them")
    if field.mask is not None and "." in path:
        error(f"{path}: masks go on columns, not on fields inside them")
    generation = [
        what
        for what, value in (
            ("identity", field.identity),
            ("generated", field.generated),
            ("default", field.default),
        )
        if value is not None
    ]
    if generation and "." in path:
        error(f"{path}: {generation[0]} goes on columns, not on fields inside them")
    if len(generation) > 1:
        error(f"{path}: a column takes one of identity, generated and default, not both")
    if field.identity is not None and render_type(field.type) != "bigint":
        # https://docs.databricks.com/aws/en/delta/generated-columns
        error(f"{path}: an identity column must be bigint")
    if field.mask is not None:
        for name in field.mask.using_columns:
            if table.column(name) is None:
                error(f"{path}: mask uses column {name!r}, which is not in the spec")

    if field.using is not None and "." in path:
        error(
            f"{path}: `using` applies to whole columns only — put the expression on "
            f"{path.split('.')[0]!r} and build the value there"
        )

    if field.renamed_from is not None:
        if field.renamed_from == field.name:
            error(f"{path}: renamed_from is the same as the column name")
        elif "." not in path and table.column(field.renamed_from) is not None:
            error(
                f"{path}: renamed_from {field.renamed_from!r} is itself a column in "
                "this spec — one of the two is wrong"
            )

    match field.type:
        case Primitive() as primitive if not primitive.known:
            warn(f"{path}: unknown type {primitive.name!r} — is it spelled right?")
        case Struct(fields):
            names: set[str] = set()
            for member in fields:
                if member.name.casefold() in names:
                    error(f"{path}: duplicate field {member.name!r} (names ignore case)")
                names.add(member.name.casefold())
                _lint_field(member, f"{path}.{member.name}", table, error, warn)
        case Array(element, _):
            _lint_field(Field("element", element), f"{path}.element", table, error, warn)
        case Map(key, value):
            _lint_field(Field("key", key), f"{path}.key", table, error, warn)
            _lint_field(Field("value", value), f"{path}.value", table, error, warn)
        case _:
            pass


# ---------------------------------------------------------------------------
# writing specs back out (the inverse of `load_table`, kept next to it)
# ---------------------------------------------------------------------------


def spec_properties(table: Table) -> dict[str, str]:
    """The properties an imported spec declares, in either format.

    Delta's own bookkeeping and stevin's marker are not intent — a spec that
    declared them would fight Delta for them — and the platform's defaults
    aren't the table's.
    """
    return {
        key: value
        for key, value in table.properties
        if (not is_bookkeeping(key) or key in PREREQUISITE_PROPERTIES)
        and not is_platform_default(key, value)
    }


def with_catalog_variable(name: str, catalog: str, variable: str | None) -> str:
    """`dev.sales.customers` -> `${catalog}.sales.customers`, when the name is in
    the catalog the variable stands for."""
    first, dot, rest = name.partition(".")
    if variable and dot and first.lower() == catalog.lower():
        return f"${{{variable}}}.{rest}"
    return name


def _with_catalog_variable(
    document: dict[str, object], table: str, variable: str | None
) -> dict[str, object]:
    """A foreign key into the same catalog refers to it through the variable
    too, or the imported spec would point every target at one catalog."""
    body = document.get("foreign_key")
    if isinstance(body, dict) and isinstance(body.get("references"), str):
        catalog = table.partition(".")[0]
        body = {
            **body,
            "references": with_catalog_variable(body["references"], catalog, variable),
        }
        return {"foreign_key": body}
    return document


def dump_spec(
    table: Relation,
    *,
    catalog_variable: str | None = None,
    manage: Manage = EVERYTHING,
) -> str:
    """Render a table or view as a spec file, the way `import` writes it.

    Types are written in the string notation, which carries nested comments and
    nullability, so the result round-trips through `load_table` unchanged.
    `catalog_variable` puts the catalog back behind a `${var}`, so one imported
    spec serves every target. `manage` leaves out what this project hands to
    another tool, so `import` never writes a key `validate` would refuse.
    """
    return _written(
        spec_document(table, catalog_variable=catalog_variable, manage=manage)
    )


def _written(document: Mapping[str, object]) -> str:
    return yaml.dump(
        dict(document),
        Dumper=_SpecDumper,
        sort_keys=False,
        default_flow_style=False,
        width=100,
    )


def spec_document(
    table: Relation,
    *,
    catalog_variable: str | None = None,
    manage: Manage = EVERYTHING,
) -> dict[str, object]:
    """The spec for a relation as a plain document — what `dump_spec` writes.

    Separate from the writing so that `adopt` can compare this with the document
    a file already holds, and edit only where the two differ.
    """
    table = strip(table, manage)
    name = table.name
    if catalog_variable:
        _, _, rest = name.partition(".")
        name = f"${{{catalog_variable}}}.{rest}"
    if isinstance(table, View):
        return _view_document(table, name)
    if isinstance(table, Function):
        return _function_document(table, name)
    if isinstance(table, Schema):
        return _securable_document("schema", table, name)
    if isinstance(table, Volume):
        return _securable_document("volume", table, name)

    document: dict[str, object] = {"table": name}
    if table.comment is not None:
        document["comment"] = table.comment
    if table.owner:
        document["owner"] = table.owner
    if table.governance_only:
        return _governance_document(document, table)
    if table.from_contract is not None:
        return _contract_document(document, table)
    if table.cluster_auto:
        # The live keys are Databricks' choice; the spec only asks for AUTO.
        document["cluster_by"] = "auto"
    elif table.cluster_by:
        document["cluster_by"] = list(table.cluster_by)
    if table.partitioned_by is not None:
        document["partitioned_by"] = list(table.partitioned_by)
    if table.tags or table.removed_tags:
        document["tags"] = _settable(table.tags, table.removed_tags)
    properties = spec_properties(table)
    if properties or table.removed_properties:
        document["properties"] = _settable(
            tuple(properties.items()), table.removed_properties
        )
    document["columns"] = [_column_document(column) for column in table.columns]
    constraints = [
        constraint
        for constraint in (_constraint_document(c) for c in table.constraints)
        if constraint is not None
    ]
    if constraints:
        document["constraints"] = [
            _with_catalog_variable(c, table.name, catalog_variable) for c in constraints
        ]
    if table.row_filter is not None:
        document["row_filter"] = {
            "function": table.row_filter.function,
            "columns": list(table.row_filter.columns),
        }
    if table.grants:
        document["grants"] = [
            {"principal": grant.principal, "privileges": list(grant.privileges)}
            for grant in table.grants
        ]
    # What only a file says. A live table has none of these, so `import` never
    # writes one; `adopt` edits a file that may have them, and a document that
    # left them out would be a document that deletes them.
    if table.seed is not None:
        document["seed"] = table.seed.source or [
            {
                name: value
                for name, value in zip(table.seed.columns, row, strict=True)
                if value is not None
            }
            for row in table.seed.rows
        ]
    if table.renamed_from:
        document["renamed_from"] = table.renamed_from
    return document


def _contract_document(document: dict[str, object], table: Table) -> dict[str, object]:
    """A spec whose shape is a contract's: the pointer, the layout, and what
    governs it — columns only where they carry a mask or tags."""
    document["from_contract"] = table.from_contract
    if table.contract_port is not None:
        document["port"] = table.contract_port
    if table.cluster_auto:
        document["cluster_by"] = "auto"
    elif table.cluster_by:
        document["cluster_by"] = list(table.cluster_by)
    if table.partitioned_by is not None:
        document["partitioned_by"] = list(table.partitioned_by)
    properties = spec_properties(table)
    if properties or table.removed_properties:
        document["properties"] = _settable(
            tuple(properties.items()), table.removed_properties
        )
    governed = Table(
        name=table.name,
        columns=(),
        tags=table.tags,
        removed_tags=table.removed_tags,
        # The spec's own: what a contract's roles grant is read from the
        # contract each time, and is never written here as the spec's.
        grants=table.own_grants if table.own_grants is not None else table.grants,
        row_filter=table.row_filter,
        governed_columns=tuple(
            GovernedColumn(
                column.name,
                tags=column.tags,
                removed_tags=column.removed_tags,
                mask=column.mask,
            )
            for column in table.columns
            if column.tags or column.removed_tags or column.mask is not None
        ),
    )
    return _governance_document(document, governed)


def _governance_document(document: dict[str, object], table: Table) -> dict[str, object]:
    """The rest of a governance-only spec: tags, columns that carry a mask or
    tags, a row filter, grants — and nothing about the shape."""
    if table.tags or table.removed_tags:
        document["tags"] = _settable(table.tags, table.removed_tags)
    columns: list[dict[str, object]] = []
    for column in table.governed_columns:
        entry: dict[str, object] = {"name": column.name}
        if column.comment is not None:
            entry["comment"] = column.comment
        if column.tags or column.removed_tags:
            entry["tags"] = _settable(column.tags, column.removed_tags)
        if column.mask is not None:
            entry["mask"] = (
                column.mask.function
                if not column.mask.using_columns
                else {
                    "function": column.mask.function,
                    "using_columns": list(column.mask.using_columns),
                }
            )
        columns.append(entry)
    if columns:
        document["columns"] = columns
    if table.row_filter is not None:
        document["row_filter"] = {
            "function": table.row_filter.function,
            "columns": list(table.row_filter.columns),
        }
    if table.grants:
        document["grants"] = [
            {"principal": grant.principal, "privileges": list(grant.privileges)}
            for grant in table.grants
        ]
    return document


def _securable_document(
    key: str, securable: Schema | Volume, name: str
) -> dict[str, object]:
    """A schema or volume spec: a comment, tags and grants."""
    document: dict[str, object] = {key: name}
    if securable.comment is not None:
        document["comment"] = securable.comment
    if securable.owner:
        document["owner"] = securable.owner
    if securable.tags or securable.removed_tags:
        document["tags"] = _settable(securable.tags, securable.removed_tags)
    if securable.grants:
        document["grants"] = [
            {"principal": grant.principal, "privileges": list(grant.privileges)}
            for grant in securable.grants
        ]
    return document


def _function_document(function: Function, name: str) -> dict[str, object]:
    document: dict[str, object] = {"function": name}
    if function.comment is not None:
        document["comment"] = function.comment
    if function.owner:
        document["owner"] = function.owner
    if function.parameters:
        document["parameters"] = [
            {"name": p.name, "type": render_type(p.type)} for p in function.parameters
        ]
    document["returns"] = render_type(function.returns)
    if function.grants:
        document["grants"] = [
            {"principal": grant.principal, "privileges": list(grant.privileges)}
            for grant in function.grants
        ]
    document["body"] = _LiteralText(function.body.strip() + "\n")
    return document


def _view_document(view: View, name: str) -> dict[str, object]:
    """A view spec. The query is written as the catalog holds it, catalog names
    and all — rewriting names inside SQL is not something to do by text search.
    """
    document: dict[str, object] = {"view": name}
    if view.comment is not None:
        document["comment"] = view.comment
    if view.owner:
        document["owner"] = view.owner
    properties = tuple((k, v) for k, v in view.properties if not is_bookkeeping(k))
    if properties or view.removed_properties:
        document["properties"] = _settable(properties, view.removed_properties)
    if view.tags or view.removed_tags:
        document["tags"] = _settable(view.tags, view.removed_tags)
    if view.grants:
        document["grants"] = [
            {"principal": grant.principal, "privileges": list(grant.privileges)}
            for grant in view.grants
        ]
    document["query"] = _LiteralText(view.query.strip() + "\n")
    return document


class _LiteralText(str):
    """Written as a `|` block, so a query reads like SQL rather than one long line."""


class _SpecDumper(yaml.SafeDumper):
    pass


_SpecDumper.add_representer(
    _LiteralText,
    lambda dumper, text: dumper.represent_scalar(
        "tag:yaml.org,2002:str", str(text), style="|"
    ),
)


def _column_document(column: Field) -> dict[str, object]:
    rendered: dict[str, object] = {"name": column.name, "type": render_type(column.type)}
    if not column.nullable:
        rendered["nullable"] = False
    # Planning hints: a spec's own, never a live column's.
    if column.renamed_from:
        rendered["renamed_from"] = column.renamed_from
    if column.using:
        rendered["using"] = column.using
    if column.comment is not None:
        rendered["comment"] = column.comment
    if column.tags or column.removed_tags:
        rendered["tags"] = _settable(column.tags, column.removed_tags)
    if column.identity is not None:
        identity = column.identity
        default_identity = identity.start == 1 and identity.increment == 1
        rendered["identity"] = (
            ("always" if identity.always else "by_default")
            if default_identity
            else {
                "generated": "always" if identity.always else "by_default",
                "start": identity.start,
                "increment": identity.increment,
            }
        )
    if column.generated is not None:
        rendered["generated"] = column.generated
    if column.default is not None:
        rendered["default"] = column.default
    if column.mask is not None:
        rendered["mask"] = (
            {
                "function": column.mask.function,
                "using_columns": list(column.mask.using_columns),
            }
            if column.mask.using_columns
            else column.mask.function
        )
    return rendered


def _constraint_document(constraint: Constraint) -> dict[str, object] | None:
    if isinstance(constraint, PrimaryKey):
        body: dict[str, object] = {"columns": list(constraint.columns)}
        if constraint.name:
            body["name"] = constraint.name
        return {"primary_key": body}
    if isinstance(constraint, Check):
        return {"check": {"name": constraint.name, "expression": constraint.expression}}
    body: dict[str, object] = {
        "columns": list(constraint.columns),
        "references": constraint.references,
        "referenced_columns": list(constraint.referenced_columns),
    }
    if constraint.name:
        body["name"] = constraint.name
    return {"foreign_key": body}
