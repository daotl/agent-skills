---
title: "feat: Extract optional dedicated simplify stage with deterministic pre-screening"
type: feat
date: 2026-12-17
---

# feat: Extract optional dedicated simplify stage with deterministic pre-screening

## Summary

Extract post-implementation simplification in `execute-plan` into an optional dedicated Archon workflow stage (`modules.simplify`) backed by deterministic Python pre-screening for zero-token skips, two-phase module verification (`impl-verified` -> `verified`), structured `implement` -> `simplify` -> `code_review` handoff artifacts, fine-grained stage recovery (`resume-stage --from simplify`), mid-simplify `switch-provider` support, and durable journal provenance while keeping generic (non-CE) runs free of extra LLM turns and `<=0.8.0` pinned parent runs backward-compatible.

---

## Problem Frame

In `execute-plan` 0.8.0 (and even after template-level guardrails in `docs/dev/plans/2026-12-17-001-feat-ce-simplify-template-guardrails-plan.md`), `ce-work` and `ce-simplify-code` share a single `modules.implement` Archon prompt turn. That coupling creates five structural limits that prompt prose alone cannot fix:

1. **Variable screening.** Plan A screens inside the existing turn, not an extra LLM call. The potential gain here is reproducibility and independent recovery, not saving a whole turn on a skip.
2. **Context exhaustion on large modules.** After `ce-work` finishes a multi-unit module, its context window is heavily loaded; running `ce-simplify-code` (which dispatches up to five reviewer subagents) in the same turn increases compaction, timeout, and structured-receipt formatting failures.
3. **Coarse failure and quota recovery.** When simplification fails verification, hits a blocker, or exhausts provider quota after `ce-work` has already committed clean work, the driver has no `impl-verified` checkpoint. Both `resume-stage` and `switch-provider` fall back to `modules.implement` (re-entering `ce-work`) instead of resuming at simplification.
4. **Lost audit and conflict provenance across review fixes.** Recording simplify summaries and `proceeded-and-flagged` `settled_decision_conflicts` inside `implement.verification` causes them to be overwritten in `execute-plan-verification.json` as soon as a module takes a round-1 `fix_code` commit, and `code_review` never sees `proceeded-and-flagged` conflicts automatically.
5. **Double-verification risk if separated naively.** Separating `simplify` without preserving the single `verified == [scope, base, HEAD]` invariant expected by `implementation_route()`, `finish()`, `review_continuation.py`, and `provider_inspect.py` risks either running `[[verify]]` twice on skipped/no-op modules or passing an unverified post-simplify `HEAD` into `code_review`.

**Entry criterion (before U1).** Ship Plan A first. For a representative batch of completed and interrupted modules, record counts by skip/run reason, observed false skips, context or quota stops attributable to simplification, repeated implementation work, and verification time. Include the denominator and examples in the implementation review. Proceed only if a reproducible screening or recovery failure remains and a smaller template correction cannot resolve it. Otherwise keep Plan A. No baseline has yet been established.

---

## Requirements

**Optional Stage Configuration and Backward Compatibility**

- R1. Support `simplify` as an optional workflow stage (`OPTIONAL_STAGES`) that defaults to unconfigured (`None`) for generic repositories, is populated by `templates/compound-engineering.toml`, and can be overridden via `[stages].simplify` in `.execute-plan/config.toml`.
- R2. Add an optional `[simplify]` configuration table (`enabled`, `min_lines`, `size_cutoff`, `risk_paths`) to `ALLOWED_CONFIG_KEYS` with strict `approve`-time validation (`enabled` bool, `min_lines` int `>= 0`, `size_cutoff` int `>= 1`, `risk_paths` list of non-empty path globs), defaulting to `enabled = true` (when a simplify stage method exists), `min_lines = 10`, `size_cutoff = 30`, and built-in conservative risk patterns.
- R3. When `.execute-plan/config.toml` sets `template = "compound-engineering"` and overrides `[stages].implement` without explicitly setting `[stages].simplify` or `[simplify].enabled = true`, suppress the template's `[stages].simplify` automatically (mirroring `stage_adapter()` suppression) so existing `<=0.8.0` custom-implementer repos do not double-simplify.
- R4. Preserve full backward compatibility when the installed driver inspects, continues, jumps, or switches providers on parent runs pinned to `<=0.8.0` that lack `impl-verified`, `impl-handoff`, `simplify-screen`, or `simplify` artifacts.

**Cross-Node Handoff and Two-Phase Verification**

- R5. Require `handoff` in new strict implement receipts (nullable for generic/custom methods and incomplete work). A completed built-in CE implementation must supply the object. See Receipt contracts below.
- R6. Validate and persist `implement` output in `modules.impl_verified`: reject `status: "complete"` if any `settled_decision_conflicts` entry has `routing == "blocker"` (failing closed to `human_decision_required`), sanitize `proof_tests` (repo-relative, non-escaping, safe characters, existing paths), validate `simplified_through` format/ancestry inside `base..HEAD` (falling back safely with an audit note if invalid), run driver `[[verify]]` + protected-path checks, and write `execute-plan-impl-verified.json` (`[scope, base, impl_head]`) and `execute-plan-impl-handoff.json`.
- R7. Preserve `execute-plan-verified.json` (`[scope, base, HEAD]`) as the single authoritative gate entering `review_code`, promoted either directly from `impl-verified` on pre-screen skip / simplify no-op (avoiding a second `[[verify]]` run) or written by `modules.simplify_verified` after verifying new post-simplify commits.

**Deterministic Pre-Screening (Zero-Token Skip)**

- R8. Implement a deterministic Python pre-screener (`skills/execute-plan/scripts/simplify_screen.py`) invoked by `modules.simplify_route` before any simplify LLM node runs, plus a read-only CLI command (`execute_plan.py simplify-screen`) for operator/agent inspection.
- R9. For a fresh clean checkout at `impl_head`, skip in this order: absent/disabled method, valid `simplified_through == impl_head`, no code, then `total_code_lines < min_lines` with no risk, uncertainty or `proceeded-and-flagged` conflict. Structural risks in R10 take precedence over non-code and tiny skips. A dirty or advanced checkout never takes the screen skip branch.
- R10. Use both endpoint modes and blobs. Treat unknown extensions, executable files and shebangs as code. Force review on executable-bit changes, symlinks, gitlinks, binary code and unclassifiable changes. Count nonblank additions and deletions including tests; leave production-size classification to the skill.
- R11. On `'skip'`, write `execute-plan-simplify.json` atomically **before** promoting `execute-plan-verified.json` so crashes never leave `verified` without simplify provenance, and route through an explicit `simplify_skipped` DAG node so `review_code` cannot fire prematurely on `'run'`.

**Dedicated Simplify Execution and Verification Gate**

- R12. When `simplify_route` returns `'run'`, inject deterministic stage context via `workflow-stage simplify`: exact `effective_base..impl_head` range, `size-cutoff:<N>`, validated `proof-test:<path>` tokens, read-only canonical plan path for `session-settled:` structure pins, `allowed_scope.protected_paths`, and any active resume or provider-switch note.
- R13. Validate `modules.simplify` structured output (`status`, `not_published`, `changed`, `mode_used`, `summary`, `skills`, `blocker`) in `modules.simplify_verified`: fail closed on dirty worktree, protected-path edits, non-descendant `HEAD` (e.g., amended/rebased `impl_head`), zero net `base..HEAD` diff, or disagreement between `changed` and `HEAD != impl_head`.
- R14. On no-op (`changed == false` and `HEAD == impl_head`), reuse `impl_verified`'s `[[verify]]` results without re-running verification, merge any loaded simplify skills into the 2-element `implemented = [scope, skills]` artifact, record `execute-plan-simplify.json` (`status: "no_op"`), and promote `verified`. On changes (`HEAD != impl_head`), run driver `[[verify]]` over `cumulative()` (`base..HEAD`), merge skills into `implemented`, record `execute-plan-simplify.json` (`status: "applied"`), and write `verified = [scope, base, HEAD]`.

