# Rules

What must be true of stevin: the promises a user or a reviewer relies on. Why a rule is
so is in [DECISIONS.md](DECISIONS.md), how stevin works in
[docs/how-it-works.md](docs/how-it-works.md), what a spec may say in `docs/`.

## How this file is kept

- A rule has an identifier, an area and a number such as `OWN-2`. Code, tests and docs
  cite a rule by it. A new rule takes the next number of its area, and a number is
  never reused.
- `Held by:` names tests that hold the rule, as `tests/<folder>/<file>.py::<test>`. Each
  of them cites the identifier, as `# RULES.md: OWN-2.`, and no other test does. A rule
  no test can hold says `Not tested:` and why.
- A rule states the whole promise. Where the code does not keep all of it, the rule says
  `Not kept yet: #12 — what the code does`, with the issue that tracks it.
- A change to behaviour changes its rule and its test in the same pull request.
  `tests/test_rules.py` at the root of the repository checks all of this.

Areas: `OWN` what stevin may touch, `RISK` what a step may cost, `PLAN` how a plan is
made, `APL` what `apply` promises, `RW` a rewrite, `SQL` the statements, `ACC` access,
`SPEC` what a spec may say, `DBX` what is assumed of Databricks, `TEST` the tests
themselves, `PG` a Postgres target, `REV` review findings, `NAME` the names from
when this was deltaplan, `ACT` the GitHub Action.

## OWN — what stevin may touch

- **OWN-1** — There is no state file. That stevin made a table or a view is a property
  on it, `deltaplan.managed = true`, set when it is created. A spec cannot remove it.
  Held by: `tests/unit/test_planning.py::test_a_new_table_needs_no_claim`,
  `tests/unit/test_removals.py::test_the_ownership_marker_cannot_be_removed`.
- **OWN-2** — stevin drops only what it made: a table or a view that carries the marker,
  that no spec describes, in a schema whose mode is `strict`. In an `additive` schema,
  the default, it stays and is listed. A table without the marker is reported as
  unmanaged and left alone in every mode. A plan made with `--select` drops nothing.
  Held by: `tests/unit/test_planning.py::test_additive_keeps_orphans_and_says_so`,
  `tests/unit/test_planning.py::test_strict_drops_orphans_and_only_orphans`,
  `tests/unit/test_cli_apply.py::test_a_selection_never_drops_what_it_leaves_out`.
- **OWN-3** — A spec for a live table or view without the marker plans a claim: a step
  of its own, shown in the plan, that sets the marker.
  Held by: `tests/unit/test_planning.py::test_a_spec_for_someone_elses_table_claims_it`,
  `tests/unit/test_views.py::test_someone_elses_view_is_claimed`.
- **OWN-4** — A schema, a volume and a function are never dropped, in any mode.
  Held by: `tests/unit/test_schema_specs.py::test_a_schema_is_never_dropped`,
  `tests/unit/test_functions.py::test_a_function_without_a_spec_is_left_alone_even_in_a_strict_schema`.
- **OWN-5** — What a live object has and its spec does not mention is left as it is and
  reported as unmanaged, never diffed away: a property, a tag, a constraint, a grant to
  a principal the spec does not name, a mask, a row filter, partitioning, an owner, and
  what the model does not cover.
  Held by: `tests/unit/test_differ.py::test_nothing_unmodelled_is_diffed_away`,
  `tests/unit/test_masks_and_filters.py::test_an_undeclared_control_is_never_removed`.
- **OWN-6** — A table another tool owns is never claimed, reshaped or dropped, whatever
  the mode, and a plan reports it as theirs. The owner is known from `owned_elsewhere:`
  in the project file, from a dbt manifest, and from dlt's own tables in the schema.
  Held by: `tests/unit/test_owned_elsewhere.py::test_owned_tables_are_theirs_not_unmanaged`,
  `tests/unit/test_owned_elsewhere.py::test_the_project_file_says_who_owns_what`,
  `tests/unit/test_owned_elsewhere.py::test_a_key_names_a_schema_the_way_the_bundle_does`.
