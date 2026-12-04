"""The plan: what will run, in what order, and how much it can hurt.

A `Plan` is data. The CLI renders it, `-o plan.json` writes it out, and the
executor runs it — all from this one object, so what you reviewed and what runs
cannot drift apart.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Literal, TypeAlias

from stevin.manage import Manage
from stevin.model.change import CREATE_KINDS, Change
from stevin.model.policy import Policy
from stevin.model.view import Relation

#: What a step can cost you.
#:
#: * ``meta`` — a metadata-only change; runs directly.
#: * ``feature`` — enables a Delta table feature first; not reversible, and
#:   older readers/writers may be locked out.
#: * ``rewrite`` — rewrites the data files; slow, and expensive on big tables.
#: * ``destructive`` — drops something; refused without ``--allow-destructive``.
Risk: TypeAlias = Literal["meta", "feature", "rewrite", "destructive"]

RISK_ORDER: dict[Risk, int] = {"meta": 0, "feature": 1, "rewrite": 2, "destructive": 3}


@dataclass(frozen=True, slots=True)
class Step:
    """One statement, and everything needed to run it safely.

    `change` is the index of the change this step implements, in the plan's own
    change order. A prerequisite carries the index of the change that needed it,
    which is what lets a renderer nest "enable columnMapping" under the rename
    that asked for it.
    """

    id: int
    table: str
    title: str
    risk: Risk
    change: int = -1
    path: str = ""
    sql: str | None = None
    #: A query returning one row with one boolean column `blocked`. When it comes
    #: back true the step is refused before it runs, and `refusal` says why — a
    #: precondition the statement itself would only fail on, less helpfully.
    precheck: str | None = None
    refusal: str | None = None
    #: A query returning one row with one boolean column `ok`. False means the
    #: statement ran but didn't take, which fails the run — and `failure` says
    #: what that means.
    postcheck: str | None = None
    failure: str | None = None
    est_bytes: int | None = None
    undo_hint: str | None = None
    warnings: tuple[str, ...] = ()
    note: str | None = None


@dataclass(frozen=True, slots=True)
class TableFacts:
    """What the planner needs to know about a live table but must not fetch.

    Keeping this an input is what lets the planner stay pure: no SDK, no clock,
    no environment, and a golden plan for every combination of live state.
    """

    name: str
    exists: bool = True
    properties: tuple[tuple[str, str], ...] = ()
    size_bytes: int | None = None
    delta_version: int | None = None
    #: Tables and views take different statements for the same idea —
    #: `ALTER VIEW … SET TAGS`, `DROP VIEW`.
    kind: Literal["table", "view", "function", "schema", "volume"] = "table"
    #: What the live table has that the model doesn't cover. See LiveTable.
    unmodelled: tuple[str, ...] = ()
    #: Whether the schema it lives in exists. A table in a fresh schema needs the
    #: schema created first.
    schema_exists: bool = True
    #: The Delta table features the live table has (`timestampNtz`, …).
    features: tuple[str, ...] = ()
    #: The ABAC policies in scope of the table: defined on it or on a parent.
    #: Read, shown, never changed — no step is ever made from one.
    policies: tuple[Policy, ...] = ()
    #: Why they couldn't be read, when the workspace refused to say.
    policies_unread: str | None = None

    def property(self, key: str) -> str | None:
        return dict(self.properties).get(key)

    def has_feature(self, name: str) -> bool:
        """Whether a Delta table feature is on: listed by the table, or set
        as `delta.feature.<name>` in the properties the plan knows about."""
        return name in self.features or (
            (self.property(f"delta.feature.{name}") or "").lower() == "supported"
        )

    def property_is_true(self, key: str) -> bool:
        return (self.property(key) or "").lower() == "true"


@dataclass(frozen=True, slots=True)
class TableDiff:
    """One table's changes, with the live facts they were computed against.

    `desired` and `live` are the two sides the changes were computed from.
    Step-by-step edits don't need them, but a rewrite does: it rebuilds the table
    wholesale rather than patching it, so it has to know both what it is
    rebuilding into and what it is reading from. Carrying them also makes a plan
    file a complete record of what was compared.
    """

    table: str
    changes: tuple[Change, ...] = ()
    facts: TableFacts = field(default_factory=lambda: TableFacts("unknown"))
    unmanaged: tuple[str, ...] = ()
    desired: Relation | None = None
    live: Relation | None = None
    #: Things worth knowing that aren't changes — a spent rename hint, say.
    notes: tuple[str, ...] = ()
    #: The steps the planner made for this table. Empty until it has planned.
    steps: tuple[Step, ...] = ()
    #: Warnings about the table that belong to no step: they hold whether or
    #: not anything changes — a spec's mask beside a policy's, say.
    cautions: tuple[str, ...] = ()

    @property
    def read_as(self) -> str:
        """The name its live state was read under: its own, or — for a table
        being renamed — the one it has until the rename runs."""
        return self.live.name if self.live is not None else self.table

    @property
    def kind(self) -> str:
        """`table`, `view`, `function`, `schema` or `volume`.

        What the object is, said plainly, so a host doesn't read it off a
        class name.
        """
        subject = self.desired if self.desired is not None else self.live
        return type(subject).__name__.lower() if subject is not None else "table"

    @property
    def action(self) -> str:
        """`create`, `update`, `destroy` or `unchanged`."""
        kinds = {change.kind for change in self.changes}
        if not kinds:
            return "unchanged"
        if kinds & CREATE_KINDS:
            return "create"
        if "drop_table" in kinds:
            return "destroy"
        return "update"

    @property
    def risk(self) -> Risk:
        """The highest risk among this table's steps."""
        return max(
            (step.risk for step in self.steps),
            key=lambda risk: RISK_ORDER[risk],
            default="meta",
        )

    @property
    def warnings(self) -> tuple[str, ...]:
        """Everything said about this table before anything runs: what holds
        of the table itself, then what its steps want said."""
        return (
            *self.cautions,
            *(warning for step in self.steps for warning in step.warnings),
        )


