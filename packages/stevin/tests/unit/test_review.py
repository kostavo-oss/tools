"""Review findings: a code per thing a reviewer should look at, a severity a
project chooses, a `nolint:` a spec may say, and an apply that stops on an error.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from fake_warehouse import FakeWarehouse
from helpers import col, plan_against, table
from stevin.executor import Executor, ReviewRefused
from stevin.history import MemoryHistory
from stevin.introspect import Introspector
from stevin.loader import Project, SpecError, load_spec_text
from stevin.model.plan import Finding, Plan
from stevin.model.table import Table
from stevin.render.json import dumps, loads
from stevin.render.markdown import render_markdown
from stevin.review import CODES, codes_of, review

NAME = "main.sales.orders"
LIVE = table(
    col("order_id", "bigint"),
    col("legacy_flag", "boolean"),
    name=NAME,
    properties=(("deltaplan.managed", "true"),),
)


def dropped() -> tuple[FakeWarehouse, Plan]:
    return plan_against(table(col("order_id", "bigint"), name=NAME), LIVE)


def renamed() -> Plan:
    desired = table(
        col("order_id", "bigint"),
        col("flag", "boolean", renamed_from="legacy_flag"),
        name=NAME,
    )
    return plan_against(desired, LIVE)[1]


def test_a_dropped_column_is_ds102_on_the_step_that_drops_it() -> None:
    # RULES.md: REV-1.
    _, plan = dropped()
    findings = review(plan)
    assert [(f.code, f.severity) for f in findings] == [("DS102", "warning")]
    (finding,) = findings
    step = next(s for s in plan.steps if s.id == finding.step)
    assert step.title == "DROP COLUMN"


def test_a_change_that_takes_two_steps_is_one_finding() -> None:
    # RULES.md: REV-1.
    plan = renamed()
    assert len(plan.steps) >= 2, "column mapping first, then the rename"
    assert [f.code for f in review(plan)] == ["BC102"]


def test_no_code_is_an_error_until_a_project_says_so() -> None:
    # RULES.md: REV-2.
    assert all(code.severity == "warning" for code in CODES.values())


def test_a_project_makes_a_code_an_error_or_switches_it_off() -> None:
    # RULES.md: REV-2.
    _, plan = dropped()
    assert [f.severity for f in review(plan, {"DS102": "error"})] == ["error"]
    assert review(plan, {"DS102": "off"}) == ()


def test_nolint_keeps_the_finding_and_takes_the_error_away() -> None:
    # RULES.md: REV-3.
    _, plan = dropped()
    (finding,) = review(plan, {"DS102": "error"}, {NAME: ("DS102",)})
    assert finding.allowed
    assert finding.severity == "warning"


def test_an_error_stops_the_apply_before_anything_runs() -> None:
    # RULES.md: REV-4.
    fake, plan = dropped()
    plan = replace(plan, findings=review(plan, {"DS102": "error"}))
    run = Executor(
        runner=fake,
        introspector=Introspector(fake),
        history=MemoryHistory(),
        new_run_id=lambda: "run1",
    )
    with pytest.raises(ReviewRefused, match="DS102") as refused:
        run.apply(plan, allow_destructive=True)
    assert refused.value.codes == ("DS102",)
    assert fake.ddl == []


def test_findings_go_into_a_plan_file_and_come_back() -> None:
    # RULES.md: REV-5.
    _, plan = dropped()
    plan = replace(plan, findings=review(plan, {"DS102": "error"}))
    assert loads(dumps(plan)).findings == plan.findings
    older = dumps(replace(plan, findings=())).replace('  "findings": [],\n', "")
    assert loads(older).findings == ()


def test_the_pull_request_comment_says_what_stops_the_apply() -> None:
    # RULES.md: REV-5.
    _, plan = dropped()
    plan = replace(plan, findings=(Finding(2, NAME, "DS102", "error"),))
    comment = render_markdown(plan)
    assert "[!CAUTION]" in comment
    assert "| `DS102` |" in comment


def test_a_lock_on_postgres_is_lk101() -> None:
    # RULES.md: REV-1.
    from stevin.model.plan import Step

    step = Step(
        id=1,
        table=NAME,
        title="SET NOT NULL",
        risk="meta",
        change=0,
        warnings=("takes an ACCESS EXCLUSIVE lock for as long as it scans the table",),
    )
    assert codes_of(step, None) == ("LK101",)


def test_review_and_nolint_are_read_and_checked(tmp_path: Path) -> None:
    # RULES.md: REV-2, REV-3.
    (tmp_path / "stevin.yml").write_text(
        "targets:\n  dev: {}\nreview:\n  DS102: error\n  BC103: off\n", encoding="utf-8"
    )
    assert dict(Project.load(tmp_path / "stevin.yml").review) == {
        "DS102": "error",
        "BC103": "off",
    }
    (tmp_path / "stevin.yml").write_text(
        "targets:\n  dev: {}\nreview:\n  XX999: error\n", encoding="utf-8"
    )
    with pytest.raises(SpecError, match="not a review code"):
        Project.load(tmp_path / "stevin.yml")

    spec = (
        "table: main.sales.orders\ncolumns:\n  - {name: id, type: int}\nnolint: [DS102]\n"
    )
    loaded = load_spec_text(spec, tmp_path / "t.yml")
    assert isinstance(loaded, Table)
    assert loaded.nolint == ("DS102",)
    with pytest.raises(SpecError, match="not a review code"):
        load_spec_text(spec.replace("DS102", "DS999"), tmp_path / "t.yml")
