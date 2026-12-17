---
title: "feat: Harden Compound Engineering simplify guardrails in execute-plan template"
type: feat
date: 2026-12-17
---

# feat: Harden Compound Engineering simplify guardrails in execute-plan template

## Summary

Harden `execute-plan`'s built-in Compound Engineering template so post-implementation simplification prunes non-code, small non-risk, and already-simplified diffs, scales review depth with `size-cutoff:30`, protects proof tests and `session-settled:` technical decisions, respects protected paths and clean-commit rules, avoids redundant test reruns on no-op passes, handles settled-decision conflicts across `implement` and `code_review`, and records truthful skill and audit telemetry without changing `.execute-plan/config.toml` or workflow schemas.

---

## Problem Frame

When a repository configures `template = "compound-engineering"`, `skills/execute-plan/templates/compound-engineering.toml` unconditionally instructs the `implement` agent to load and run `ce-simplify-code` across the full `base..HEAD` module diff, rerun tests, commit, and always report `ce-simplify-code` in `skills`. This causes five concrete operational issues:

1. **Redundant invocation.** Non-code diffs still enter the skill before its preflight stops them. Tiny code changes and already-covered ranges can reach reviewers unnecessarily.
2. **Unbounded simplification fan-out.** Without `size-cutoff:30`, code diffs that pass preflight can dispatch the full reviewer team instead of switching to its combined single-pass reviewer on smaller production-code diffs.
3. **Accidental reversal of settled designs or weak test protection.** The template does not pass the plan as a read-only `session-settled:` structure-pin reference, does not pin `proof-test:<path>` extraction to `ce-work`'s structured `verification_evidence`, and does not restate `allowed_scope.protected_paths` for the simplification pass.
4. **Review-fix deadlock on settled-decision conflicts.** `ce-work` emits `settled_decision_conflicts` and `ce-code-review` emits `settled_conflict`-stamped findings, while `execute-plan` enforces a strict zero-finding gate where findings and actual edits must agree. Placing preference-only or invalidating `settled_conflict` items into `code_review.findings` either coerces `fix_code` into reversing a settled decision or stalls the review loop.
5. **Misleading telemetry and redundant test runs.** The outer pass can skip even after Phase 2 used the skill. A blanket outer test rerun also duplicates checks already covered by the skill's Step 4.

This plan solves all five issues strictly at the template, documentation, and contract-test layer so it can ship immediately with zero schema migration and zero pinned-runtime breakage. Moving pre-screening and crash recovery into a separate workflow stage is intentionally handled in a companion follow-up plan (`docs/dev/plans/2026-12-17-002-feat-dedicated-optional-simplify-stage-plan.md`).

---

## Requirements

**Simplification Cost Pruning and Deduplication**

- R1. On every attempt require a fresh complete `ce-work` receipt and `standalone_shipping_skipped: true`. Handle R9 first. Inspect staged, unstaged and untracked changes; verify and commit only attributable, in-scope implementation leftovers separately. Stop on ambiguity, protected edits, failed checks, or remaining dirt. Require a nonempty committed module diff descended from `base`. Use `simplified_through` only for a verified commit on `base <= SHA <= HEAD`; otherwise use `base`. Never count uncommitted changes as covered.
- R2. Skip `ce-simplify-code` cleanly when `simplified_through` equals `HEAD` on a clean tree, when the effective range contains no executable code (only prose, Markdown/skills/prompts, docs, plans, data, config, generated/vendored files, or lockfiles), or when the effective range has fewer than 10 substantive non-blank executable code lines (counting tests as code) and touches no enumerated risk surface.
- R3. Treat unknown file extensions and executable scripts conservatively as code, and disable the sub-10-line skip whenever the effective range touches a named risk surface (auth/authz, secrets/crypto, payments/billing, persistence/migrations/schemas, concurrency/locking, external/public contracts, security/trust boundaries, or workflow/config/hook gates).
- R4. When `ce-simplify-code` runs, pass `mode:pipeline` and `size-cutoff:30` unchanged so `ce-simplify-code` selects single-pass vs. full-team review using its own non-test production-code line metric.