- **OWN-7** — A spec for a table dbt builds is refused, at `validate` and at `plan`. A
  table of any other owner may be governed and never shaped: a spec without column
  types puts tags, grants, masks, a row filter and an owner on it and plans no claim. A
  spec with types for such a table is refused, and so is a governance-only spec for a
  table nobody is said to own. One for a table that is not there yet is not planned,
  and stevin does not create the table (PLAN-5).
  Held by: `tests/unit/test_owned_elsewhere.py::test_even_a_governance_only_spec_for_dbts_table_is_refused`,
  `tests/unit/test_owned_elsewhere.py::test_a_governance_only_spec_governs_a_dlt_table`,
  `tests/unit/test_owned_elsewhere.py::test_a_shape_spec_for_a_dlt_table_is_refused`.
- **OWN-8** — A key of `owned_elsewhere:` is three parts, split on the dots outside a
  `${…}` reference, and each part is filled in for the target on its own. A reference
  stands for one name: a value that is empty or holds a dot or a `*` is refused, and so
  is a reference with no value for the target. No key is left out quietly. The error
  names the key and its file, line and column.
  Held by: `tests/unit/test_owned_elsewhere.py::test_a_reference_with_no_value_is_an_error_at_the_key`,
  `tests/unit/test_owned_elsewhere.py::test_what_a_reference_stands_for_is_one_name`.
- **OWN-9** — A key of `schemas:` is two parts, split on the dot outside a `${…}`
  reference, and each part is filled in for the target on its own. A reference stands
  for one name: a value that is empty or holds a dot or a `*` is refused, and so is a
  reference with no value for the target. No key is left out quietly, so a schema
  never gets the target's mode in place of its own. The error names the key and its
  file, line and column, and a plan stops on it before the workspace is read.
  Held by: `tests/unit/test_schema_modes.py::test_a_key_names_a_schema_the_way_the_bundle_does`,
  `tests/unit/test_schema_modes.py::test_a_reference_with_no_value_is_an_error_at_the_key`.
- **OWN-10** — `stevin list` reads and changes nothing. It says, for each object a spec
  describes for the target, its name, its kind and whether an object of that kind
  exists, and nothing about whether it matches its spec. No table is read in full and
  no policy is asked for. `--json` is an object with `target` and `objects`, each of
  them `name`, `kind` and `exists`.
  Held by: `tests/unit/test_listing.py::test_it_lists_every_spec_and_whether_its_object_is_there`,
  `tests/unit/test_listing.py::test_it_reads_and_never_writes`.

## RISK — what a step may cost

- **RISK-1** — Every step carries one risk class: `meta`, `feature`, `rewrite` or
  `destructive`. A step that can lose data is `destructive`: dropping a column, a table
  or a view, a rewrite that leaves out a column, loading a seed over rows that are
  there. What a change needs first, such as column mapping, is a step of its own.
  Held by: `tests/unit/test_planner.py::test_dropping_a_column_is_destructive_and_needs_column_mapping`,
  `tests/unit/test_seeds.py::test_loading_over_rows_that_are_there_is_destructive`,
  `tests/unit/test_planner.py::test_a_rename_inserts_column_mapping_first`.
- **RISK-2** — `apply` refuses a plan that holds a destructive step unless it is told
  `--allow-destructive`, before any statement runs and before it asks.
  Held by: `tests/unit/test_executor.py::test_a_destructive_plan_needs_the_flag`,
  `tests/unit/test_cli_apply.py::test_a_destructive_plan_is_refused_before_asking`.
- **RISK-3** — stevin does not invent a statement. A change it cannot write the SQL for
  is a step without SQL that says what it needs, and `apply` refuses a plan that holds
  one. A conversion between nested types is written by field name, never by position.
  Held by: `tests/unit/test_executor.py::test_a_step_stevin_cannot_generate_is_refused`,
  `tests/unit/test_planner.py::test_the_projection_refuses_rather_than_inventing`.

## PLAN — how a plan is made

- **PLAN-1** — `differ.py`, `planner.py`, `postgres/planner.py` and `postgres/types.py`
  do no I/O: no SDK, no clock, no environment, no file. The model is frozen, slotted dataclasses that hold tuples, and nothing in
  stevin imports Pydantic or msgspec.
  Held by: `tests/unit/test_pure_middle.py::test_the_differ_and_the_planner_import_nothing_that_reaches_outside`,
  `tests/unit/test_pure_middle.py::test_the_model_is_frozen_slotted_and_holds_tuples`.
- **PLAN-2** — A plan is made from the specs and the live objects and nothing else: the
  same two give the same plan in every workspace. What `stevin verify` finds about a
  runtime is not read by a plan.
  Held by: `tests/unit/test_pure_middle.py::test_planning_reads_nothing_of_what_a_workspace_accepts`.