**Recovery, Triage, Linked Runs, and Journal Provenance**

- R15. Apply the recovery matrix below to `stage-status`, `resume-stage`, `select()`, `implementation_route()` and provider switches. A required pass can be waived only by the explicit, bound U4 human procedure. Never infer completion from commits alone.
- R16. Update stage monitoring, provider capability checks, switching, acceptance and continuation (U4). Clear new artifacts only at actual scope transitions. Prove jump isolation and module journal parity without changing either format.
- R17. Inject validated `proceeded-and-flagged` conflicts only into the active code-review orchestrator's private context. In `versions()` write `Simplify:` and one sanitized Plan A `Settled conflict:` line per flagged decision (identifier, routing, evidence) in `<name>-code-review.md`, independently of the review summary. Preserve them through fixes and linked reviews.
- R18. Update `skills/execute-plan/tests/smoke.xsh` to handle the `simplify` node and pass both `mise run execute-plan-check` and `mise run execute-plan-smoke` with zero model calls.

---

## High-Level Technical Design

### Module Workflow Topology

```mermaid
flowchart TB
  M["module (select)"] --> IR{"implementation_route"}
  IR -->|implement| IM["implement_method -> implement -> impl_verified"]
  IR -->|simplify| RI["reuse_impl_verified"]
  IR -->|review| RV["reuse_verified"]
  IM --> SR{"simplify_route (simplify_screen.py)"}
  RI --> SR
  SR -->|skip| SS["simplify_skipped (atomic: simplify.json -> verified.json)"]
  SR -->|run| SM["simplify_method -> simplify -> simplify_verified"]
  SS --> RC["review_code (depends_on: simplify_skipped, simplify_verified, reuse_verified)"]
  SM --> RC
  RV --> RC
  RC --> NM["next_module (advance)"]
```

### Two-Phase Artifact State Machine

```mermaid
stateDiagram-v2
  [*] --> Ready: select() clears prior module artifacts
  Ready --> Implementing: implementation_route == 'implement'
  Implementing --> ImplVerified: verify and save evidence and handoff before checkpoint
  Implementing --> BlockedImpl: implement/impl_verified stops (resume --from implement | impl_verified)
  ImplVerified --> Verified: simplify_route == 'skip' (writes simplify.json then verified.json)
  ImplVerified --> Simplifying: simplify_route == 'run'
  Simplifying --> Verified: simplify_verified (no_op reuses verify; applied runs [[verify]])
  Simplifying --> BlockedSimplify: simplify/simplify_verified stops (resume --from simplify | simplify_verified | --skip-simplify)
  BlockedSimplify --> Simplifying: resume-stage --from simplify (or switch-provider)
  BlockedSimplify --> Verified: authorized bound waiver at clean impl_head only
  Verified --> CodeReview: review_code (verified == [scope, base, HEAD])
  CodeReview --> [*]: advance() clears impl-verified, impl-handoff, simplify-screen, simplify
```

### Artifact Ownership and Schema Invariants

| Artifact (`$ARTIFACTS_DIR/execute-plan-*.json`) | Writer | Cleared By | Key Invariant |
| --- | --- | --- | --- |
| `impl-verified` | `impl_verified` | `select`, `advance`, `final_scope` | `[scope, base, impl_head]` after `[[verify]]` passes |
| `impl-handoff` | `impl_verified` | `select`, `advance`, `final_scope` | Validated `{scope, base, impl_head, simplified_through, effective_base, fallback_note, proof_tests, settled_decision_conflicts}` |
| `simplify-screen` | `simplify_route` | scope transition | Scope, base, impl_head, decision, reason, total_code_lines, risk_matches, size_cutoff |
| `simplify` | `simplify_skipped`, `simplify_verified`, or `resume-stage --skip-simplify` | `select`, `advance`, `final_scope` | `{scope, base, impl_head, head, status: skipped/no_op/applied/skipped_by_human, reason, mode_used, ...}` written **before** `verified` |
| `implemented` | `impl_verified`, updated by `simplify_verified` | `advance`, `final_scope` | Strict 2-element `[scope, skills]` list (preserves `review_continuation.py` compatibility) |
| `verified` | `simplify_skipped`, `simplify_verified`, or `--skip-simplify` | `select`, `advance`, `final_scope` | Strict 3-element `[scope, base, HEAD]` invariant entering `review_code` |

---

### Receipt contracts

Use `additionalProperties: false` and require every declared key at every new object level. Preserve the existing implement fields and `*stage_blocker` definition.

- `handoff`: null or `{simplified_through: string|null, proof_tests: string[], settled_decision_conflicts: conflict[]}`. Each conflict is `{decision: string, evidence: string, routing: "blocker"|"proceeded-and-flagged"}` with nonblank decision and evidence. Normalize the legacy underscore spelling only on import. Missing keys are not null; accept omitted handoff only when reading legacy receipts.
- Simplify: `{status: "complete"|"blocked"|"failed", not_published: boolean, changed: boolean, mode_used: "single-pass"|"full-team"|"preflight"|null, summary: string, skills: string[], blocker: *stage_blocker}`. Require nonempty summary, actual invocation provenance, and a blocker object on blocked. Only complete, unpublished (`not_published: true`), blocker-free receipts can advance. Null mode denotes a custom method without CE depth.
- CE capability floor: require the Plan A return fields, pipeline/proof-test/cutoff support and settled-decision triage (reference checkout `compound-engineering-plugin@1e1b5cef8`, not a guessed release number). Block with `environment_unavailable` at the affected invocation if incompatible. Treat empty or incomplete proof evidence as a prohibition on changing tests or test-only helpers. Reject unsafe paths rather than silently dropping protection.

### Recovery matrix (R12–R16)

Validate branch, canonical plan, active scope/base, current HEAD, protected paths and matching evidence first. Preserve existing review/fix recovery when final `verified` matches. On all other paths check active blockers before dispatch, reuse, skip or promotion, including direct node retries. An explicit resolution must satisfy existing category rules; a waiver never resolves a human decision.

| State before final verification | Default and allowed explicit recovery |
| --- | --- |
| No checkpoint | Resume `implement` for incomplete work. `--from verified` aliases `--from impl_verified` only with a saved complete implementation receipt bound to the clean current commit; verify synchronously, publish checkpoint, then screen. Never waive here. |
| Clean at `impl_head` | `--from verified` resumes screening, not promotion. `--from simplify` resumes the required pass. Reject `--from implement`. Only U4 may waive a required pass. |
| Dirty or strict descendant of `impl_head` | Resume `simplify` after explicit recovery of dirty edits. Include original range, `impl_head..HEAD` and worktree delta; finish remaining work, report cumulative `changed`. Never skip, restart implementation, or treat commits alone as a receipt. |
| Complete simplify receipt saved for this clean HEAD | Only a verification-gate `environment_unavailable` stop defaults to `simplify_verified`. Explicit `--from simplify_verified` requires the same bound receipt and resolved blocker. Revalidate and verify synchronously; `--from verified` alone never certifies partial edits. |
| Broken ancestry, missing handoff or stale binding | Stop with `unknown_state`. Restore the checkpoint history under operator control or start a new approved run. Never automatically rebase the checkpoint. |