**Design, Proof-Test, and Boundary Protection**

- R5. Extract `proof-test:<path>` tokens specifically from `ce-work`'s `verification_evidence` (tests added or changed, characterization tests, and existing tests relied on unchanged, excluding merely inspected files); when `verification_evidence` is incomplete, rely on `ce-simplify-code`'s fail-safe rule to leave added or changed tests untouched.
- R6. Pass the resolved plan document path as a read-only structure-pin context (never as modification scope) with an explicit constraint to preserve `session-settled:` Key Technical Decisions and Key Decisions, including deliberate duplication or separation.
- R7. Enforce `allowed_scope.protected_paths` and module boundaries during simplification so `ce-simplify-code` never edits the plan, materialized module plan, review logs, configuration, or out-of-scope modules, and never copies its Step 5 summary into commit messages.
- R8. Keep the skill's own Step 4 and the driver's `modules.verified` intact. On success with no edits, add no outer tests or commit. For edits, reuse passing checks covering the final edits, run any missing relevant checks and commit separately without the Step 5 summary. Stop on failed checks or an unclean return.

**Settled-Decision Conflict Handling**

- R9. In `implement`, return `status: "blocked"` and `blocker.category: "human_decision_required"` with the decision, evidence and concrete question for any blocker. For each `proceeded-and-flagged` entry append one sanitized line to `verification`: `Settled conflict: proceeded-and-flagged | <decision> | <evidence>`. Flatten newlines and escape field separators.
- R10. In module and final `code_review`, discard preferences, retain defects fixable within the decision in `findings` with the constraint explicit, route defects requiring reversal to `decisions`, and put informational notes in `summary`. Never demote an actionable defect to advice.
- R11. The orchestrator alone reads settled decisions from the approved committed plan blob. Keep `plan:` omitted when `review_plan` is null and limit completeness to the active module. Never include settlement annotations or overrides in intent summaries or reviewer prompts, including external peers. Apply R10 to returned candidates at every depth (`lite`, `focused`, full), even without Stage 5. Preserve existing coverage and blocker gates.

**Truthful Telemetry, Resume Guidance, and Contract Verification**

- R12. List `compound-engineering <version> (ce-simplify-code)` once per actual installation used during this attempt, including Phase 2 execution evidenced by `ce-work` even when R2 skips the outer pass. Validate coverage separately from invocation. Omit it only if never used; a required but unavailable outer pass blocks with `environment_unavailable`.
- R13. Append one `Simplify:` line to `verification` for the outer pass: effective range plus skip reason and line count, or observed mode (`single-pass`, `full-team`, or `preflight`), changed flag and commit SHA (`none` on no-op). Record Phase 2 use separately on that line.
- R14. On resume, inspect existing commits and always invoke `ce-work mode:return-to-caller` on the resolved module plan. Have it verify completed units and finish missing work without duplicating commits. Never infer completion, proof tests or shipping status from Git alone.
- R15. Preserve full `.execute-plan/config.toml` and workflow YAML schema compatibility and cover the new template contracts with automated unit tests under `mise run execute-plan-check`.

---

## High-Level Technical Design

The flow below shows the decision gates inside the Compound Engineering `implement` stage and how settled-decision conflicts route cleanly across `implement` and `code_review` without altering driver schemas.