@dataclass(frozen=True, slots=True)
class Summary:
    """The one-line count at the bottom of a plan."""

    add: int
    change: int
    destroy: int
    steps: int
    rewrites: int
    warnings: int

    def __str__(self) -> str:
        return (
            f"Plan: {self.add} add, {self.change} change, {self.destroy} destroy"
            f" · {_count(self.steps, 'step')} · {_count(self.rewrites, 'rewrite')}"
            f" · {_count(self.warnings, 'warning')}"
        )


def _count(n: int, noun: str) -> str:
    return f"{n} {noun}" if n == 1 else f"{n} {noun}s"


Severity: TypeAlias = Literal["error", "warning", "off"]


@dataclass(frozen=True, slots=True)
class Finding:
    """One thing a reviewer should look at: a step, its code, how much it
    matters (`stevin.review`)."""

    step: int
    table: str
    code: str
    severity: Severity
    #: Set when the table's spec lists the code under `nolint:`: still shown,
    #: never an error.
    allowed: bool = False


@dataclass(frozen=True, slots=True)
class Plan:
    """Everything `apply` needs, and everything a reviewer needs."""

    tool_version: str
    target: str
    spec_hash: str
    state_fingerprint: str
    diffs: tuple[TableDiff, ...] = ()
    steps: tuple[Step, ...] = ()
    #: Live tables in the schemas we looked at that no spec describes. Reported
    #: so you know they are there; never touched.
    unmanaged_tables: tuple[str, ...] = ()
    #: Tables stevin created whose spec has gone, in a schema that is
    #: additive — so they stay. In a strict schema they would be dropped.
    orphaned_tables: tuple[str, ...] = ()
    #: Live tables no spec describes that another tool owns — (name, owner):
    #: dbt's, dlt's, a team's. Reported as theirs; never touched.
    owned_tables: tuple[tuple[str, str], ...] = ()
    #: What this project hands to another tool (`manage:` in stevin.yml).
    #: Said out loud, so a reviewer knows what this plan could not have changed.
    not_managed: tuple[str, ...] = ()
    #: What a reviewer should look at, with a code each (`stevin.review`).
    findings: tuple[Finding, ...] = ()

    @property
    def changes(self) -> tuple[Change, ...]:
        return tuple(change for diff in self.diffs for change in diff.changes)

    @property
    def empty(self) -> bool:
        """Nothing to do: the live objects already match the specs."""
        return not self.steps

    @property
    def is_destructive(self) -> bool:
        """Whether running this plan destroys anything — `apply` refuses it
        unless the caller allows it explicitly."""
        return any(step.risk == "destructive" for step in self.steps)

    @property
    def manage(self) -> Manage:
        """What stevin managed when this plan was made.

        Live state has to be read the same way twice, or the two readings
        differ by whatever the project handed to another tool and the plan
        looks stale when nothing has moved. Reading it off the plan means a
        check can't disagree with the plan it is checking — including a plan
        written by another version, which simply managed everything.
        """
        return Manage(self.not_managed)

    @property
    def policies_unread(self) -> tuple[tuple[str, ...], str] | None:
        """The tables whose policies couldn't be read, and why — in the words
        of the first refusal, so a plan says it once. None when all were."""
        refused = [d for d in self.diffs if d.facts.policies_unread]
        if not refused:
            return None
        reason = refused[0].facts.policies_unread or ""
        return tuple(d.table for d in refused), reason

    @property
    def unmanaged(self) -> tuple[str, ...]:
        """Live objects no spec describes. Reported, never touched."""
        return self.unmanaged_tables

    @property
    def orphaned(self) -> tuple[str, ...]:
        """Objects stevin made whose spec has gone, in an additive schema."""
        return self.orphaned_tables

    @property
    def tables(self) -> tuple[str, ...]:
        return tuple(diff.table for diff in self.diffs if diff.changes)

    def steps_for(self, table: str) -> tuple[Step, ...]:
        return tuple(step for step in self.steps if step.table == table)

    def steps_for_change(self, change: int) -> tuple[Step, ...]:
        return tuple(step for step in self.steps if step.change == change)

    @property
    def summary(self) -> Summary:
        def has(diff: TableDiff, kind: str) -> bool:
            return any(change.kind == kind for change in diff.changes)

        def creates(diff: TableDiff) -> bool:
            return any(change.kind in CREATE_KINDS for change in diff.changes)

        created = sum(1 for diff in self.diffs if creates(diff))
        destroyed = sum(1 for diff in self.diffs if has(diff, "drop_table"))
        changed = sum(
            1
            for diff in self.diffs
            if diff.changes and not creates(diff) and not has(diff, "drop_table")
        )
        return Summary(
            add=created,
            change=changed,
            destroy=destroyed,
            steps=len(self.steps),
            rewrites=sum(1 for step in self.steps if step.risk == "rewrite"),
            warnings=sum(len(step.warnings) for step in self.steps)
            + sum(len(diff.cautions) for diff in self.diffs),
        )

    @property
    def highest_risk(self) -> Risk:
        return max(
            (step.risk for step in self.steps),
            key=lambda risk: RISK_ORDER[risk],
            default="meta",
        )