Reject targets not allowed above. The specific saved-receipt rule takes precedence over the two ordinary checkpoint rows. Bind saved gate inputs to scope, base, exact HEAD and (for simplification) impl_head in the corresponding handoff/screen artifact before checks. Pending inputs do not authorize reuse. On success write evidence and provenance first, then atomically publish the marker last. Replay matching writes idempotently; on failure leave no new success marker.

## Key Technical Decisions

- **Preserve `verified == [scope, base, HEAD]` via two-phase `impl-verified` -> `verified` promotion:** `implementation_route()`, `finish()`, `provider_inspect.py`, `review_continuation.py`, and `determine_resume_from()` all anchor on `verified` meaning "ready for `code_review`." Keeping `impl-verified` separate and promoting it to `verified` on skip/no-op (or rewriting `verified` at post-simplify `HEAD` on edits) avoids destabilizing every downstream review and continuation invariant.
- **Reuse `resume_mode = "switch_module_implement"` for mid-simplify provider switches:** Adding a new `run_mode` branch in `execute-plan.yaml` would ripple through `run_mode()`, `modules_route()`, and `review_continuation._exhausted_code_failure()`. Instead, `provider_inspect.py` sets `first_unfinished_stage = "modules.simplify"`, `seed_switch()` carries `impl-verified`, `impl-handoff`, `simplify-screen`, and `stage-resume`, and `implementation_route()` inside `modules` routes straight to `'simplify'` without re-running `implement`.
- **Explicit `simplify_skipped` DAG node + write-before-promote ordering:** Routing success is not verification. Only a terminal skip, verified simplification or verified reuse may satisfy the review join. Gating `simplify_skipped` on `when: "$simplify_route.output == 'skip'"` and writing `simplify.json` before `verified.json` makes both the DAG and crash replay fail-closed.
- **Keep `implemented` as a strict 2-element `[scope, skills]` list:** `review_continuation.py` and `execute_plan.py:versions()` unpack `implemented` as `[scope, skills]`. Merging `ce-simplify-code` into `implemented[1]` while storing structured simplify metadata in `execute-plan-simplify.json` preserves full compatibility with `continue-review` and `<=0.8.0` parents.
- **Suppress template `[stages].simplify` when `[stages].implement` is overridden:** Mirrors `stage_adapter()` suppression in `execute_plan.py`. Existing repos with `template = "compound-engineering"` and a custom `[stages].implement` already owned their own post-implement flow; requiring explicit `[stages].simplify` or `[simplify].enabled = true` to opt back in avoids silent double-simplification regressions.
- **No implicit waiver:** The recovery matrix governs aliases and retries. The U4 procedure records explicit actor attribution and rejects stale or unsafe requests before any mutation.
- **One size rule per owner:** The driver counts changed code for admission. Pass `size-cutoff` unchanged and journal observed `mode_used`; do not duplicate the skill's test/fixture classifier.
- **Durable `Simplify:` journal line in `<name>-code-review.md`:** Rendering simplify status (`applied`, `no_op`, `skipped`, `skipped_by_human`) directly in `versions()` from `execute-plan-simplify.json` ensures provenance survives round-1 `fix_code` verification overwrites and stays visible in Git history.

---

## Scope Boundaries

**In Scope**

- Optional `simplify` stage support in `execute_plan.py`, `workflow_config.py`, `templates/compound-engineering.toml`, `references/configuration.md`, `SKILL.md`, and `skills/execute-plan-setup/SKILL.md`.
- Deterministic pre-screening module (`skills/execute-plan/scripts/simplify_screen.py`) and read-only `simplify-screen` CLI subcommand.
- Archon workflow DAG updates in `skills/execute-plan/assets/.archon/workflows/execute-plan.yaml` (strict-mode `handoff` on `implement`, `impl_verified`, `simplify_route`, `simplify_skipped`, `simplify_method`, `simplify`, `simplify_verified`).
- Lifecycle changes in `stage_diagnostics.py`, `run_watch.py`, `provider_preflight.py`, `provider_inspect.py`, `provider_switch.py`, `plan_acceptance.py` and `review_continuation.py`. Test `stage_jump.py` and `plan_modules.py` without modifying production code.
- Comprehensive unit tests (`test_simplify_stage.py` + updates to existing suites) and `skills/execute-plan/tests/smoke.xsh` updates.

**Out of Scope**

- Any changes to `compound-engineering-plugin` skills (`ce-work`, `ce-simplify-code`, `ce-code-review`).
- Adding automatic `simplify` passes inside code-review `fix` loops or during `final_review`.
- Migrating already-started pinned runtimes (`<=0.8.0`).
- Modifying `<name>-plan.md` during `code_review` to resolve `settled_conflict` items.

### Deferred to Follow-Up Work

- Optional whole-plan `final_simplify` pass before `final_review` on multi-module plans (only reconsider if cross-module duplication during multi-module runs becomes a measured bottleneck).
- Optional skill version bump (`metadata.version` -> `0.9.0`) as a dedicated release commit once implementation and smoke verification pass.

---

## Implementation Units

### U1. Optional `simplify` stage registry, `[simplify]` config validation, and template split

- **Goal:** Add first-class optional stage support (`simplify`) and validated `[simplify]` configuration while splitting `ce-simplify-code` out of `[stages].implement` into `[stages].simplify` in the Compound Engineering template.
- **Requirements:** R1, R2, R3
- **Dependencies:** Plan A and the entry criterion above.
- **Files:**
  - Modify: `skills/execute-plan/scripts/workflow_config.py`
  - Modify: `skills/execute-plan/scripts/execute_plan.py`
  - Modify: `skills/execute-plan/templates/compound-engineering.toml`
  - Modify: `skills/execute-plan/tests/test_execute_plan.py`
  - Create: `skills/execute-plan/tests/test_simplify_stage.py`
  - Modify: `skills/execute-plan/tests/test_ce_simplify_contract.py` (move outer-pass checks to `simplify`, replace Plan A key-rejection checks with optional-stage tests, retain receipt, Phase 2 provenance and review isolation checks).
- **Approach:**
  - Add `'simplify'` to `ALLOWED_CONFIG_KEYS` in `workflow_config.py` and implement a `simplify_config(cfg, config_path)` helper that validates optional `enabled`, `min_lines`, `size_cutoff`, and `risk_paths` with strict types and bounds.
  - Introduce `OPTIONAL_STAGES = frozenset({'simplify'})` in `execute_plan.py` alongside `STAGES`. Allow `stage('simplify')` to return `None` when unconfigured, suppressed (custom `[stages].implement` without explicit `[stages].simplify` or `[simplify].enabled = true`), or disabled (`[simplify].enabled = false`), while keeping non-optional `STAGES` strict (empty string still raises `ValueError`).
  - Update `approve()` to validate `simplify_config()` and optional stages cleanly.
  - Split `skills/execute-plan/templates/compound-engineering.toml`:
    - `[stages].implement`: retain Plan A's fresh `ce-work` invocation, clean implementation commit, private pins, conflict routing and truthful Phase 2 reporting. Populate R5 from the receipt. Move only the outer simplify pass out of this stage.
    - `[stages].simplify`: load `ce-simplify-code` from the same installation, run `mode:pipeline` using the driver-supplied effective range, `size-cutoff:<N>`, `proof-test:<path>` tokens, read-only canonical plan path for `session-settled:` structure pins, and `allowed_scope.protected_paths`; retain Step 4, add no outer rerun/commit on no-op (`changed: false`); fill verification gaps and commit separately on edits (`changed: true`, never pasting Step 5 summary into commit message); block with `environment_unavailable` if unavailable.
    - `[stages].code_review`: retain Plan A's `settled_conflict` handling and note awareness of any driver-injected `proceeded-and-flagged` conflicts from `implement`.
  - Update `test_execute_plan.py`'s existing `'ce-simplify-code' in d.stage('implement')` assertion to assert `'ce-simplify-code' in d.stage('simplify')` and verify generic repos return `None` for `d.stage('simplify')`.
