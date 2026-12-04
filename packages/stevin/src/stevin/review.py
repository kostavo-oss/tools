"""What a reviewer should look at in a plan, each with a code that stays.

A step's risk class says what it can cost in data. A finding says why a person
should look at it, in a few words and a code that never changes meaning: a
team can make `DS102` an error, switch `BC102` off, or say in one spec that
this table may lose that column. The codes are stevin's own; the idea — and the
families — come from Atlas' analyzers (https://atlasgo.io/lint/analyzers).

| Family | What it is about |
|---|---|
| DS | something is destroyed |
| BC | a name or access that something else may depend on changes |
| MF | the rows there may not fit the change |
| RW | the data is rewritten |
| LK | the table is locked while the step runs (Postgres) |

Pure: from a plan and the project's choices to findings. No I/O.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from stevin.model.change import Change
from stevin.model.plan import Finding, Plan, Severity, Step

#: What a severity in `stevin.yml` may be.
SEVERITIES: tuple[Severity, ...] = ("error", "warning", "off")


@dataclass(frozen=True, slots=True)
class Code:
    code: str
    title: str
    #: What a project gets without saying otherwise. Never `error`: a plan that
    #: ran yesterday runs today until a team decides it shouldn't.
    severity: Severity = "warning"


#: Every code, in the order the docs list them. A code is never reused.
CODES: dict[str, Code] = {
    code.code: code
    for code in (
        Code("DS101", "drops a table"),
        Code("DS102", "drops a column"),
        Code("DS103", "drops a view, function, volume or schema"),
        Code("BC101", "renames a table"),
        Code("BC102", "renames a column"),
        Code("BC103", "revokes access someone has"),
        Code("BC104", "drops a constraint"),
        Code("MF101", "makes a column NOT NULL"),
        Code("MF102", "adds a constraint to existing rows"),
        Code("RW101", "rewrites the table's data"),
        Code("LK101", "locks the table while it runs"),
    )
}

#: The words a Postgres step's warning starts with when it locks its table
#: (`stevin.postgres.planner.LOCKS`).
_LOCKS = "takes an ACCESS EXCLUSIVE lock"


def codes_of(step: Step, change: Change | None, *, last: bool = True) -> tuple[str, ...]:
    """The codes one step raises. A code about the change itself — a rename,
    a drop — is raised by the change's `last` step only: the one that renames
    or drops, after any step that prepares it (Delta's column mapping), so a
    rename that takes two steps is one finding, on the rename."""
    kind = change.kind if change is not None and last else ""
    found: list[str] = []
    match kind:
        case "drop_table":
            found.append("DS101")
        case "drop_column":
            found.append("DS102")
        case "rename_table":
            found.append("BC101")
        case "rename_column":
            found.append("BC102")
        case "revoke":
            found.append("BC103")
        case "drop_constraint":
            found.append("BC104")
        case "set_nullable" if change is not None and change.after is False:
            found.append("MF101")
        case "add_constraint":
            found.append("MF102")
    if step.risk == "destructive" and not {"DS101", "DS102"} & set(found):
        found.append("DS103")
    if step.risk == "rewrite":
        found.append("RW101")
    if any(warning.startswith(_LOCKS) for warning in step.warnings):
        found.append("LK101")
    return tuple(found)


def review(
    plan: Plan,
    rules: Mapping[str, Severity] | None = None,
    nolint: Mapping[str, tuple[str, ...]] | None = None,
) -> tuple[Finding, ...]:
    """Every finding in a plan, in step order.

    `rules` is the project's severity per code (`review:` in stevin.yml);
    `nolint` the codes each table's spec allows. A code a project sets to `off`
    is left out; one a spec allows is kept, as allowed, so a reviewer still
    sees that the table loses its column — it just doesn't stop the apply.
    """
    rules = rules or {}
    nolint = nolint or {}
    changes = plan.changes
    out: list[Finding] = []
    last_of = {step.change: step.id for step in plan.steps}
    for step in plan.steps:
        change = changes[step.change] if 0 <= step.change < len(changes) else None
        last = last_of[step.change] == step.id
        for code in codes_of(step, change, last=last):
            severity = rules.get(code, CODES[code].severity)
            if severity == "off":
                continue
            allowed = code in nolint.get(step.table, ())
            out.append(
                Finding(
                    step=step.id,
                    table=step.table,
                    code=code,
                    severity="warning" if allowed else severity,
                    allowed=allowed,
                )
            )
    return tuple(out)


def errors(findings: tuple[Finding, ...]) -> tuple[Finding, ...]:
    """The findings that stop an apply."""
    return tuple(f for f in findings if f.severity == "error")