```mermaid
flowchart TB
  A["Always obtain fresh ce-work receipt, including on resume"] --> B{"Blocking settled conflict?"}
  B -->|yes| B1["Return status: blocked (human_decision_required)"]
  B -->|no| P{"Complete, unpublished, clean, valid module commits?"}
  P -->|no| Q["Finish and verify attributable implementation work first or stop"]
  P -->|yes| C["Validate simplified_through ancestry or use base"]
  Q -->|ready| P
  C --> D{"effective_base == HEAD (clean tree)?"}
  D -->|yes| S1["Skip simplify: already_simplified"]
  D -->|no| E{"Executable code in effective_base..HEAD?"}
  E -->|no| S2["Skip simplify: non_code_diff"]
  E -->|yes| F{"total_code_lines < 10 AND no risk surface?"}
  F -->|yes| S3["Skip simplify: below_threshold"]
  F -->|no| G["Load ce-simplify-code (blocker if unavailable)"]
  G --> H["Run mode:pipeline size-cutoff:30 + proof-test:<path> + read-only plan structure-pin + protected_paths"]
  H --> I{"Any edits made?"}
  I -->|no| J["No-op: no additional outer tests or commit"]
  I -->|yes| K["Check Step 4 coverage, fill gaps and commit separately"]
  S1 --> L["Report actual skill use including Phase 2; append outer Simplify audit"]
  S2 --> L
  S3 --> L
  J --> M["Include ce-simplify-code in skills; append Simplify audit line to verification"]
  K --> M
```

**Settled-decision conflict routing matrix:**

| Source Stage | Conflict Class | Destination Field | Downstream Effect |
| --- | --- | --- | --- |
| `implement` (`ce-work`) | Blocker conflict on `session-settled:` decision | `status: "blocked"`, `blocker.category: "human_decision_required"` | Stops cleanly; `inspect-run` surfaces exact questions to human |
| `implement` (`ce-work`) | `proceeded-and-flagged` | `Settled conflict:` line per R9 | First-pass verification only; see audit limitation below |
| `code_review` | Defect fixable within decision | `findings` | Fix the bug without reversing the decision |
| `code_review` (`ce-code-review`) | Preference-only `settled_conflict` | Discarded (not in `findings`) | Never triggers `fix_code` or review-fix oscillation |
| `code_review` (`ce-code-review`) | Invalidating defect against `session-settled:` decision | `decisions` (not `findings`) | Stops `code_receipt` for human decision via `supply-review` recovery |
| `code_review` (`ce-code-review`) | Informational / advisory note | `summary` | Persisted verbatim in `<name>-code-review.md` |

---

## Key Technical Decisions

- **Template-only delivery with fixed thresholds (`10` lines skip, `size-cutoff:30`):** Keeps `.execute-plan/config.toml` (`ALLOWED_CONFIG_KEYS`), `STAGES`, and `execute-plan.yaml` completely unchanged so existing configs, tests, and pinned runs need zero migration. Configurable thresholds belong to the dedicated-stage architecture in Plan B.
- **Separate line-count metrics for skipping vs. `size-cutoff`:** The sub-10-line skip gate counts nonblank added and deleted code lines *including tests* (so a 50-line test-only module is not misclassified as non-code or tiny), while `size-cutoff:30` delegates to `ce-simplify-code`'s own non-test production-code count (`single-pass.md`) so test-only modules naturally run in single-pass mode.
- **Explicit risk-surface list inside the template:** Enumerating concrete risk surfaces (auth/authz, secrets/crypto, payments/billing, persistence/migrations/schemas, concurrency/locking, external/public contracts, security/trust boundaries, workflow/config/hook gates) avoids model-to-model variance on `<10`-line skips.
- **Separate invocation from coverage:** Phase 2 use belongs in `skills` even if its coverage SHA is unusable. The outer pass outcome belongs in `verification`; neither field substitutes for the other.
- **Read-only settled-decision reference for multi-module `code_review`:** Keeping `plan:` omitted when `review_plan` is `null` preserves module-only completeness boundaries, while pointing the orchestrator at the committed canonical plan blob solely for `session-settled:` KTD triage closes the multi-module blind spot without introducing whole-plan omission noise.
- **Explicit documentation of the round-1 `verification` overwrite limitation:** Because `execute_plan.py:finish()` overwrites `execute-plan-verification.json` with `fix_code` evidence on the first review fix, Plan A documents this known limitation rather than encoding non-skill tags into `skills`. Durable journal persistence across fix rounds is handled by Plan B.

---

## Scope Boundaries

**In Scope**