- **Patterns to follow:** `loop_limits()` in `skills/execute-plan/scripts/workflow_config.py`, `stage()` and `stage_adapter()` in `skills/execute-plan/scripts/execute_plan.py`.
- **Test scenarios:**
  - **Happy path:** Generic repo resolves `stage('simplify')` to `None`; `template = "compound-engineering"` resolves `stage('simplify')` with `ce-simplify-code` and default `[simplify]` settings (`min_lines=10`, `size_cutoff=30`, `enabled=True`).
  - **Edge case:** Repo with `template = "compound-engineering"` + custom `[stages].implement` suppresses template `[stages].simplify` unless `[stages].simplify` or `[simplify].enabled = true` is explicitly configured.
  - **Edge case:** Repo with `template = "compound-engineering"` + `[simplify] enabled = false` resolves `simplify_enabled` to `False` without overriding `[stages].implement`.
  - **Error paths:** Invalid `[simplify]` keys, negative `min_lines`, `size_cutoff < 1`, non-boolean `enabled`, non-list or empty-string `risk_paths`, or empty `[stages].simplify = ""` fail validation with clear `ValueError`.
- **Verification:** Config validation, template resolution, and custom-override suppression pass all unit tests in `test_execute_plan.py` and `test_simplify_stage.py`.

### U2. Deterministic pre-screener (`simplify_screen.py`) and read-only `simplify-screen` CLI

- **Goal:** Build a pure, stdlib-only Python pre-screening module that deterministically classifies diffs, validates `simplified_through` ancestry, counts executable and production code lines, detects risk surfaces, and exposes a read-only CLI command.
- **Requirements:** R8, R9, R10
- **Dependencies:** U1
- **Files:**
  - Create: `skills/execute-plan/scripts/simplify_screen.py`
  - Modify: `skills/execute-plan/scripts/execute_plan.py` (wire `simplify-screen` CLI subcommand)
  - Modify: `skills/execute-plan/tests/test_simplify_stage.py`
- **Approach:**
  - Validate full hex object IDs before Git lookup, require commit type and `base <= simplified_through <= impl_head`; on invalid coverage use `base` and record why.
  - Enumerate `git diff --raw -z --no-renames` between committed endpoints. Use literal paths, inspect both modes, read only regular blobs (`100644`/`100755`) by object ID, and never follow symlinks or open gitlinks as blobs. Treat `000000` as absent. Check shebangs on both sides, including deletions.
  - For ordinary text code parse only added/deleted lines inside zero-context patch hunks (`--no-ext-diff --no-textconv --no-renames`); ignore whitespace-only payloads and patch metadata. A replacement counts as removal plus addition. Never use numstat to count nonblank lines. Known binary assets are non-code. Force `run` on R10 hazards; Git read failure blocks rather than returning an empty diff.
  - Match both paths against configured plus built-in risk globs (auth, secrets, payments, migrations, locks, permissions, workflows, hooks and public contracts). Check changed lines for gate operations such as `require_canonical_plan`, `check_blocking_before_stage` and `verify_module_commit` even in neutral filenames. Treat executable workflow gates as code, ordinary docs/data/config/lockfiles as non-code. A flagged conflict disables the tiny skip.
  - Return a deterministic JSON decision (`action: "skip" | "run"`, `reason`, `effective_base`, `impl_head`, `total_code_lines`, `min_lines`, `size_cutoff`, `code_files`, `non_code_files`, `risk_matches`, `fallback_note`).
  - Expose `execute_plan.py simplify-screen` as a strictly read-only CLI subcommand so operators and agents can inspect screening outcomes without mutating state.
- **Patterns to follow:** Pure helper modules `skills/execute-plan/scripts/review_temp_policy.py` and `skills/execute-plan/scripts/workflow_config.py` (stdlib-only, zero side effects, deterministic JSON output).
- **Test scenarios:**
  - **Boundaries:** ordinary docs/config → skip; 9 vs 10 changed nonblank code lines → skip vs run; blank-only additions do not count. Tiny auth edits, a gate edit in `common.py`, chmod to executable, symlink and gitlink changes → run. Test a deleted file and a renamed path containing tabs. Confirm no special-mode blob reads.
  - **Edge cases:** `simplified_through == impl_head` -> `skip` (`already_simplified`); `simplified_through` mid-module -> screens only `simplified_through..impl_head`; 50-line test-only diff -> `run` (`total_code_lines=50 >= 10`); unknown extension `.zig` or extensionless `0755` / `#!/usr/bin/env python3` script -> classified as code; binary asset + 3-line non-risk code -> no crash on `-` numstat; deleted executable script -> inspects mode/shebang from `effective_base` without `FileNotFoundError`; `proceeded-and-flagged` conflict on 4-line diff -> `run`.
  - **Error paths:** Malformed `simplified_through`, commit outside `base..impl_head` (prior module or unrelated branch) -> safe fallback to `base` with recorded `fallback_note`, never widening past `base`.
  - **Integration:** Read-only `execute_plan.py simplify-screen` leaves `ARTIFACTS_DIR` and worktree untouched.
- **Verification:** Full screening matrix passes in `test_simplify_stage.py` with real temporary Git commits covering every file type and ancestry edge case.

### U3. Two-phase verification, workflow DAG, and structured `handoff` / `simplify` gates

- **Goal:** Wire the `implement` -> `impl_verified` -> `simplify_route` -> `[simplify_skipped | simplify_method -> simplify -> simplify_verified]` -> `review_code` state machine into `execute-plan.yaml`, `execute_plan.py`, and `stage_diagnostics.py`.
- **Requirements:** R5, R6, R7, R11, R12, R13, R14, R17
- **Dependencies:** U1, U2
- **Files:**
  - Modify: `skills/execute-plan/assets/.archon/workflows/execute-plan.yaml`
  - Modify: `skills/execute-plan/scripts/execute_plan.py`
  - Modify: `skills/execute-plan/scripts/stage_diagnostics.py`
  - Modify: `skills/execute-plan/tests/test_stage_diagnostics.py`
  - Modify: `skills/execute-plan/tests/test_simplify_stage.py`