- **PLAN-3** — A plan is one object. The terminal, the Markdown comment, the page and
  the JSON file are renderings of it, and a plan file reads back as the plan it was.
  Held by: `tests/unit/test_planfile.py::test_a_busy_plan_round_trips`,
  `tests/unit/test_cli.py::test_the_plan_file_is_the_plan_whatever_the_screen_shows`.
- **PLAN-4** — One name has one spec, and objects are planned each after what it names.
  Two specs for one name and a cycle are errors, found by `validate`, which needs no
  workspace and never runs the Databricks CLI.
  Held by: `tests/unit/test_one_name_one_spec.py::test_validate_refuses_two_files_naming_one_table`,
  `tests/unit/test_plan_order.py::test_the_whole_chain_lands_in_one_order`.
- **PLAN-5** — A plan that needs what another tool has yet to make is not made, and
  that is told apart from a failure. There are two such cases: a table whose schema
  the bundle declares and has not deployed, and a table a spec only governs that its
  owner has not made. stevin creates neither. Every command that makes a plan exits 5,
  names what is missing and whose it is, writes no plan file and sends no statement:
  `plan`, `drift`, `apply` without a plan file and `ui` without one. The library raises
  `NotDeployedYet` for the first case and `NotMadeYet` for the second, both a
  `NotThereYet`. Once the thing is there the same command answers as it always does.
  Any other refusal of a plan exits 1, also for a governance-only spec: a column the
  table does not have, and a table nobody is said to own. `list` makes no plan: it
  says the table is not there and exits 0.
  Held by: `tests/unit/test_bundle.py::test_a_schema_the_bundle_has_not_deployed_is_an_exit_code_of_its_own`,
  `tests/unit/test_owned_elsewhere.py::test_a_governed_table_its_owner_has_not_made_is_exit_5_and_a_mistake_is_1`,
  `tests/unit/test_bundle.py::test_list_answers_before_the_bundle_is_deployed`.

## APL — what `apply` promises

DDL is not transactional across statements, so there is no rollback. There is this.

- **APL-1** — Nothing runs from a stale plan. A fresh run reads again every object the
  plan was made from, holding the lock, and refuses when anything differs. A plan that
  already ran is refused, and so is a plan file another version of stevin saved.
  Held by: `tests/unit/test_executor.py::test_a_stale_plan_is_refused`,
  `tests/unit/test_executor.py::test_staleness_is_settled_under_the_lock`.
- **APL-2** — A step whose change is already true of the live object is skipped. With a
  history schema every step's outcome is recorded, and the next `apply` of the same
  plan goes on from the step that failed.
  Held by: `tests/unit/test_executor.py::test_steps_already_applied_are_skipped`,
  `tests/unit/test_executor.py::test_a_failed_run_resumes_where_it_stopped`.
- **APL-3** — With a history schema one run at a time changes a target. The lock is
  taken before any table is read, runs out after an hour, and is renewed before every
  step and through a long one. A run that lost it stops before its next step.
  Held by: `tests/unit/test_executor.py::test_a_locked_target_is_refused_before_anything_is_read`,
  `tests/unit/test_executor.py::test_a_run_that_loses_its_lock_stops_before_the_next_step`.
- **APL-4** — Before every rewrite and every destructive step the table's Delta version
  is recorded, so `RESTORE` is one command. When it cannot be read the step still runs,
  and its line says it ran without a restore point.
  Held by: `tests/unit/test_executor.py::test_a_rewrite_records_a_restore_point`,
  `tests/unit/test_executor.py::test_a_destructive_step_records_a_restore_point`.
- **APL-5** — A project that names no history schema applies anyway, and nothing is
  written outside the objects its specs describe. There is then no lock and no resume,
  and `apply` says so.
  Held by: `tests/unit/test_no_history.py::test_nothing_is_created_and_the_change_is_made`,
  `tests/unit/test_no_history.py::test_a_risky_step_still_takes_a_restore_point`.
- **APL-6** — A step has no time limit. No statement is reported as failed while it
  still runs: one that outlives a limit is cancelled first. Ctrl-C asks the warehouse
  to cancel, releases the lock and leaves the run resumable, and `apply` never says a
  statement was stopped when it may still be running.
  Held by: `tests/unit/test_long_steps.py::test_reads_have_a_budget_and_apply_has_none`,
  `tests/unit/test_long_steps.py::test_a_statement_that_outlives_its_budget_is_cancelled_before_it_is_reported`,
  `tests/unit/test_long_steps.py::test_ctrl_c_before_the_statement_had_an_id_does_not_claim_a_cancel`.