- Updating `[stages].implement` and `[stages].code_review` in `skills/execute-plan/templates/compound-engineering.toml`.
- Updating operator and template documentation in `skills/execute-plan/references/configuration.md` and `skills/execute-plan/SKILL.md` (including human override guidance for invalidating `settled_conflict` recovery).
- Adding automated template-contract tests in `skills/execute-plan/tests/test_ce_simplify_contract.py` and verifying compatibility with existing unit tests and Archon workflow validation.

**Out of Scope**

- Any changes to `compound-engineering-plugin` skills (`ce-work`, `ce-simplify-code`, `ce-code-review`, `lfg`).
- Any schema changes to `.execute-plan/config.toml` (`ALLOWED_CONFIG_KEYS`, `STAGES`) or `skills/execute-plan/assets/.archon/workflows/execute-plan.yaml`.
- Adding automatic `ce-simplify-code` runs inside code-review `fix` loops.
- Modifying in-flight pinned runtimes (`<=0.8.0`).

### Deferred to Follow-Up Work

- Extracting `simplify` into an optional dedicated workflow stage with deterministic Python pre-screening (zero-token skips), `impl-verified` -> `verified` two-phase commits, `resume-stage --from simplify`, mid-simplify `switch-provider`, and durable `Simplify:` journal lines across fix rounds — covered in `docs/dev/plans/2026-12-17-002-feat-dedicated-optional-simplify-stage-plan.md`.

---

## Implementation Units

### U1. Harden Compound Engineering `implement` stage template

- **Goal:** Update `[stages].implement` in the built-in Compound Engineering template with cost pruning, `size-cutoff:30`, `simplified_through` deduplication, `verification_evidence` proof-test extraction, `session-settled:` structure pins, protected-path guards, no-op fast path, `settled_decision_conflicts` routing, resume awareness, and truthful `skills` / `verification` telemetry.
- **Requirements:** R1, R2, R3, R4, R5, R6, R7, R8, R9, R12, R13, R14, R15
- **Dependencies:** None
- **Files:**
  - Modify: `skills/execute-plan/templates/compound-engineering.toml`
  - Test: `skills/execute-plan/tests/test_ce_simplify_contract.py` (created in U3)
- **Approach:**
  - Preserve all existing `ce-work` invocation invariants required by `test_implement_context.py` (`mode:return-to-caller`, resolved module-scoped plan path, never bare task description, never full un-scoped plan path for multi-module plans, never bypassing checks, `not_published` from `standalone_shipping_skipped`).
  - Keep prose compact and unambiguous under whitespace collapse (`execute_plan.py:stage()` collapses newlines via `' '.join(texts[name].split())`).
  - Follow R14 → R9 → R1 before screening. Return immediately on blocked, failed or incomplete work. Apply R2–R3 only to the clean committed range. When required, invoke the skill on that explicit range with R4–R7 constraints. Check the result under R8 before reporting R12–R13. Do not infer a review mode from line count.
- **Patterns to follow:** Existing `[stages].implement` structure and whitespace-collapsed TOML string continuation style in `skills/execute-plan/templates/compound-engineering.toml`.
- **Test scenarios:**
  - Covered by U3 contract tests against `d.stage('implement')` and `d.workflow_stage('implement')`.
- **Verification:** `execute_plan.py stage implement` under `template = "compound-engineering"` renders a single coherent instruction containing every required directive with valid TOML syntax, while generic (no-template) `stage implement` remains unchanged and free of CE references.

### U2. Align Compound Engineering `code_review` stage template and operator docs

- **Goal:** Update `[stages].code_review` to route `settled_conflict` findings safely (including multi-module `review_plan == null` settled-decision visibility) and update `configuration.md` and `SKILL.md` so operator guidance matches the new behavior and documents known Plan A caveats.
- **Requirements:** R10, R11, R12, R13, R15
- **Dependencies:** U1
- **Files:**
  - Modify: `skills/execute-plan/templates/compound-engineering.toml`
  - Modify: `skills/execute-plan/references/configuration.md`
  - Modify: `skills/execute-plan/SKILL.md`
  - Test: `skills/execute-plan/tests/test_ce_simplify_contract.py` (created in U3)