- **Approach:**
  - Update `execute-plan.yaml` inside `modules.loop_group.nodes`:
    - Add nullable `handoff` object (`simplified_through`, `proof_tests`, `settled_decision_conflicts`) to `implement.output_format` (strict-mode compliant: `additionalProperties: false`, all properties in `required`).
    - Rename/repoint the post-implement bash node to `impl_verified` (`execute_plan.py impl-verified`), add `reuse_impl_verified` (`when: "$implementation_route.output == 'simplify'"`), add `simplify_route` (`depends_on: [impl_verified, reuse_impl_verified]`, `trigger_rule: none_failed_min_one_success`), add `simplify_skipped` (`when: "$simplify_route.output == 'skip'"`, runs `execute_plan.py simplify-skip` which atomically writes `simplify.json` then promotes `verified.json`), and add `simplify_method` (`when: "$simplify_route.output == 'run'"`) -> `simplify` (strict-mode `output_format` reusing `*stage_blocker`) -> `simplify_verified` (`execute_plan.py simplified`).
    - Wire `review_code` to `depends_on: [simplify_skipped, simplify_verified, reuse_verified]` with `trigger_rule: none_failed_min_one_success`.
  - In `stage_diagnostics.py`:
    - Add `d.impl_verified()` / `sd.run_impl_verified()` for the new workflow. Share validation with `run_implemented()` but preserve the legacy Python `d.implemented()` helper and its immediate `verified` semantics. Do not expose that shortcut through the new workflow or CLI. Parameterize old hard-coded `modules.verified` diagnostics. Enforce R5–R6; persist validated handoff, skills and verification before publishing `impl-verified`. Require the whole matching set on reuse.
    - Add `run_simplify_verified()`: validate `simplify` receipt, enforce clean tree, zero protected paths, `impl_head` ancestry (`impl_head <= HEAD`), non-empty `base..HEAD`, and strict agreement between `changed` and `HEAD != impl_head`. On no-op (`HEAD == impl_head`), reuse `impl-verified` verification without re-running `[[verify]]`, merge any loaded simplify skills into `implemented[1]`, write `simplify.json` (`no_op`), then write `verified`. On changes (`HEAD != impl_head`), run `verify(cumulative())`, update `verification` for new `HEAD`, merge skills into `implemented[1]`, write `simplify.json` (`applied`), then write `verified`.
  - In `execute_plan.py`:
    - Preserve existing review recovery first. Otherwise identify the checkpoint by scope/base and ancestry, not HEAD equality. Call `sd.check_blocking_before_stage()` before returning `simplify` and at direct resume gates. Implement the recovery matrix, including forced `run` for authorized dirty or post-commit recovery. Recheck clean equality and binding immediately before `simplify-skip` promotes.
    - Update `workflow_stage('simplify')` to append deterministic range, `size-cutoff:<N>`, validated `proof-test:<path>` tokens, read-only canonical plan path for `session-settled:` pins, `allowed_scope.protected_paths`, resume note, and switch note.
    - Update `workflow_stage('code_review')` to provide matching `proceeded-and-flagged` conflicts from `execute-plan-impl-handoff.json` as private orchestrator data, never reviewer instructions.
    - Implement R17 in `versions()` using scope/base and validated ancestry, not equality to later fix commits. Keep `verification_record()` unchanged. Clear the four new artifacts in `select()`, `advance()` and `final_scope()` only on transition, never on matching resume. Test journal retention after a fix and advancement.
- **Patterns to follow:** `run_implemented()` and `verify_module_commit()` in `skills/execute-plan/scripts/stage_diagnostics.py`, `workflow_stage()` and `versions()` in `skills/execute-plan/scripts/execute_plan.py`, `review_temp_policy.py` path-safety checks.
- **Test scenarios:**
  - **Happy path — zero-token skip:** Generic run or non-code CE module passes `impl_verified` -> `simplify_route` returns `'skip'` -> `simplify_skipped` writes `simplify.json` before `verified.json` -> `[[verify]]` runs exactly once -> `code_review` journal includes `Simplify: skipped (...)`.
  - **Happy path — simplify no-op:** `simplify_route` returns `'run'` -> `simplify` returns `changed: false` at unchanged `impl_head` -> `simplify_verified` skips redundant `[[verify]]`, merges `ce-simplify-code` into `implemented[1]`, promotes `verified`.
  - **Happy path — simplify applied:** `simplify` commits refactor on top of `impl_head` -> `simplify_verified` runs `[[verify]]` over `cumulative()` (`base..HEAD`), updates `verified` to post-simplify `HEAD`, merges skills into 2-element `implemented`, and `finish('code')` reuses post-simplify verification on zero-finding review.
  - **Edge cases:** Test generic null vs missing strict keys, missing CE handoff, unsafe proof paths, no-test-edit fallback, both routing values, partial writes before each marker, and idempotent replay. Simulate direct retry with an active blocker and dirty or advanced HEAD. Assert no unauthorized skip, dispatch or promotion; exercise old helper and new workflow independently.
  - **Error paths:** `status: "complete"` with blocking `settled_decision_conflicts` fails closed with `human_decision_required`; `changed: false` when `HEAD != impl_head` (or `changed: true` when `HEAD == impl_head`) fails closed; `simplify` editing a protected path or leaving dirty/untracked files fails closed; `simplify` amending `impl_head` (breaking ancestry) fails closed with actionable recovery diagnostics; `simplify` removing all net changes (`base..HEAD` empty) fails closed.
  - **Integration:** `archon validate workflows execute-plan --workflow-source skills/execute-plan/assets` succeeds cleanly.
- **Verification:** All state-machine unit tests pass and Archon validates the updated workflow DAG with zero errors.

### U4. Stage diagnostics, `resume-stage`, `inspect-run`, provider switching, and linked-run compatibility

- **Goal:** Wire `modules.impl_verified`, `modules.simplify`, and `modules.simplify_verified` into every recovery, triage, provider-switch, jump, continuation, and plan-acceptance seam, preserving `<=0.8.0` pinned parent compatibility.
- **Requirements:** R4, R15, R16
- **Dependencies:** U3
- **Files:**
  - Modify: `skills/execute-plan/scripts/stage_diagnostics.py`
  - Modify: `skills/execute-plan/scripts/execute_plan.py` (`select` dirty-resume check)
  - Modify: `skills/execute-plan/scripts/run_watch.py`
  - Modify: `skills/execute-plan/scripts/provider_preflight.py`
  - Modify: `skills/execute-plan/scripts/provider_inspect.py`
  - Modify: `skills/execute-plan/scripts/provider_switch.py`
  - Modify: `skills/execute-plan/scripts/plan_acceptance.py`
  - Verify only: `skills/execute-plan/scripts/stage_jump.py` and `skills/execute-plan/scripts/plan_modules.py`
  - Modify: `skills/execute-plan/scripts/review_continuation.py`
  - Modify: `skills/execute-plan/tests/test_simplify_stage.py`
  - Modify: `skills/execute-plan/tests/test_provider_switch.py` (or `test_provider_switch_lifecycle.py`)