- **APL-7** — `apply` without a plan file shows the plan and asks before it changes
  anything. No answer is no: a closed stdin, as in CI, applies nothing.
  Held by: `tests/unit/test_cli_apply.py::test_apply_plans_shows_and_asks`,
  `tests/unit/test_cli_apply.py::test_no_answer_is_no`.
- **APL-8** — A program can tell a refusal from a failure by `apply`'s exit code,
  without reading its words. A plan that will never run exits 3: it is stale, its file
  is not a plan this version reads, or it holds a step without SQL. A plan that
  destroys something without `--allow-destructive` exits 4. No statement has run in
  either case. Without a plan file `apply` plans first, and exits 5 as `plan` does when
  the plan needs what another tool has yet to make (PLAN-5). Any other failure exits 1, and no
  outcome of `apply` exits 2.
  Held by: `tests/unit/test_cli_apply.py::test_a_program_can_tell_a_refusal_from_a_failure`.

## RW — a rewrite

- **RW-1** — A table that needs a rewrite is replaced from a query in one statement. It
  is never dropped and made again, so it keeps its identity and its Delta history.
  Held by: `tests/unit/test_planner.py::test_replace_table_sql`,
  `tests/unit/test_executor.py::test_a_rewrite_runs_and_converges`.
- **RW-2** — A rewrite that converts values writes them to a staging table first and
  checks it before the table is touched: every row is there, and no converted column
  has more NULLs. When the check fails the table is as it was and the copy is kept. A
  rewrite that converts no value has no staging table and writes the data once.
  Held by: `tests/unit/test_rewrite_safety.py::test_staging_is_checked_for_lost_rows_and_values`,
  `tests/unit/test_rewrite_safety.py::test_lost_values_stop_the_run_before_the_table_is_touched`.
- **RW-3** — A rewrite loses nothing the spec did not ask to lose. What a replace does
  not carry is put back, and what nobody declared survives: properties, constraints,
  tags, grants, the owner, partitioning.
  Held by: `tests/unit/test_rewrite_safety.py::test_properties_nobody_declared_survive_a_rewrite`,
  `tests/unit/test_rewrite_safety.py::test_tags_grants_and_an_owner_survive_a_rewrite_without_a_step`.
- **RW-4** — A table is not rewritten when a rewrite would lose what a query cannot
  carry, or would copy its data to where its protection does not reach: a table with an
  identity or generated column, with something the model does not cover, or whose data
  is masked or filtered, by a mask or row filter of its own or by a row filter policy
  or column mask policy in scope of it, on the table, its schema or its catalog. The
  plan holds a step without SQL that says why (RISK-3) and, for a policy, names it.
  That holds for a rewrite in one statement as for a staged one.
  Held by: `tests/unit/test_generation.py::test_a_table_with_identity_is_never_rewritten`,
  `tests/unit/test_masks_and_filters.py::test_a_protected_table_is_never_rewritten`,
  `tests/unit/test_policies.py::test_a_table_under_a_policy_is_never_rewritten`.
- **RW-5** — Where the policies in scope of a table were not read, because the
  workspace would not list them or the project hands policies to another tool, a
  rewrite is planned and not refused. Its first step that copies the table's data
  carries a warning that stevin did not read them and cannot tell whether one masks or
  filters the table. So does a clone made with `--clone`.
  Held by: `tests/unit/test_policies.py::test_a_rewrite_says_when_the_policies_were_not_read`,
  `tests/unit/test_policies.py::test_the_one_statement_rewrite_says_it_too_and_nothing_else_does`.
- **RW-6** — A table whose data is masked or filtered is not cloned. `plan --clone`
  holds, for a table with a mask or row filter of its own, one that an earlier step of
  the same plan sets, or a row filter policy or column mask policy in scope, a clone
  step without SQL that says why, and `apply` refuses the plan (RISK-3). Without
  `--clone` the same plan is made as before.
  Held by: `tests/unit/test_masks_and_filters.py::test_a_protected_table_is_not_cloned`,
  `tests/unit/test_policies.py::test_a_table_under_a_policy_is_not_cloned`.