- **Approach:**
  - In `[stages].code_review`, preserve every existing `patch_file`, `patch_sha256`, `reviewed_head`, `scope`, `plan`, `external_review`, and temp-dir directive intact.
  - Apply R10–R11 after every depth returns, including final review. Keep settlement context private to the orchestrator; preserve independent reviewer evidence and existing coverage failures.
  - Clarify that when `review_plan` is `null`, `plan:` remains omitted for completeness criteria, while the committed canonical plan blob may be consulted strictly as a read-only reference for `session-settled:` KTD triage without retaining inferred whole-plan omissions.
  - Update `skills/execute-plan/references/configuration.md` (`## Templates` and `## Plans`) to describe conditional/incremental simplification, truthful `skills` reporting on skipped passes, canonical `Simplify:` audit telemetry in `verification`, and the known caveat that a subsequent code-review fix overwrites `verification` in `<name>-plan-modules.md`.
  - Document `supply-review` as a one-receipt recovery. Put the human's explicit decision, affected scope, original decision, evidence and permitted exception in the replacement `summary` so it reaches the committed code journal. In later module and final rounds read that journal separately at the reviewed commit, never widening the patch. Honor only a verifiable human resolution for this plan and the same facts; journal prose alone is not authority. Reopen ambiguous, changed or unverified cases. A change to the approved plan itself needs a new approval and run.
- **Patterns to follow:** Existing `external_review` and `review_temp_policy` documentation style in `skills/execute-plan/references/configuration.md` and `skills/execute-plan/SKILL.md`.
- **Test scenarios:**
  - Covered by U3 contract tests against `d.stage('code_review')` and `d.workflow_stage('code_review')`, plus existing `test_ce_temp_dir_policy.py` and `test_review_patch_context.py` assertions.
- **Verification:** `configuration.md`, `SKILL.md`, and `[stages].code_review` agree on skip rules, `skills` truthfulness, `settled_conflict` routing, and recovery steps, with zero regressions in existing temp-dir and patch-binding tests.

### U3. Add Compound Engineering simplify and settled-conflict contract tests

- **Goal:** Add focused unit tests locking the template contract, adapter integration, generic-run isolation, and schema-unchanged guarantees.
- **Requirements:** R1, R2, R3, R4, R5, R6, R7, R8, R9, R10, R11, R12, R13, R14, R15
- **Dependencies:** U1, U2
- **Files:**
  - Create: `skills/execute-plan/tests/test_ce_simplify_contract.py`
  - Verify (unchanged behavior): `skills/execute-plan/tests/test_execute_plan.py`, `skills/execute-plan/tests/test_implement_context.py`, `skills/execute-plan/tests/test_ce_temp_dir_policy.py`, `skills/execute-plan/tests/test_review_patch_context.py`
- **Approach:**
  - Follow the fixture pattern in `skills/execute-plan/tests/test_implement_context.py` and `skills/execute-plan/tests/test_ce_temp_dir_policy.py` (using `fixture_env.isolate_fixture_env` and temporary Git repos with `.execute-plan/config.toml`).
  - Keep assertions anchored to semantic contract tokens and behavioral invariants rather than brittle whole-paragraph string equality so future wording edits do not cause spurious breakage.