- **Approach:**
  - **`stage_diagnostics.py` & `execute_plan.py:select()`:**
    - Implement the recovery matrix in `determine_resume_from()`, `_normalize_resume_target()`, `resume_stage_cli()` and `prepare_stage_resume()`. Both explicit verification targets call their actual gates synchronously, never just set a resume flag. Preserve receipt evidence on a failed gate.
    - **Human waiver:** Expose a read-only `stage-status` context digest bound to run, plan/config, scope, base, impl_head, HEAD, clean state, screen and active blocker. Require `resume-stage --skip-simplify --context <digest> --note <reason> --authorized-by <human>` with distinct `--executed-by <agent>` when delegated. Require explicit human instruction; reuse `linked_run.jump_actors` validation but reject anonymous attribution. Attribution is not authentication. Recompute immediately before writing and reject concurrent run activity; allow only a pending required pass, clean unchanged checkpoint, no completed receipt and no unresolved decision, unknown state or verification failure. Reject conflicting `--from` targets. Write reason, actors and digest to `simplify` before publishing `verified`. Render sanitized attribution later in `versions()` during review.
    - Add `'simplify'` to `select()`'s allowed dirty-resume targets, add `modules.impl_verified` / `modules.simplify` / `modules.simplify_verified` to `clear_active_blocker()` `expected_stages`, and surface `impl_verified` / `simplify` status in `stage_status()`.
  - **`run_watch.py`:** Map new leaves in `_MODULE_RESUME_STAGES` and `_STAGE_COMPATIBILITY`. Put `simplify` only in `_AGENT_BLOCKER_LEAVES` for blocker matching; only diagnostic-producing driver gates belong in `_DRIVER_BLOCKER_GATED_LEAVES`. Include `impl_verified` in `_CODE_RECOVERY_LEAVES` alongside legacy `verified`, retaining recovery marker checks. Test direct agent errors without driver markers.
  - **`provider_preflight.py`:** Add `'simplify'` to `_WRITE_STAGES` and `_EXEC_STAGES`.
  - **`provider_inspect.py` & `provider_switch.py`:**
    - In `_inspect_module_stage()` validate the checkpoint and ancestry per the matrix, including commits ahead. Bind checkpoint, current HEAD, evidence and resume state in the switch token. Require simplify capabilities for remaining agent work. Never clear blockers or switch past a failed gate.
    - Seed matching evidence, `implemented`, `verification`, checkpoint, handoff, screen, outcome and authorized resume note as applicable. Clear prior-scope artifacts at module/final transitions in both inspectors before seeding.
  - **`plan_acceptance.py`:** Add `'impl-verified'`, `'impl-handoff'`, `'simplify-screen'`, `'simplify'` to `DOWNSTREAM`.
  - **`review_continuation.py`:** Carry validated handoff and simplify outcome on module review switches and continuations, including after fixes. Accept absent artifacts for legacy parents; reject partial new checkpoints. Regression-test jump's existing allowlist without extending `parent_evidence`.
- **Patterns to follow:** Existing `stage-resume`, `seed_switch()`, `_STAGE_COMPATIBILITY`, and `DOWNSTREAM` conventions in those modules.
- **Test scenarios:**
  - **Happy path — mid-simplify crash & dirty resume:** Stop in `modules.simplify` with dirty refactor edits -> `stage-status` and `inspect-run` report `first_unverified_step == "modules.simplify"` and surface the exact blocker -> `resume-stage --from simplify` preserves dirty edits -> `select()` and `implementation_route()` route straight to `'simplify'` without re-running `implement`.
  - **Waiver:** Test direct and delegated attribution, stale context, missing note/actor, absent checkpoint, blocked decision, dirty/advanced checkout and replay. Only the authorized clean case writes `skipped_by_human` then `verified`; verify journal attribution on review.
  - **Happy path — mid-simplify `switch-provider`:** Quota exhaustion inside `modules.simplify` -> `switch-context` checks `write_tools` + `shell_exec`, reports `first_unfinished_stage == "modules.simplify"`, seeds `impl-verified` + `impl-handoff` into child run -> child run skips `implement` and runs `simplify` directly -> subsequent `continue-review` after review exhaustion still works.
  - **Edge cases — `<=0.8.0` parent compatibility:** New installed `inspect-run`, `switch-provider`, `continue-review`, and `jump` operate cleanly on synthetic `0.8.0` parent runs stopped at `implement` or `verified` (absent `impl-verified`/`simplify` artifacts).
  - **Edge cases — `jump` & `plan_acceptance`:** Jumping past a module stopped in `simplify` unlinks/omits simplify artifacts; `accept-plan` rejects runs that already have `impl-verified` or `simplify` downstream artifacts.
  - **Recovery matrix:** Exercise every row with default, explicit and invalid targets. Verify partial commits resume the agent, failed checks cannot promote, amended history stops, and stale provider switches fail. Verify `continue-review` after a switched review retains both journal lines.
- **Verification:** All new lifecycle tests in `test_simplify_stage.py` and existing `test_stage_diagnostics.py`, `test_provider_switch*.py`, `test_stage_jump.py`, `test_review_continuation.py`, and `test_plan_acceptance.py` pass without regression.

### U5. Update `smoke.xsh` and documentation for dedicated `simplify` stage

- **Goal:** Teach the real-Archon smoke harness about the `simplify` node (covering both skipped generic and executed CE simplify paths) and update user-facing docs (`SKILL.md`, `references/configuration.md`, `execute-plan-setup/SKILL.md`).
- **Requirements:** R1, R2, R15, R18
- **Dependencies:** U4
- **Files:**
  - Modify: `skills/execute-plan/tests/smoke.xsh`
  - Modify: `skills/execute-plan/SKILL.md`
  - Modify: `skills/execute-plan/references/configuration.md`
  - Modify: `skills/execute-plan-setup/SKILL.md`
- **Approach:**
  - In `skills/execute-plan/tests/smoke.xsh`: supply `handoff: null` for generic implementation and a complete handoff plus a qualifying code diff for CE. Add an explicit `node == 'simplify'` branch in `agent(node)` before the `fix_code` assertion so synthetic runs exercise both the zero-token generic skip path and a CE-configured simplify pass (returning a valid structured `simplify` receipt and committing a clean refactor), asserting that `<name>-code-review.md` contains the `Simplify:` line and `Implementation skills:` provenance.
  - Update `skills/execute-plan/SKILL.md`: document the optional `simplify` stage in the per-module lifecycle, `resume-stage --from impl_verified|simplify|simplify_verified`, the context-bound human waiver procedure in U4, and mid-simplify `switch-provider` behavior.
  - Update `skills/execute-plan/references/configuration.md`: document optional `[stages].simplify`, `[simplify]` config table (`enabled`, `min_lines`, `size_cutoff`, `risk_paths`), suppression when `[stages].implement` is overridden, `simplify-screen` CLI subcommand, and the `Simplify:` review-log line.
  - Update `skills/execute-plan-setup/SKILL.md`: include optional `simplify` in the `[stages]` reference and setup verification checks without requiring it for generic repositories.
- **Patterns to follow:** Existing `agent(node)` handlers in `skills/execute-plan/tests/smoke.xsh` and section structure in `skills/execute-plan/SKILL.md`, `references/configuration.md`, and `skills/execute-plan-setup/SKILL.md`.
- **Test scenarios:**
  - **Integration — real Archon generic smoke run:** Generic repository (no simplify stage configured) executes end-to-end through `smoke.xsh`, skipping `simplify` with zero `simplify` agent invocations.
  - **Integration — real Archon CE-template smoke run:** Repository with `[stages].simplify` configured executes `implement` -> `impl_verified` -> `simplify_route` (`run`) -> `simplify` -> `simplify_verified` -> `review_code` -> `next_module`, recording `Simplify:` provenance in `<name>-code-review.md`.
- **Verification:** Both `mise run execute-plan-check` and `mise run execute-plan-smoke` pass cleanly.

---

## System-Wide Impact

- **Workflow & state machine:** Adds one optional LLM stage (`modules.simplify`) and deterministic routing/verification nodes (`impl_verified`, `reuse_impl_verified`, `simplify_route`, `simplify_skipped`, `simplify_verified`) inside `modules`. `final_review` and `review_code`/`fix_code` loops are untouched.
- **Compatibility:** Keep the module verification record and jump evidence unchanged. Exercise old parents and the new review continuation path in U4.
- **Verification cost:** Keep eager checks for fault attribution. With no retries, driver `[[verify]]` runs once on skips/no-ops and twice on applied edits, once per distinct HEAD. CE checks are additional. Measure both gate durations and cold-start cost against Plan A before wider rollout; no speedup is assumed.
- **Pinned runtime & upgrade safety:** Existing runs pinned to `<=0.8.0` keep running their frozen snapshots untouched; new linked child runs created from `<=0.8.0` parents handle absent `impl-verified` / `simplify` artifacts gracefully.