def fingerprint(
    tables: Iterable[Relation | None],
    policies: Mapping[str, tuple[Policy, ...]] | None = None,
) -> str:
    """A short digest of live state, used to refuse a plan that has gone stale.

    Deliberately blunt: it hashes the whole model, so *any* difference — a
    comment, a property, a nested field — invalidates the plan. A false "this
    changed" costs a re-plan; a false "nothing changed" would apply a reviewed
    plan to a table that is no longer the one that was reviewed.

    `policies` are the ABAC policies in scope of each table, by the name the
    table was read under. They are part of what was reviewed, as a table's own
    masks and row filter are, so a policy that arrives, goes or changes after
    the plan makes it stale. Tables without one add nothing, which keeps the
    digest of a workspace with no policies what it always was.
    """
    digest = hashlib.sha256()
    for table in tables:
        digest.update(repr(table).encode("utf-8"))
        digest.update(b"\x00")
    for name, found in sorted((policies or {}).items()):
        if found:
            digest.update(repr((name, found)).encode("utf-8"))
            digest.update(b"\x00")
    return digest.hexdigest()[:16]


def policies_read(diffs: Iterable[TableDiff]) -> dict[str, tuple[Policy, ...]]:
    """The policies a plan was made against, by the name each table was read
    under — the second argument of `fingerprint`."""
    return {diff.read_as: diff.facts.policies for diff in diffs if diff.facts.policies}