- **RW-7** — A new column's `using:` is not filled in on a table whose data is masked
  or filtered: by a mask or row filter of its own, by one an earlier step of the same
  plan sets, or by a row filter policy or column mask policy in scope. The plan holds a
  backfill step without SQL that says why, whatever the expression reads, and `apply`
  refuses the plan (RISK-3). Where the policies in scope were not read, the backfill
  is planned and its step carries a warning that stevin cannot tell (RW-5).
  Held by: `tests/unit/test_backfills.py::test_a_masked_or_filtered_table_is_not_backfilled`,
  `tests/unit/test_policies.py::test_a_table_under_a_policy_is_not_backfilled`,
  `tests/unit/test_policies.py::test_a_backfill_says_when_the_policies_were_not_read`.

## SQL — the statements

- **SQL-1** — Every identifier in a statement goes through `quote_ident()`, which always
  quotes, and every string through `quote_literal()`. That holds for a nested field's
  name inside a type too: a statement says ``STRUCT<`select`:INT>``. A plan and a spec
  file show a plain nested name bare, and a type is compared as a value, so how a name
  is quoted is never a change.
  Held by: `tests/unit/test_planner.py::test_identifiers_are_always_quoted`,
  `tests/unit/test_planner.py::test_a_nested_fields_name_is_quoted_in_every_statement`,
  `tests/unit/test_grants.py::test_principals_are_quoted`.

## ACC — access

- **ACC-1** — A principal a spec names gets exactly the privileges the spec lists, by
  grants and revokes that are steps in the plan. A principal no spec names is left
  alone, and a grant inherited from a schema or a catalog is not the table's.
  Held by: `tests/unit/test_grants.py::test_a_named_principal_is_managed_exactly`,
  `tests/unit/test_grants.py::test_inherited_grants_are_not_the_tables_to_manage`.
- **ACC-2** — A mask or a row filter a spec declares is set, and one it does not declare
  is never removed. A new table is created with them in the same statement. A step that
  sets one is refused before it runs when its function is not there.
  Held by: `tests/unit/test_masks_and_filters.py::test_declared_controls_are_set`,
  `tests/unit/test_masks_and_filters.py::test_a_new_table_is_never_unprotected`.
- **ACC-3** — ABAC policies are read and never written. A policy in scope of a table is
  a fact in the plan and never a change or a step: no plan holds a statement that
  creates, alters or drops a policy.
  Held by: `tests/unit/test_policies.py::test_policies_are_facts_and_never_a_step_or_a_change`,
  `tests/unit/test_policies.py::test_the_fake_knows_the_statements_stevin_reads_with_and_no_other`.
- **ACC-4** — `stevin verify` creates no policy unless it is asked to with
  `--create-policy`. A plain run leaves out the probes that would and says so.
  Held by: `tests/unit/test_probes.py::test_a_probe_that_creates_a_policy_runs_only_when_asked`,
  `tests/unit/test_probes.py::test_the_command_creates_no_policy_unless_asked`.
- **ACC-5** — A policy that arrives, goes or changes between `plan` and `apply` makes
  the plan stale. A policy is not drift. Where a spec's own mask or row filter sits
  beside a policy of the same kind, the plan warns. A workspace that will not list
  policies does not fail a plan: it says so once and goes on.
  Held by: `tests/unit/test_policies.py::test_a_policy_that_arrives_after_the_plan_makes_it_stale`,
  `tests/unit/test_policies.py::test_drift_lists_them_as_not_stevins_and_stays_in_sync`.
- **ACC-6** — What a project hands to another tool with `manage:` cannot reach a plan:
  its key is refused in a spec and it is not asked of the workspace. stevin still reads
  what it needs to keep from destroying it: a table's own masks and row filter, so a
  rewrite of it is still refused (RW-4). Policies handed over are not read (RW-5).
  Held by: `tests/unit/test_manage.py::test_a_handed_over_key_is_refused_in_a_spec`,
  `tests/unit/test_manage.py::test_the_workspace_is_not_even_asked_about_grants`,
  `tests/unit/test_manage.py::test_handing_something_over_does_not_make_stevin_blind`.
- **ACC-7** — `stevin access` reads and changes nothing, reads grants and policies
  whatever `manage:` says, and says in its output what it does not decide.
  Held by: `tests/unit/test_access.py::test_it_writes_nothing`,
  `tests/unit/test_access.py::test_the_reader_asks_for_grants_whatever_the_project_manages`.