- **Test scenarios:**
  - **Happy path — `implement` template contract:** Under `template = "compound-engineering"`, `stage('implement')` and `workflow_stage('implement')` include `mode:return-to-caller`, `ce-simplify-code`, `mode:pipeline`, `size-cutoff:30`, `simplified_through`, `verification_evidence`, `proof-test:`, `session-settled:`, `allowed_scope.protected_paths`, `settled_decision_conflicts`, the `<10`-line + non-code skip criteria, explicit risk surfaces, no-op test/commit skip, conditional `skills` reporting, canonical `Simplify:` audit line in `verification`, and resume inspection guidance.
  - **Review contract:** Preserve patch binding, external coverage and temp-dir rules. Assert four R10 outcomes, private post-triage at all depths, omitted `plan:` for null, and separate journal lookup for module/final review. Walk through matching, stale and unverified exceptions; a summary alone must not grant approval.
  - **Receipt contract:** Assert fresh resume invocation, dirty-tree stop before screening, separate implementation commit, Phase 2 plus outer skip vs never loaded, exact R9 prefix, and Step 4 reuse vs missing checks. Template tests prove directives, not model behavior; inspect a sample transcript before rollout.
  - **Edge case — multi-module adapter integration:** In a multi-module repo using `template = "compound-engineering"`, `workflow_stage('implement')` appends the materialized `execute-plan-module-plan.md` adapter note alongside the hardened simplify instructions without breaking existing `ce-work` guardrails.
  - **Edge case — generic and custom-override isolation:** A repository with no template has zero `ce-simplify-code`, `size-cutoff:30`, or `settled_conflict` text in `stage('implement')` and `stage('code_review')`; a repository overriding `[stages].implement` replaces the template's simplify directives cleanly and disables the `ce-work` adapter.
  - **Error path — schema invariance:** `ALLOWED_CONFIG_KEYS` and `STAGES` remain unchanged; unknown `[stages]` keys (such as `[stages].simplify`) and unknown top-level keys (such as `[simplify]`) continue to fail validation cleanly in Plan A.
  - **Integration — full suite & Archon validation:** The full `execute-plan` test suite and Archon workflow validation pass with zero regressions.
- **Patterns to follow:** `skills/execute-plan/tests/test_ce_temp_dir_policy.py` and `skills/execute-plan/tests/test_implement_context.py` (using `fixture_env.isolate_fixture_env`).
- **Verification:** All unit tests in `skills/execute-plan/tests/` pass and `archon validate workflows execute-plan` succeeds with zero warnings or regressions.

---

## System-Wide Impact

- **Interaction graph:** Touches only the rendered prompt instructions returned by `execute_plan.py:stage()` and `workflow_stage()` for repositories using `template = "compound-engineering"`. No driver state transitions, artifact filenames, or Archon workflow nodes change.
- **Backward compatibility:** No-template runs stay unchanged. A custom `implement` replaces only that method; inherited `code_review` still gains R10–R11. Frozen runtimes remain unchanged.
- **Auditability trade-off:** Because `execute_plan.py:finish()` overwrites `execute-plan-verification.json` with `fix_code` evidence whenever a module requires review fixes, the `Simplify: ...` line and any `proceeded-and-flagged` conflicts in `implement.verification` survive into `<name>-plan-modules.md` on first-pass clean modules, and remain in Archon run logs (though not in `<name>-plan-modules.md`) after a fix round. This is documented explicitly in `configuration.md` and addressed by Plan B if its entry criterion is met.

---

## Risks & Dependencies

- **Risk: Prompt-only pre-screening variance across models.** Without Python pre-screening, different models may count substantive lines or evaluate risk surfaces slightly differently, and skipping still happens inside an LLM turn. *Mitigation:* Enumerate concrete code vs. non-code categories and risk surfaces in the template, keep unknowns conservative (treat as code), and plan deterministic driver-side pre-screening in Plan B.
- **Risk: repeated stops.** Recovery files are transient and the patch excludes journals. U2 requires a separate committed history check and renewed confirmation when the original authorization cannot be verified. Plan A does not add durable authorization state.
- **Risk: Local Archon CLI protocol mismatch during validation.** If the host's `~/.archon/config.yaml` references a newer plugin protocol than `mise.toml`'s pinned Archon `0.18.0`, running `archon validate` against the default `ARCHON_HOME` can fail on host config. *Mitigation:* Run validation with an isolated temporary `ARCHON_HOME` when testing locally if host config conflicts.
- **Dependency:** Assumes the installed Compound Engineering plugin provides `ce-work` (`mode:return-to-caller` with `verification_evidence`, `simplified_through`, `settled_decision_conflicts`), `ce-simplify-code` (`mode:pipeline`, `size-cutoff:<N>`, `proof-test:<path>`, structure-pin support), and `ce-code-review` (`settled_conflict` support).

---

## Sources & Research