---

## Risks & Dependencies

- **Risk: Incomplete node-list updates causing silent `inspect-run` or `switch-provider` regressions.** Missing even one leaf ID in `run_watch.py` or stage name in `provider_preflight.py` can drop `human_decision_required` blockers or skip `write_tools`/`shell_exec` preflight checks. *Mitigation:* U4 enumerates every registry file explicitly and tests each seam end-to-end in `test_simplify_stage.py`.
- **Risk: Double-simplification on existing repos overriding `[stages].implement`.** Existing repos with `template = "compound-engineering"` and a custom `[stages].implement` could unexpectedly run both their custom simplify and the new `[stages].simplify`. *Mitigation:* R3 suppresses template `[stages].simplify` whenever `[stages].implement` is overridden unless `[stages].simplify` or `[simplify].enabled = true` is explicitly set.
- **Risk: `smoke.xsh` breakage from the new `prompt:` node.** `smoke.xsh` asserts `node == 'fix_code'` as its fallthrough handler. *Mitigation:* U5 updates `smoke.xsh` and runs `mise run execute-plan-smoke` as a hard exit check.
- **Risk: Strict-mode JSON schema rejection on OpenAI/Codex providers.** Any optional property omitted from `required` or missing `additionalProperties: false` fails strict structured output. *Mitigation:* All new `output_format` objects (`implement.handoff`, `simplify` receipt) follow strict-mode nullable conventions and are validated by `archon validate workflows`.
- **Dependency:** Plan A plus the entry criterion above. Require Archon `0.18.0`+ and Python `3.11+` per `mise.toml` and the CE capabilities under Receipt contracts.

---

## Sources & Research

- `skills/execute-plan/assets/.archon/workflows/execute-plan.yaml` — Current `modules` loop DAG, `trigger_rule` fan-in pattern, and strict-mode `output_format` anchors (`*stage_blocker`).
- `skills/execute-plan/scripts/execute_plan.py` (`STAGES`, `stage`, `stage_adapter`, `approve`, `select`, `implementation_route`, `workflow_stage`, `versions`, `advance`, `final_scope`, `finish`) — Core CLI and module state machine.
- `skills/execute-plan/scripts/workflow_config.py` (`ALLOWED_CONFIG_KEYS`, `loop_limits`, `build_pinned_runtime`) — Config validation and pinned runtime snapshot builder.
- `skills/execute-plan/scripts/stage_diagnostics.py` (`run_implemented`, `verify_module_commit`, `determine_resume_from`, `prepare_stage_resume`, `clear_active_blocker`, `stage_status`) — Blocker classification and resume checkpoints.
- `skills/execute-plan/scripts/run_watch.py` (`_MODULE_RESUME_STAGES`, `_STAGE_COMPATIBILITY`, `_DRIVER_BLOCKER_GATED_LEAVES`, `_AGENT_BLOCKER_LEAVES`) — `inspect-run` blocker resolution.
- `skills/execute-plan/scripts/provider_preflight.py`, `provider_inspect.py`, `provider_switch.py` — Capability preflight (`_WRITE_STAGES`, `_EXEC_STAGES`), `_inspect_module_stage()`, and `seed_switch()`.
- `skills/execute-plan/scripts/plan_acceptance.py` (`DOWNSTREAM`), `stage_jump.py`, `review_continuation.py`, `plan_modules.py`, `linked_run.py` — Cross-run invariants and journal formatting.
- `skills/execute-plan/tests/smoke.xsh` and `mise.toml` — Real-Archon smoke harness and verification commands.
- Companion Compound Engineering contracts (external reference repo `compound-engineering-plugin`): `skills/lfg/references/review-followup.md`, `skills/ce-simplify-code/SKILL.md`, `skills/ce-simplify-code/references/single-pass.md`, `skills/ce-work/references/return-to-caller.md`, `skills/ce-work/references/implementation-loop.md`, `skills/ce-code-review/references/finish-merge.md`, `skills/ce-code-review/references/finish-report.md`.

---

## Deferred / Open Questions

### From 2026-12-17 review — resolved below (original findings retained for context)

- **Blocker gates omitted on simplify resume and post-commit paths (`impl_head < HEAD`)** — Implementation Units (U3, U4) / Requirements (R12, R13) (P0, feasibility, adversarial, confidence 100)

  A blind `archon workflow resume` after a `human_decision_required`, `unknown_state`, or non-retryable `environment_unavailable` blocker in `modules.simplify` bypasses the active blocker and re-dispatches `simplify` unless `implementation_route()` calls `sd.check_blocking_before_stage()` on the `impl-verified` path. Furthermore, whenever `modules.simplify` commits a refactor (`HEAD != impl_head`) that fails `modules.simplify_verified`, exact equality `impl-verified == [scope, base, head]` fails in both `implementation_route()` and `_inspect_module_stage()`, dropping active blockers, misrouting provider switches back to `modules.implement`, and leaving resumed simplify runs with a stale `effective_base..impl_head` range; `simplify_route` must also refuse `'skip'` on dirty or post-`impl_head` checkouts.

  **Answer:** Gate both normal dispatch and direct retries. Identify the checkpoint by ancestry and scope, inspect all later edits, and prohibit screening skips on dirty or advanced checkouts (R9, recovery matrix).

- **Changing `run_implemented()` in place breaks 17 existing test suites** — Implementation Units (U3) (P1, feasibility, confidence 100)

  Unit tests across 17 files (91 call sites, including `test_provider_switch.py`, `test_stage_diagnostics.py`, `test_plan_modules.py`, and `test_execute_plan.py`) invoke `d.implemented(...)` directly without executing `simplify_route`/`simplify_skip` and immediately assert `verified`-dependent behavior. Refactoring `run_implemented()` in place to stop writing `verified` breaks `mise run execute-plan-check` unless `d.impl_verified()` / `sd.run_impl_verified()` is introduced for the workflow command while `d.implemented()` remains a backward-compatible helper and `test_stage_diagnostics.py` is explicitly updated.

  **Answer:** Use the new workflow-only gate while preserving `d.implemented()` for existing callers. Test both paths and prevent a legacy CLI shortcut from promoting a new run (U3).

- **`determine_resume_from()` auto-verifies partial or amended simplify commits** — Implementation Units (U4) (P1, feasibility, adversarial, confidence 100)

  Defaulting `determine_resume_from()` to `'modules.simplify_verified'` whenever clean commits exist ahead of `impl_head` allows a plain `resume-stage` to verify and promote an incomplete or blocked simplify commit straight to `review_code` (contradicting `stage_diagnostics.py:446-451`, which only defaults to verification on `environment_unavailable` from the verification gate itself), and misroutes amended `impl_head` checkouts (where `impl_head` is no longer an ancestor of `HEAD`) to `modules.simplify_verified`, which fails R13's ancestry check.

  **Answer:** Resume the agent for partial work. Only a bound complete receipt and a retryable verification-environment failure justify automatic gate retry. Stop on broken ancestry rather than blessing an amendment.