## SPEC — what a spec may say

- **SPEC-1** — A spec is checked where it is read. An unknown key is an error, and every
  error names its file, line and column.
  Held by: `tests/unit/test_loader.py::test_spec_errors`,
  `tests/unit/test_loader.py::test_errors_carry_file_line_and_column`.
- **SPEC-2** — stevin runs no SQL of the user's around a change and keeps no function
  of its own: `hooks:` is refused, and a function spec is valid only when a mask or a
  row filter in the project names it.
  Held by: `tests/unit/test_backfills.py::test_a_spec_with_hooks_is_refused_with_the_key_named`,
  `tests/unit/test_functions_are_for_masks.py::test_validate_refuses_a_function_nothing_names`.
- **SPEC-3** — A spec with `from_contract:` takes its table's shape from the contract
  and from nowhere else. The contract is read and never written, and `adopt` refuses to
  put live state over it.
  Held by: `tests/unit/test_from_contract.py::test_a_spec_cannot_say_the_shape_twice`,
  `tests/unit/test_from_contract.py::test_adopt_refuses_to_write_over_a_contract`.
- **SPEC-4** — In a project whose `stevin.yml` has `contract_roles:`, the roles of a
  contract a spec points at are grants on that spec's table, to the principals the key
  names for the target: `read` is `SELECT`, `write` is `SELECT` and `MODIFY`, compared
  without case. They are one list with the spec's own grants, a principal once, and
  from there grants as any other (ACC-1): a role taken out of the contract leaves its
  principal unnamed, so nothing is revoked. A role's grant is never written into a
  spec.
  Held by: `tests/unit/test_contract_roles.py::test_a_role_becomes_a_grant_to_the_principals_the_project_names`,
  `tests/unit/test_contract_roles.py::test_a_role_taken_out_of_the_contract_is_a_grant_taken_out_of_a_spec`,
  `tests/unit/test_contract_roles.py::test_a_roles_grant_is_never_written_as_the_specs_own`.
- **SPEC-5** — A grant from a contract is one somebody chose. Without `contract_roles:`
  no role is read, the plan is what it is for a contract with no roles, and `validate`
  warns once per spec. With it, a spec is refused, on its `from_contract` line, for a
  role the key does not name, a role without a name, and a role with no `access` or
  with one that is not `read` or `write`. A role the key maps to `[]` gets no grant
  and its `access` is not looked at.
  Held by: `tests/unit/test_contract_roles.py::test_without_the_key_roles_are_not_read_and_validate_says_so_once`,
  `tests/unit/test_contract_roles.py::test_a_role_the_map_does_not_name_is_refused`,
  `tests/unit/test_contract_roles.py::test_a_role_stevin_cannot_read_into_a_grant_is_refused`.

## DBX — what is assumed of Databricks

- **DBX-1** — What stevin assumes Databricks does is a probe in `probes.PROBES`, with
  the page of the Databricks docs it rests on. The live suite and `stevin verify` run
  that one list. An assumption no workspace has settled is marked `TODO(verify)`.
  Held by: `tests/unit/test_probes.py::test_every_probe_says_what_it_is_and_what_rests_on_it`,
  `tests/integration/test_live_assumptions.py::test_the_assumption_holds`.

## TEST — the tests themselves

- **TEST-1** — A unit test reaches no workspace, and the stand-ins fail loudly: the fake
  warehouse raises on a statement it does not know, and so does a replayed transcript.
  Held by: `tests/unit/test_offline.py::test_every_unit_test_runs_that_way`,
  `tests/unit/test_executor.py::test_the_fake_refuses_statements_it_does_not_know`.
- **TEST-2** — Every terminal picture in the docs is what the CLI prints today.
  Held by: `tests/unit/test_screens.py::test_the_docs_pictures_match_what_the_cli_prints`.
- **TEST-3** — A live run keeps to its budget of tables: 60 for the whole suite, 15 for
  `smoke`. A session over its budget fails, and one that does not fit under the
  metastore's quota does not start.
  Held by: `tests/unit/test_table_budget.py::test_the_budgets_are_the_ones_the_docs_promise`,
  `tests/unit/test_table_budget.py::test_a_session_over_its_budget_fails_with_one_line`.