- `skills/execute-plan/templates/compound-engineering.toml` — Current `[stages].implement` and `[stages].code_review` definitions.
- `skills/execute-plan/scripts/execute_plan.py` (`STAGES`, `stage`, `stage_adapter`, `workflow_stage`, `used`, `finish`, `validate_report`) — Stage layering, whitespace collapse, skill telemetry, and zero-finding gate invariants.
- `skills/execute-plan/scripts/implement_context.py` (`build_module_context`, `render_module_plan`, `adapt_implement`) — Unified module context, `review_plan: None` on multi-module plans, and materialized module plan generation.
- `skills/execute-plan/scripts/stage_diagnostics.py` (`run_implemented`, `verify_module_commit`) — Receipt validation and `verification` persistence.
- `skills/execute-plan/references/configuration.md` and `skills/execute-plan/SKILL.md` — Template and recovery documentation contracts.
- Companion Compound Engineering contracts (external reference repo `compound-engineering-plugin`): `skills/lfg/references/review-followup.md`, `skills/ce-simplify-code/SKILL.md`, `skills/ce-simplify-code/references/single-pass.md`, `skills/ce-work/references/return-to-caller.md`, `skills/ce-work/references/implementation-loop.md`, `skills/ce-code-review/references/finish-merge.md`, `skills/ce-code-review/references/finish-report.md`.

---

## Deferred / Open Questions

### From 2026-12-17 review — resolved below (original findings retained for context)

- **Human `settled_conflict` overrides vanish before subsequent review rounds** — Implementation Units (U2) / Risks & Dependencies (P1, feasibility, adversarial, confidence 100)

  Subsequent `code_review` rounds (and `final_review`) will re-flag an overridden `session-settled:` decision against the immutable committed plan blob, trapping operators in repeated stops despite following the documented `supply-review` recovery procedure. In `skills/execute-plan/scripts/review_commits.py`, `committed_code_result()` unlinks `execute-plan-replacement.json` and `execute-plan-recovery.json` as soon as the round commits, `review_pathspec()` excludes `<name>-code-review.md` from `execute-plan-review.diff`, and neither `execute-plan.yaml` nor `[stages].code_review` instructs later review rounds to read prior human overrides from `<name>-code-review.md`.

  **Answer:** Use the committed replacement summary as a pointer to the scoped human resolution, not as a blanket waiver. U2 requires a separate history lookup in later rounds and final review; reconfirm if authority or scope cannot be established.

- **R11 leaks settlement context to reviewers and misses omitted-plan / `lite`/`focused` paths** — Requirements (R11) / Implementation Units (U2) (P1, feasibility, adversarial, confidence 100)

  Following R11 literally exposes `session-settled:` annotations to dispatched reviewers, violating `ce-code-review/references/intent-and-plan.md` (Stage 2b), which restricts settlement annotations to the orchestrator and forbids exposing them in the Stage 2 intent summary or any reviewer prompt. In addition, omitting `plan:` on multi-module branches leaves `ce-code-review` without plan-discovered settled decisions, and its `lite`/`focused` depth paths skip Stage 5 merge triage entirely, requiring orchestrator-level post-review triage across all depth paths.

  **Answer:** Keep the decision list private. The orchestrator performs R10 after every review, even with no `plan:` or no merge stage. Reviewers receive only ordinary scope and acceptance criteria.

- **`simplified_through` skips omit `ce-simplify-code` despite Phase 2 execution** — High-Level Technical Design / Requirements (R12) (P1, adversarial, confidence 100)

  `Implementation skills:` provenance in `<name>-code-review.md` will falsely report that `ce-simplify-code` did not run whenever `ce-work` already ran it at a phase boundary. In `ce-work/references/implementation-loop.md`, `simplified_through` is populated exclusively when `ce-simplify-code` was actually loaded and invoked during Phase 2, so omitting `ce-simplify-code` from `implement.skills` on `already_simplified` or post-`simplified_through` skips violates both R12 and `execute-plan.yaml`'s rule to list every loaded skill.

  **Answer:** Report actual use once, including the Phase 2 pass. An outer `already_simplified` skip describes coverage, not the absence of a skill invocation (R12–R13).