- **Provider switch and `continue-review` mishandle post-commit simplify state and `impl-handoff` provenance** — Implementation Units (U4) (P1, feasibility, adversarial, confidence 100)

  Checking `impl-verified == [active_scope, base_sha, head]` in `provider_inspect.py:_inspect_module_stage()` fails whenever `modules.simplify` committed ahead of `impl_head`; failing to clear `impl-verified`, `impl-handoff`, `simplify-screen`, and `simplify` alongside `verified`/`implemented`/`verification` at module transitions in `_inspect_module_stage()` and `_inspect_final_stage()` leaks prior-module artifacts into `seed_switch()`; and omitting `impl-handoff` (and `simplify` on `switch_module_review`) across `review_continuation.py` and `provider_inspect.py` drops `proceeded_and_flagged` conflicts and `Simplify:` journal provenance on continued or switched review rounds.

  **Answer:** Carry matching evidence through switches and continuations, including descendants and review fixes. Drop it at real scope transitions. Legacy parents need no new files (U4).

- **`simplify_screen.py` specifies `--numstat` for non-blank line counting and leaves mode/symlink guards underspecified** — Implementation Units (U2) (P1, feasibility, confidence 100)

  `git diff --numstat -z` reports raw line counts per file and cannot exclude blank lines required by R9/U2's substantive non-blank metric. U2 also leaves undefined how a zero-line executable-mode (`100755`) chmod-only diff avoids the `< min_lines` skip and does not guard `git cat-file blob` against `120000` symlinks or `160000` gitlinks from `--raw -z`.

  **Answer:** Use endpoint modes plus hunk payloads, not aggregate counts. Special modes and executable-bit transitions force review; never dereference symlinks or gitlinks (R10, U2).

- **Strict-mode JSON schemas, CE plugin contract floor, and empty `proof_tests` degradation are unspecified** — Requirements (R5, R13) / Implementation Units (U1, U3) / Risks & Dependencies (P1, feasibility, adversarial, confidence 100)

  OpenAI/Codex strict structured output requires exact schemas for `handoff.settled_decision_conflicts` items and `simplify.output_format` (`status` enum and nullable `mode_used` for legacy/non-CE simplifiers), `ce-work/references/return-to-caller.md` uses hyphenated `proceeded-and-flagged` while R6/R9/R17 use underscored `proceeded_and_flagged`, the required CE plugin contract floor is unstated, and splitting `simplify` into a cold-start turn severs `ce-simplify-code`'s in-session `verification_evidence` fallback when `handoff.proof_tests` is empty.

  **Answer:** Use the exact Receipt contracts above, capability-check CE, normalize routing on import and forbid test changes when the new turn lacks complete proof evidence (R5, R13).

- **`--skip-simplify` writes `skipped_by_human` without a human-authorization protocol** — Key Technical Decisions / Requirements (R15) / Implementation Units (U4) (P1, adversarial, confidence 100)

  Any recovery agent running `resume-stage --skip-simplify --note` could unilaterally waive a required simplify stage and write `status: "skipped_by_human"` into the durable Git review journal — even when the active blocker is `human_decision_required` — because `resume-stage` lacks the `--authorized-by`/`--executed-by` actor attribution (`linked_run.py:jump_actors`) and read-only binding `--context` token enforced by `plan_acceptance.py` and `stage_jump.py`.

  **Answer:** Require prior human instruction, named actors, reason and a fresh context digest. Reject unresolved decisions and stale state; make attribution visible in Git. A note alone cannot authorize a skip (U4).

- **Contradictory and incomplete `--from verified` / `--skip-simplify` state matrix and missing synchronous verification spec** — Implementation Units (U4) / Key Technical Decisions (P1, coherence, feasibility, confidence 100)

  U4 allows `--from verified --skip-simplify --note` when `impl-verified` is absent even though `--skip-simplify` requires `HEAD == impl_head` (which requires `impl-verified` to exist), leaves `--from verified` without `--skip-simplify` unspecified when `impl-verified` exists at `HEAD == impl_head`, omits rejecting `--from implement` once `impl-verified` exists, and does not state that `--from impl_verified` and `--from simplify_verified` must run `[[verify]]` synchronously inside `resume-stage` (mirroring `verify_existing_module_commit()`).

  **Answer:** Use the recovery matrix as the single source of truth. No checkpoint means no waiver. Explicit gate retries verify synchronously; a checkpoint at HEAD resumes screening, not automatic approval.

- **Two-phase verification doubles `[[verify]]` cost on every simplified module** — Key Technical Decisions / System-Wide Impact (P1, adversarial, confidence 75)

  On every module where `simplify` actually makes edits (`changed == true`), the plan executes driver `[[verify]]` twice (`impl_verified` and `simplify_verified`, totaling four test passes alongside `ce-work` and `ce-simplify-code` Step 4) plus a cold-start LLM turn. Repositories with multi-minute `[[verify]]` suites will see wall-clock regressions compared to 0.8.0 and Plan A, warranting an explicit decision between eager pre-simplify `[[verify]]` for fault attribution vs. a single post-simplify verification gate.

  **Answer:** Keep eager verification to distinguish implementation failures from simplification regressions. Accept a second driver run only for changed HEAD and measure the cost before rollout.

- **No empirical baseline yet justifies an 11-module rewrite over validating Plan A first** — Problem Frame (P1, adversarial, confidence 75)

  Committing a 6-node workflow DAG split, 4 new artifacts across 11 coupled driver modules, and a new `[simplify]` config table frozen in committed `.execute-plan/config.toml` files carries high reversal cost before companion Plan A has shipped or established observed failure rates for context exhaustion or mid-simplify quota stops; Problem #1 also overstates Plan A's skip cost since in-turn skipping adds no extra LLM turn.

  **Answer:** Ship and observe Plan A first. U1 is conditional on reproducible evidence that a smaller change cannot address the problem. A Plan A skip already costs no additional agent turn.

- **`run_watch.py` incorrectly lists `'simplify'` in `_DRIVER_BLOCKER_GATED_LEAVES`** — Implementation Units (U4) (P2, feasibility, confidence 100)

  In `run_watch.py:394-405`, `_DRIVER_BLOCKER_GATED_LEAVES` is checked before `_AGENT_BLOCKER_LEAVES` and requires `diagnostics=` or `execute-plan-stage-blocker.json` in `node_error`. Putting `'simplify'` in `_DRIVER_BLOCKER_GATED_LEAVES` causes `stage_blocker_applies()` to return `False` whenever the `modules.simplify` LLM node fails directly, silently dropping blockers from `inspect-run` and `provider_preflight.diagnose_stop()`.

  **Answer:** Classify the prompt as an agent leaf only. Keep marker-based checks for actual driver gates and test the direct-error path (U4).

- **Unrequested `plan_modules.py` changes risk breaking `review_continuation.py` parity** — Implementation Units (U3) / Scope Boundaries (P2, scope-guardian, confidence 100)

  No requirement asks to alter `<name>-plan-modules.md`, because R17 and Key Technical Decisions already place durable `Simplify:` provenance in `<name>-code-review.md` via `execute_plan.py:versions()`. Modifying `plan_modules.py` risks regressing `review_continuation.py`'s strict equality check on `verification_record()` and `<=0.8.0` parent compatibility.

  **Answer:** Keep `plan_modules.py` unchanged. Write durable simplify and conflict lines through `versions()` and test continuation parity (R17).

- **Unnecessary `stage_jump.py` production edits expand `parent_evidence` without a consumer** — Implementation Units (U4) (P3, scope-guardian, confidence 75)

  No requirement, downstream gate, or test consumes `impl_verified` in `parent_evidence`, and `stage_jump.py:seed_jump()` already writes only an explicit allowlist (`partition`, `completed`, `skipped`, `modules-state`, `jump`), so skipped-module simplify artifacts are excluded without changing `stage_jump.py` production code.

  **Answer:** Keep `stage_jump.py` and `parent_evidence` unchanged. Test that the existing allowlist excludes all new module-local artifacts (U4).