- **TEST-4** — The live suite runs only when somebody starts it: never on a schedule
  and never on a pull request.
  Not tested: the trigger is in `.github/workflows/integration.yml`, outside this
  package; it has `workflow_dispatch` and nothing else.

## PG — a Postgres target

- **PG-1** — A target with `engine: postgres` is planned from the same specs, by the same
  differ, into the same plan. What only Unity Catalog has (tags, masks, clustering,
  partitioning, Delta properties, seeds, identity, generated and default columns,
  nested types, and view, function, schema and volume specs) is refused before the
  database is read, every instance at once. A spec names a table
  `database.schema.table`, and one naming another database than the connection's is
  refused. `MODIFY` grants INSERT, UPDATE and DELETE; Postgres' own table privileges
  are taken on a Postgres target only.
  Held by: `tests/unit/test_postgres.py::test_what_only_unity_catalog_has_is_refused_all_at_once`,
  `tests/unit/test_postgres.py::test_modify_means_insert_update_and_delete`,
  `tests/unit/test_postgres.py::test_a_nested_type_is_refused_rather_than_made_jsonb`,
  `tests/unit/test_postgres.py::test_another_database_is_refused`,
  `tests/unit/test_postgres.py::test_postgres_privileges_are_taken_only_for_a_postgres_target`.
- **PG-2** — What stevin writes reads back as the spec wrote it: a type as its spec type,
  a CHECK without the casts and parentheses Postgres adds, so a table that matches its
  spec plans nothing. A spec that writes such a cast itself compares unequal.
  Held by: `tests/unit/test_postgres.py::test_a_type_reads_back_as_it_was_written`,
  `tests/unit/test_postgres.py::test_a_check_reads_back_as_a_spec_writes_it`,
  `tests/postgres/test_live_postgres.py::test_a_table_is_made_and_a_second_plan_is_empty`.
- **PG-3** — The ownership marker on a Postgres table is `deltaplan.managed=true` as the
  comment on its row type, written by the statement that creates it. A claim is refused
  before it runs when the connection's role does not own the table. A step's `change`
  counts across the whole plan, as on Unity Catalog.
  Held by: `tests/unit/test_postgres.py::test_a_new_table_is_created_and_marked_in_its_schema`,
  `tests/unit/test_postgres.py::test_a_table_without_the_marker_is_claimed_only_by_its_owner`,
  `tests/unit/test_postgres.py::test_the_marker_and_the_policy_are_read_back_into_the_model`,
  `tests/unit/test_postgres.py::test_a_step_counts_its_change_across_the_plan`,
  `tests/postgres/test_live_postgres.py::test_a_table_is_made_and_a_second_plan_is_empty`.
- **PG-4** — A type change Postgres makes in place is `meta`; any other is `rewrite`,
  warns that it holds an ACCESS EXCLUSIVE lock and converts with `USING`. Dropping a
  column or a table is `destructive`. SET NOT NULL, a new CHECK and a new primary key
  carry a precheck that refuses the step before it runs when the rows there would fail
  it, and say so. Postgres keeps no versions: every risky step says it has no restore
  point. An apply records nothing and takes no lock, as a project without a history
  schema does.
  Held by: `tests/unit/test_postgres.py::test_a_type_change_postgres_makes_in_place_is_meta`,
  `tests/unit/test_postgres.py::test_a_rewrite_says_it_locks_the_table`,
  `tests/unit/test_postgres.py::test_not_null_on_rows_without_a_value_is_refused_before_it_runs`,
  `tests/unit/test_postgres.py::test_a_new_check_refuses_rows_that_break_it`,
  `tests/unit/test_postgres.py::test_dropping_a_column_is_destructive`,
  `tests/postgres/test_live_postgres.py::test_postgres_refuses_what_the_precheck_said_it_would`,
  `tests/postgres/test_live_postgres.py::test_a_rewrite_runs_and_a_drop_needs_its_flag`.
- **PG-5** — Every identifier in a Postgres statement goes through `pg_quote_ident()`,
  which always double-quotes.
  Held by: `tests/unit/test_postgres.py::test_every_identifier_is_double_quoted`.
- **PG-6** — A row filter is one policy, `stevin_row_filter`, `FOR ALL TO PUBLIC USING`
  the function `WITH CHECK (true)`: reads, updates and deletes are filtered and inserts
  are not, as on Unity Catalog. The function must be there, or the step is refused
  before it runs. Every other policy on a table is reported and never dropped.
  Held by: `tests/unit/test_postgres.py::test_a_row_filter_is_one_policy_that_filters_reads_not_inserts`,
  `tests/unit/test_postgres.py::test_the_marker_and_the_policy_are_read_back_into_the_model`,
  `tests/postgres/test_live_postgres.py::test_a_row_filter_filters_reads`.
