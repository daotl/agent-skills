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
code_review = "..."
fix = "..."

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

  The built-in CE template instructs the agent to require a clean tree before calling `ce-work`, including on `resume-stage --from implement`. The operator must first reconcile preserved edits and refresh the resume checkpoint. `ce-work` then verifies existing commits and returns a fresh receipt. `--from verified` instead verifies existing commits directly, bypassing both `ce-work` and the outer simplification pass.

  Capture `receipt_head` when `ce-work` returns, before committing any remaining implementation edits. Accept `simplified_through` only as a full commit ID in the repository's object format on the `base..receipt_head` ancestry chain (inclusive). Missing or invalid values, including symbolic refs, fall back to `base`. Screen from that effective base through the new `HEAD` so later commits remain in scope. Skip already covered or non-code changes. Skip fewer than 10 nonblank added plus removed code lines (including tests) only outside risk surfaces such as authorization, billing, migrations, concurrency, public interfaces and workflow gates. Treat unknown extensions and executable scripts as code. These are prompt instructions, not driver-enforced thresholds.

  The outer pass uses `mode:pipeline size-cutoff:30` (the skill counts production code for depth), protects proof tests, settled decisions and module boundaries, and commits edits separately. Only a successful pass with unchanged HEAD and a clean tree counts as a no-op. It needs no extra outer tests or commit; skill and driver checks still apply. A failed check supersedes a successful `ce-work` receipt (`failed` / `verification_failed`). Unexplained commits or leftover edits block completion (`unknown_state`). `Implementation skills:` includes actual Phase 2 use even if the outer pass skips. A custom `[stages].implement` replaces the adapter and these instructions, not the inherited review method.

`python3 <skill directory>/scripts/execute_plan.py templates` lists the templates; `... stage <name>` prints the instruction in effect for one stage in the current repository; `... review-limits` validates and prints the effective review-loop limits; inside an active run worktree, `... module-context` prints the active unified module context and `... implement-input [adapter]` returns the adapted implementation input.

## Verification

Each `[[verify]]` entry runs `run` (an argument list, executed from the repository root without a shell) when any changed path of the active scope matches one of `paths` and none of `except`.

- Patterns are shell-style and matched against the whole repository-relative path. `*` also crosses directories: `ui/*` is everything under `ui/`, `*.rs` is every Rust file, `go.mod` is only the root file.
- Entries run in file order. The first failing command stops the run.
- Commands run in the fresh worktree of the run, which has no installed dependencies and no untracked files. A test command that needs dependencies must be preceded by an entry with the same `paths` that installs them (for example `["pnpm", "install", "--frozen-lockfile"]`). A command that needs an untracked file, a secret or a running service does not belong here.
- A zero-finding review of the same verified commit in the same scope does not run them again; the final whole-plan review checks the combined scope.
- The driver always runs `git diff --check` on the reviewed range. With no `[[verify]]` entries that is the only check it runs itself; the implementing step is still told to run the relevant tests.
- Commands come only from this committed file. The driver never runs a command copied from a review or a receipt.
- When a stage stops (`modules.implement`, `modules.verified`, `modules.fix_code`, `size_modules`, or an unstructured executor returning only exit code and logs), the driver records `execute-plan-stage-blocker.json` and a per-attempt raw evidence file in `ARTIFACTS_DIR` with `category` (`missing_input`, `environment_unavailable`, `human_decision_required`, `verification_failed`, `unknown_state`), `stage`, `module`, `attempt`, `reason`, `decision_questions`, `observed_git`, `unblock_condition`, `resume_from`, and `retry_policy`. Use `stage-status` to inspect the scene and `resume-stage` to continue from the first unverified step without overwriting existing edits or re-running completed plan review/partitioning.

## Protected paths

A run stops if the implementation or a fix changes a protected path. Always protected: the plan directory (plans, module status files and review logs), `.execute-plan/`, `.compound-engineering/config.yaml`, `.githooks/` and the root `AGENTS.md`. `protected` adds more, using the same patterns as `[[verify]]` (`*` also crosses directories). The built-in list cannot be shortened; a plan that must change one of those paths has to be carried out by hand.

## Plans

- The CE implementation receipt records the outer range and outcome in `Simplify:` and each flagged decision as `Settled conflict: proceeded-and-flagged | <decision> | <evidence>` in `verification`. A review fix replaces that verification in `<name>-plan-modules.md`; consult the original run output for earlier notes. These lines are not skill names.
- At every review depth the orchestrator alone reads settled decisions from `<reviewed_head>:<plan>` using the patch's commit and the scope file's plan path. The original `approved_sha` can predate plan-review edits. A null `review_plan` still means no `plan:` and no whole-plan completeness check. The first review can proceed without a journal. Missing or unreadable history never authorizes an exception. Preferences are discarded; fixable defects remain findings, required reversals need a human decision, and advisory notes belong in the summary.

- A plan is `<plan_dir>/<name>-plan.md`. Its plan-review log is `<name>-plan-review.md`, its module partition and execution status file is `<name>-plan-modules.md`, and its code-review journal is `<name>-code-review.md`, all in the same directory.
- The driver maintains `<name>-plan-modules.md` automatically in Git (never committing raw Archon JSON): it commits the initial module order, grouping rationales, acceptance checks, plan commit SHA and Archon run ID when sizing completes; updates each module to completed (with reviewed commit SHA, verification results and code-review log link) only in that module's closing zero-finding review commit; records human-authorized stage jumps (`jump-context` / `jump`) explicitly as `skipped_by_human` in both `<name>-code-review.md` and `<name>-plan-modules.md` without fabricating verification or review passes; and records whole-plan acceptance separately when the integration review passes (or when a single-module plan's whole-plan review passes). Existing entries from prior runs are preserved.
- Each log entry has a `Versions:` line with the `execute-plan` version and a `Review skills:` line; code-review entries for a module also have `Implementation skills:`. On a provider-switched child run (`switch-context` / `switch-provider`), the entry also records an `Execution route:` line (naming the resolved provider/model/effort, `switch_id`, authorizing actor, and prior route) and, for mixed-model reviews carrying `role_routes`, a `Role routes:` line preserving each role's actual provenance. When the review receipt includes `external_review`, the log entry also writes an `External review:` line preserving its coverage status, receipt state, and any classified failure reason (never marking an external review without a usable receipt or a peer coinciding with the active execution route as completed, and writing `本地替代，未获独立跨模型回执` when existing fallback rules substituted a local review). The skill lines are what the assistant reported for that step (`none reported` when it loaded none), so they are a record for later reconciliation, not something the driver verifies. A skill used for a fix is named in that entry's `Fix and verification:` text.
- Numbered unit headings such as `### U1. ...` must each be assigned to exactly one module. Plans without them use distinct deliverable names, or one `whole-plan` module.
- A plan may fix the grouping with a comment: `<!-- plan-modules: U1,U3 U2 -->` (modules separated by spaces, units by commas).
