# Repository configuration: `.execute-plan/config.toml`

All keys are optional. The file is read from the approved commit, so it must be committed before a plan is approved; approval is refused while `.execute-plan/` has uncommitted changes, and a run cannot modify it.

```toml
# Where plans and review logs live. When omitted: <docs_root>/plans from
# .compound-engineering/config.yaml if that file exists, otherwise docs/plans.
plan_dir = "docs/plans"

# A built-in template from this skill's templates/ directory.
template = "compound-engineering"

# Extra paths a run may never change, on top of the built-in ones.
# Top-level keys must come before the first [table].
protected = ["CLAUDE.md", "deploy/*"]

# Per-step overrides on top of the template or the defaults.
[stages]
plan_review = "..."
implement = "..."
# simplify = "..."  # Optional; a custom method must return the structured receipt.
code_review = "..."
fix = "..."

# Optional simplification settings. Uncomment only the overrides you intend.
# [simplify]
# enabled = true
# min_lines = 10
# size_cutoff = 30
# risk_paths = ["src/critical/*"]

# Optional review-loop iteration limits (each defaults to 10; final_review
# inherits code_review.max_iterations when omitted).
[plan_review]
max_iterations = 10

[code_review]
max_iterations = 10

[final_review]
max_iterations = 10

# Verification commands the driver runs itself after implementation and after every fix.
[[verify]]
paths = ["*.rs", "Cargo.toml", "Cargo.lock"]
except = ["fuzz/*"]
run = ["cargo", "test", "--locked"]
```

## Stages

A stage text says only HOW the assistant should do a step: which skill or method, with which arguments. The workflow always adds the rules of the step (what may be edited in the repository worktree, that code reviews keep the repository worktree strictly read-only while permitting out-of-worktree CE temporary review artifacts under `/tmp/compound-engineering-$(id -u)/` or `$TMPDIR/compound-engineering-$(id -u)/`, that the implementer commits and the fixer does not, the review scope, the receipt fields), so a stage text cannot switch them off.