- **Dirty working tree after `ce-work` breaks simplify range evaluation** — Requirements (R1, R2, R8) / High-Level Technical Design (P1, feasibility, confidence 100)

  If `ce-work` returns complete with remaining uncommitted edits (permitted by `ce-work/references/return-to-caller.md`), evaluating `effective_base..HEAD` silently ignores those uncommitted changes; when `effective_base == HEAD`, the flowchart skips straight to `non_code_diff` and leaves a dirty tree that fails `verify_module_commit()`. Even when `effective_base != HEAD`, leftover `ce-work` edits either fail `modules.verified` on a no-op simplify pass (since R8 skips committing) or get mixed into the dedicated simplify commit.

  **Answer:** Establish a clean implementation commit first. Verify and commit only attributable leftovers, otherwise stop. Recompute the range after that commit so it cannot be hidden by the previous SHA (R1).

- **Resumed `implement` shortcut conflicts with `ce-work` receipt invariants** — Requirements (R14) / Implementation Units (U1) (P1, adversarial, feasibility, confidence 100)

  Skipping `ce-work` on a resumed `implement` turn with commits ahead of `base` removes the `ce-work` receipt that U1 relies on for `status`, `not_published` (`standalone_shipping_skipped`), `verification_evidence` proof tests, `simplified_through`, and `settled_decision_conflicts`, and risks simplifying incomplete units without re-checking the Verification Contract. Tradeoff to settle: either always invoke `ce-work` (`mode:return-to-caller`) so its built-in idempotency check verifies existing commits and rebuilds a valid receipt without reimplementing, or define an explicit fallback receipt rule when skipping `ce-work`.

  **Answer:** Always re-enter `ce-work` in return-to-caller mode. Its fresh receipt, not a commit count, establishes completion and verification on resume (R14).

- **R8 overlooks `ce-simplify-code` Step 4 unconditional verification runs** — Requirements (R8) / Problem Frame (P2, adversarial, confidence 75)

  Because `ce-simplify-code/SKILL.md` Step 4 unconditionally runs project-wide typecheck, lint, and blast-radius tests without a zero-edit bypass (and changing `ce-simplify-code` is out of scope), skipping only the outer rerun does not stop Step 4 on no-op passes, while R8's post-simplify rerun on edit passes duplicates Step 4 before `modules.verified` runs `[[verify]]` again.

  **Answer:** Remove only redundant outer checks. Step 4 and driver verification remain mandatory where applicable; fill gaps if the final edits lack evidence (R8).

- **R10 omits routing for fixable defects within settled decisions** — Requirements (R10) / High-Level Technical Design (P2, adversarial, confidence 75)

  When `code_review` uncovers a real bug inside a `session-settled:` subsystem that can be fixed without reversing the settled KTD, R10 and the routing matrix offer only discard, `decisions`, or `summary` — risking either unnecessary human-decision stops or burying a real bug in `summary`, whereas `ce-code-review/references/finish-merge.md` retains fixable in-settlement defects as normal actionable findings while preserving the settled decision.

  **Answer:** Keep fixable bugs in `findings` and name the settled constraint the fix must preserve. Only a necessary reversal requires a decision (R10).

- **Canonical verification prefix for `proceeded-and-flagged` conflicts is unspecified** — Requirements (R9) / Implementation Units (U1, U3) (P2, coherence, feasibility, confidence 75)

  Implementers writing `[stages].implement` (U1), operator documentation (U2), and contract tests (U3) will disagree on how `proceeded-and-flagged` conflicts are formatted because R9 requires a canonical prefix without naming the literal string (unlike `Simplify:` in R13), and `proceeded_and_flagged` drifts from `ce-work/references/return-to-caller.md`'s hyphenated `proceeded-and-flagged` spelling.

  **Answer:** Use the upstream `proceeded-and-flagged` spelling and one `Settled conflict: proceeded-and-flagged | <decision> | <evidence>` line per entry (R9).