- **PG-7** — A data contract reads for a Postgres target too: a `physicalType` Postgres
  has (`uuid`, `jsonb`, …) is the column's type, and a classification, which is a tag on
  Unity Catalog, is left out with a warning rather than refusing the contract.
  Held by: `tests/unit/test_postgres.py::test_a_contract_reads_for_postgres_without_its_tags`.

- **PG-8** — A target with `lakebase:` is a Postgres target reached through the
  workspace: it names one Lakebase Autoscaling `endpoint` or one Provisioned `instance`,
  never both, and stevin asks the workspace for its host and a fresh OAuth token, and
  connects as the workspace's user with `sslmode=require`. A Lakebase database with no
  host or no credential is said, not tried.
  Held by: `tests/unit/test_postgres.py::test_a_lakebase_target_is_a_postgres_one`,
  `tests/unit/test_postgres.py::test_lakebase_names_one_endpoint_or_one_instance`,
  `tests/unit/test_postgres.py::test_lakebase_host_user_and_token_come_from_the_workspace`,
  `tests/unit/test_postgres.py::test_a_lakebase_endpoint_without_a_host_is_said`.

## REV — review findings

- **REV-1** — Every step a reviewer should look at raises a finding with a code that
  never changes meaning (`review.CODES`): DS for what is destroyed, BC for a name or
  access something else may depend on, MF for rows that may not fit, RW for a rewrite,
  LK for a Postgres lock. A code about the change itself is raised once, by the change's
  last step — the one that renames or drops.
  Held by: `tests/unit/test_review.py::test_a_dropped_column_is_ds102_on_the_step_that_drops_it`,
  `tests/unit/test_review.py::test_a_change_that_takes_two_steps_is_one_finding`,
  `tests/unit/test_review.py::test_a_lock_on_postgres_is_lk101`.
- **REV-2** — Every code is a warning until the project says otherwise; `review:` in
  stevin.yml makes a code an `error`, a `warning`, or `off` (left out of plans). An
  unknown code or severity is refused when the project is read.
  Held by: `tests/unit/test_review.py::test_no_code_is_an_error_until_a_project_says_so`,
  `tests/unit/test_review.py::test_a_project_makes_a_code_an_error_or_switches_it_off`,
  `tests/unit/test_review.py::test_review_and_nolint_are_read_and_checked`.
- **REV-3** — `nolint:` on a table's spec lists codes that table's steps may raise: the
  finding stays in the plan, marked allowed, and is never an error. It is spec-only and
  not part of a plan's fingerprints.
  Held by: `tests/unit/test_review.py::test_nolint_keeps_the_finding_and_takes_the_error_away`,
  `tests/unit/test_review.py::test_review_and_nolint_are_read_and_checked`.
- **REV-4** — `apply` refuses a plan with an error finding before anything runs, and
  names the codes.
  Held by: `tests/unit/test_review.py::test_an_error_stops_the_apply_before_anything_runs`.
- **REV-5** — A plan carries its findings: into a plan file and back, into the
  terminal and into the pull-request comment, where an error is a caution. A plan file
  an earlier version wrote reads back with none.
  Held by: `tests/unit/test_review.py::test_findings_go_into_a_plan_file_and_come_back`,
  `tests/unit/test_review.py::test_the_pull_request_comment_says_what_stops_the_apply`.

## NAME and ACT

- **NAME-1** — The four names written onto tables are the ones deltaplan wrote:
  `deltaplan.managed`, `deltaplan.seed`, `__deltaplan_rewrite` and `__deltaplan_backup`.
  `formerly.py` is the only module that spells the old name.
  Held by: `tests/unit/test_formerly.py::test_what_is_written_on_tables_kept_its_name`,
  `tests/unit/test_formerly.py::test_only_formerly_spells_the_old_name`.
- **ACT-1** — The Action puts no input into a script: `${{ }}` never stands inside a
  `run:`. `command: plan` never applies.
  Held by: `tests/unit/test_action.py::test_no_input_is_interpolated_into_a_script`,
  `tests/unit/test_action.py::test_plan_never_applies`.