For the `implement` stage, `execute-plan` always supplies the same unified module context in `$module.output` and `$ARTIFACTS_DIR/execute-plan-scope.json` regardless of stage configuration: approved plan path and SHAs (`plan`, `approved_sha`, `reviewed_sha`), current module and its units/deliverables (`scope`, `refs`, `module_index`, `module_count`, `is_whole_plan`, `other_modules`, `reason`), base commit (`base`), acceptance check (`acceptance`), and allowed modification scope (`allowed_scope`, including `protected_paths` and `excluded_modules`). Built-in templates may also declare an adapter that converts that unified context into executor-specific input (overriding `[stages].implement` in `.execute-plan/config.toml` disables the template's `implement` adapter).

| Stage | Default |
|---|---|
| `plan_review` | Check the plan yourself for gaps, contradictions, unverifiable steps, missing tests or acceptance checks, and conflicts with the current code. |
| `implement` | Implement the module yourself, following the conventions of the surrounding code. |
| `simplify` | No method by default; the driver skips the agent turn. |
| `code_review` | Review the patch yourself for bugs, regressions, missing or weak tests and deviations from the plan. |
| `fix` | Fix the findings yourself. |

The review log records findings, not how the review was done. A clean result is as strong as the review step that was configured.

## Review limits

`[plan_review]`, `[code_review]`, and `[final_review]` each accept `max_iterations` (a positive integer `>= 1`) to override the default 10-round review cap for that loop:

- `[plan_review].max_iterations` caps plan-review rounds before exhaustion (default `10`).
- `[code_review].max_iterations` caps per-module code-review rounds (default `10`).
- `[final_review].max_iterations` caps the whole-plan integration review loop on multi-module plans; when omitted it inherits `[code_review].max_iterations` (or `10`).

Approval materializes these limits from the approved Git revision into the run's pinned workflow snapshot before Archon validates and starts the run, so changing `.execute-plan/config.toml` later does not alter an in-flight run. Exhausting `[code_review]` or `[final_review]` stops the run without a clean review and cannot be waived with `accept-plan`; to add review rounds to a stopped run from its last verified fix commit without altering its pinned snapshot, use `continue-review-context` and `continue-review` as described in `SKILL.md`. `python3 <skill directory>/scripts/execute_plan.py review-limits` validates and prints the effective resolved limits as JSON.

## Templates

- `compound-engineering`: plan review with `ce-doc-review`, implementation by `ce-work` followed by an optional `ce-simplify-code` pass, code review with `ce-code-review`, using the assistant's normally installed Compound Engineering skills. For `implement`, its `ce-work` adapter converts the unified module context into a plan document input that `ce-work` natively recognizes: the canonical plan path for a single-module plan, or a materialized module-scoped plan file (`$ARTIFACTS_DIR/execute-plan-module-plan.md`) containing shared plan context, only the active module's units/deliverable, and explicit `Scope Boundaries` for other modules and protected paths — without asking `ce-work` to bypass its own checks. Nothing is installed, pinned or copied. A missing required skill blocks the run. A skipped outer pass does not need to load the simplifier.

### Optional simplification

`[stages].simplify` supplies a method. The CE template provides `ce-simplify-code` automatically unless you override `[stages].implement`. In that case explicitly set `[simplify].enabled = true` to restore the CE method or provide your own `[stages].simplify`. `enabled = false` always wins. Enabling without any available method does not install or invent one. The inherited review method is independent.

`min_lines` is an integer ≥ 0 (default 10), `size_cutoff` an integer ≥ 1 (default 30), and `risk_paths` a list of nonempty shell-style globs added to built-in risks. The driver checks committed Git objects, not the working tree. Use `python3 <driver> simplify-screen` in the run worktree after `impl_verified` to inspect the decision without writing artifacts. The normal workflow saves it to `execute-plan-simplify-screen.json`.

- An unconfigured or disabled method, fully covered changes, non-code changes and small non-risk changes skip the separate agent turn. Missing or invalid coverage falls back to the module base. Only a full commit ID on the module ancestry chain counts. The CE implementer validates it before committing leftovers.
- Added and removed nonblank code lines both count, including tests. Unknown extensions, executable scripts and shebangs count as code. Risk paths, executable-bit changes, special Git modes, binary code and sensitive gate edits force review. Flagged decisions prevent tiny-code skips. The CE skill itself chooses review depth with `size-cutoff` based on production code. Empty proof evidence means no edits to tests or test-only helpers.
- Implementation returns `handoff` (null for generic methods without evidence; required object for completed CE work) containing `simplified_through`, `proof_tests` and `settled_decision_conflicts`. The latter name each decision, evidence and routing (`blocker` or `proceeded-and-flagged`). Never supply secrets. CE must support return-to-caller receipts, Phase 2 coverage, proof tests, pipeline cutoff and settled decisions; a missing required capability blocks the affected stage.
- The simplifier preserves scope, proof tests and settled decisions, commits edits separately and returns `status`, `not_published`, `changed`, `mode_used`, `summary`, `skills` and `blocker`. Report cumulative `changed` against `impl_head`; `mode_used` is `single-pass`, `full-team`, `preflight`, or null for a custom method without CE depth. List the method actually invoked. No edits means no new commit. Do not publish or copy a skill's full summary into a commit message.
- The driver runs `[[verify]]` once on implementation, then once more on the cumulative diff only if simplification added commits. Skill checks are additional. A skip or no-op reuses prior checks. Review fixes and whole-plan reviews do not run a new simplification pass. See `SKILL.md` for recovery, provider switching and the explicit waiver procedure.

`python3 <skill directory>/scripts/execute_plan.py templates` lists the templates; `... stage <name>` prints the instruction in effect for one stage in the current repository; `... review-limits` validates and prints the effective review-loop limits; inside an active run worktree, `... module-context` prints the active unified module context and `... implement-input [adapter]` returns the adapted implementation input.

## Verification

Each `[[verify]]` entry runs `run` (an argument list, executed from the repository root without a shell) when any changed path of the active scope matches one of `paths` and none of `except`.

- Patterns are shell-style and matched against the whole repository-relative path. `*` also crosses directories: `ui/*` is everything under `ui/`, `*.rs` is every Rust file, `go.mod` is only the root file.
- Entries run in file order. The first failing command stops the run.
- Commands run in the fresh worktree of the run, which has no installed dependencies and no untracked files. A test command that needs dependencies must be preceded by an entry with the same `paths` that installs them (for example `["pnpm", "install", "--frozen-lockfile"]`). A command that needs an untracked file, a secret or a running service does not belong here.
- A zero-finding review of the same verified commit in the same scope does not run them again; the final whole-plan review checks the combined scope.
- The driver always runs `git diff --check` on the reviewed range. With no `[[verify]]` entries that is the only check it runs itself; the implementing and fixing steps still return `behavior_change` and structured `verification_evidence` (grounded against the actual Git diff, existing test files, active plan units, concrete `{command, outcome, status}` entries (`status` in `passed` | `failed` | `not_run`, requiring at least one current `passed` command for completed verification), and deliberate `exception_reason` rationales). Verified test paths are merged into `proof_tests` for `simplify` protection, compact summaries are recorded in `<name>-code-review.md` and `<name>-plan-modules.md`, and audit flags (test exemptions or non-behavioral claims on code diffs) are passed to `code_review`.
- When `implement` returns a clean, driver-verified commit whose only gap is missing or ungrounded `verification_evidence`, the workflow runs one bounded `impl_reconcile` pass without rewriting existing production code or amending `prior_head` (permitting read-only evidence backfill or minimal appended test commits that re-run `[[verify]]`). A second incomplete return stops as `missing_input`. For `fix_code`, incomplete `verification_evidence` stops while preserving the uncommitted fix edits for evidence-only recovery via `resume-stage --from fix`.
- Commands come only from this committed file. The driver never runs a command copied from a review or a receipt.
- When a stage stops (`modules.implement`, `modules.impl_verified`, `modules.impl_reconcile`, `modules.impl_reconcile_verified`, `modules.simplify`, `modules.simplify_verified`, `modules.fix_code`, `size_modules`, or an unstructured executor returning only exit code and logs), the driver records `execute-plan-stage-blocker.json` and a per-attempt raw evidence file in `ARTIFACTS_DIR` with `category` (`missing_input`, `environment_unavailable`, `human_decision_required`, `verification_failed`, `unknown_state`), `stage`, `module`, `attempt`, `reason`, `decision_questions`, `observed_git`, `unblock_condition`, `resume_from`, and `retry_policy`. Use `stage-status` to inspect the scene and `resume-stage` to continue from the first unverified step without overwriting existing edits or re-running completed plan review/partitioning.

### Evidence and recovery boundaries

`recovery-test-path <path>` checks a naming convention, not file contents, test execution, or permission to write. A test directory or a `test` substring alone does not suffice. Use a recognized runner layout or explicit source name such as `test_parser.py`, `parser_test.go`, or `parser.spec.ts`. Test-layout checks recognize the repository root and the explicit workspace layouts `packages/<name>/` and `crates/<name>/` (for Rust inline `#[cfg(test)]`/`#[test]` in non-test-named source files, cite `<path.rs>::<test_symbol>`). A nested source directory alone is not a new package boundary. For class sources, a nested test package cannot cancel a production `main` source root. For scripts and web sources, recovery requires a candidate at the repository or package root or under its `src`, `tests`, `__tests__` or `spec` tree. Use `tests/` when a different layout is ambiguous. Routable web sources can have test-like names. Their names alone never authorize recovery edits; put new coverage outside routing directories. For ambiguous names, describe the limitation in `exception_reason` and run replacement checks, or stop for a decision. Do not rename production files to fit the convention.

Evidence must identify actual changed or tracked regular tests. Classification between `tests_added_or_changed` and `tests_reused_unchanged` is file-based: any test whose file appears in the active diff (`active.patch` / `base..HEAD` / current fix diff) belongs in `tests_added_or_changed`, and `tests_reused_unchanged` is only for unmodified Git-tracked files. If a valid test in a modified file is placed in `tests_reused_unchanged`, the driver auto-reclassifies it with an audit note instead of rejecting, without treating auto-reclassified entries as proof of newly added/changed tests (they cannot cover recovery edits and are flagged distinctly in review audit output). Workers can self-check candidate receipts read-only with `execute_plan.py check-receipt <implement|impl_reconcile|fix>` without consuming retries. An inspected or deleted test is not surviving proof. A test candidate still counts as code for the behavior audit. Only configured checks are driver verification. A claim or an exemption cannot authorize a recovery edit: every appended commit must respect protected paths, modes and test-only restrictions, every original dirty fix path and the index must stay frozen, and every surviving new or modified recovery file must appear explicitly in `tests_added_or_changed`.

| State | Implementation | Fix |
|---|---|---|
| Normal | Publish a verified checkpoint after checks and complete evidence. | Verify the exact candidate before committing. |
| Missing evidence | One automatic pass retains `prior_head`; a second incomplete receipt stops. | Preserve the original dirty snapshot; resume for evidence only. |
| Verification or inspection failure | Do not spend a recovery pass on a failed check. Retry transient inspection with the bound receipt. | If new coverage exposes a regression, report `complete=false` with a `verification_failed` blocker. On a locked candidate the driver runs configured checks without committing. Only a real driver failure on the unchanged candidate makes rework eligible; the report alone cannot. |
| Interrupted publication | Replay the saved gate on matching HEAD. Never replace pending input implicitly. | Match the saved snapshot and index; resume a prepared commit rather than committing twice. |
| Repeated recovery | Require explicit resume after a blocker. Preserve original and latest observations as history. | Ordinary retry retains the lock. A receipt or a reported failure never unlocks edits. |
| Human-authorized rework | Production edits require a return to implementation. | Require eligibility, a named authorizer and a decision. Archive the locked receipt and evidence before unlocking. If `stage-status` shows `fix_recovery.interrupted_rework`, retry `--rework-fix` with the original authorizer and decision on the unchanged candidate. An ordinary resume cannot complete that transition. |
| Provider switch | Transfer only a valid checkpoint with no pending gate. | A locked switch carries the inspected resume state and original snapshot. |
| Missing checkpoint | Stop on a missing required input. Rerun checks rather than infer success from missing results. | Restore missing lock or evidence artifacts; never infer authorization from their absence. |

## Protected paths

A run stops if implementation, simplification or a fix changes a protected path. Always protected: the plan directory (plans, module status files and review logs), `.execute-plan/`, `.compound-engineering/config.yaml`, `.githooks/` and the root `AGENTS.md`. `protected` adds more, using the same patterns as `[[verify]]` (`*` also crosses directories). The built-in list cannot be shortened; a plan that must change one of those paths has to be carried out by hand.

## Plans

- For new runs, `<name>-code-review.md` keeps `Simplify:` (`skipped`, `no_op`, `applied`, or `skipped_by_human`) alongside `Implementation skills:` and a `Settled conflict:` line per flagged decision. These survive review fixes; the module status file still shows the latest verification. Older runs need not have these artifacts.
- At every review depth the orchestrator alone reads settled decisions from `<reviewed_head>:<plan>` using the patch's commit and the scope file's plan path. The original `approved_sha` can predate plan-review edits. A null `review_plan` still means no `plan:` and no whole-plan completeness check. The first review can proceed without a journal. Missing or unreadable history never authorizes an exception. Preferences are discarded; fixable defects remain findings, required reversals need a human decision, and advisory notes belong in the summary.

- A plan is `<plan_dir>/<name>-plan.md`. Its plan-review log is `<name>-plan-review.md`, its module partition and execution status file is `<name>-plan-modules.md`, and its code-review journal is `<name>-code-review.md`, all in the same directory.
- The driver maintains `<name>-plan-modules.md` automatically in Git (never committing raw Archon JSON): it commits the initial module order, grouping rationales, acceptance checks, plan commit SHA and Archon run ID when sizing completes; updates each module to completed (with reviewed commit SHA, verification results and code-review log link) only in that module's closing zero-finding review commit; records human-authorized stage jumps (`jump-context` / `jump`) explicitly as `skipped_by_human` in both `<name>-code-review.md` and `<name>-plan-modules.md` without fabricating verification or review passes; and records whole-plan acceptance separately when the integration review passes (or when a single-module plan's whole-plan review passes). Existing entries from prior runs are preserved.
- Adopting prior progress reads supported 0.6.0–0.11.3 source records without loading their Python code. The audit commit records the selected boundary, sources, stale proofs, imported commits and attribution in both journals. The destination’s current verification and independent-review policy still apply. A changed protected configuration, dirty worktree, unavailable committed evidence or unresolved safety/decision/hook stop is not a pass. See [Adopt progress from earlier runs](../SKILL.md#adopt-progress-from-earlier-runs).
- Each log entry has a `Versions:` line with the `execute-plan` version and a `Review skills:` line; code-review entries for a module also have `Implementation skills:`. On a provider-switched child run (`switch-context` / `switch-provider`), the entry also records an `Execution route:` line (naming the resolved provider/model/effort, `switch_id`, authorizing actor, and prior route) and, for mixed-model reviews carrying `role_routes`, a `Role routes:` line preserving each role's actual provenance. When the review receipt includes `external_review`, the log entry also writes an `External review:` line preserving its coverage status, receipt state, and any classified failure reason (never marking an external review without a usable receipt as completed, rejecting a coinciding peer when `require_independent_peer: true` is configured, recording an allowed same-family peer as `外审与主审同家，不算独立外审`, and writing `本地替代，未获独立跨模型回执` when existing fallback rules substituted a local review). The skill lines are what the assistant reported for that step (`none reported` when it loaded none), so they are a record for later reconciliation, not something the driver verifies. A skill used for a fix is named in that entry's `Fix and verification:` text.
- Numbered unit headings such as `### U1. ...` must each be assigned to exactly one module. Plans without them use distinct deliverable names, or one `whole-plan` module.
- A plan may fix the grouping with a comment: `<!-- plan-modules: U1,U3 U2 -->` (modules separated by spaces, units by commas).
