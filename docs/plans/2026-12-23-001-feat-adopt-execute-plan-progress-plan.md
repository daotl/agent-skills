---
title: Adopt verified progress from earlier execute-plan runs
date: 2026-12-23
type: feat
status: active
product_contract_source: ce-plan-bootstrap
---

# Adopt verified progress from earlier execute-plan runs

## Goal Capsule

**Objective:** Continue a committed plan after a runtime or route change without paying again for work that can still be proved.
**Outcome:** An operator can preview a prefix from one or more stopped runs and start one new run at the first checkpoint it still needs to earn.
**Constraints:** The preview is read-only, prior runs stay untouched, and stale, missing, or incomplete evidence cannot become a pass.

## Problem Frame

Existing recovery commands work inside the pinned lineage: jump skips only to new implementation or final review, provider switching stays at the same checkpoint, and review continuation only extends an exhausted round budget. The linked example needs plan acceptance from `35a36629`, partition and skipped U1/U5 from `e3b670b0`, and U2 verification/review of the later `cc6bc249` changes using U2's original base `0754d395`. `e3b670b0` retained the review patch and failed receipt from `5c71f204`; that receipt is not clean evidence for the new tree.

## Product Contract

- R1. Read versioned source ledgers from 0.6.0–0.10.0 without running their drivers. Expose ordered provenance and evidence with adoptable, stale (with re-earn stage), or rejected decisions. Invalid sources fail closed.
- R2. Select a boundary explicitly, or the furthest valid compatible prefix by default. Combine sources only when predecessor interfaces match. Use an original module base for existing code. Already-landed changes after that evidence are imported, not verified.
- R3. Bind preview to source run/attempts/HEAD/evidence, destination repository/plan/base/worktree, policy, boundary and actors. Require explicit human attribution for acceptance reuse, skips, incomplete reviews or imported work. A clean review requires the same patch, scope, base and review policy. Keep open findings and round accounting; do not adopt refusals, unresolved decisions or failed hooks.
- R4. Launch from approval or a stopped destination run, serializing claims with existing recovery controls. Retry exactly once semantically: one claim, worktree, Archon run and audit commit per authorization, even when publication is interrupted. Write provenance to both Markdown journals and surface it in stage status and run inspection/watch.
- R5. Existing recovery commands retain their behavior. Share evidence and linked-run primitives, not weakened action-specific checks.

## Planning Contract

- KTD1 (session-settled: user-directed). Import evidence, never rewrite a source runtime. A current pinned snapshot executes the new run.
- KTD2 (session-settled: user-directed). Retain the verified source module base separately from the destination's approved plan and configuration baseline. Merely using the destination HEAD loses the work under review.
- KTD3. Keep evidence derivation separate from eligibility and child-state projection. Never copy a source artifact directory wholesale; generate destination artifacts through existing gate contracts. A legacy version that did not persist a particular receipt cannot lend that checkpoint.
- KTD4. Use destination Git common dir as repository boundary. Exact stopped run IDs (unique prefixes may resolve via Archon listing) and exact archived objects must be available locally. An absent source checkout is a missing prerequisite for that *preview*, not a reason to guess its HEAD.
- KTD5. A boundary caps the source stages to consider. If the latest selected stage is stale or historical, first run the cheapest valid predecessor; then continue normally. Do not let a capped boundary force blind implementation over existing unverified commits. A checkpoint with no remaining review round needs `continue-review` or a new current-policy review before reuse.
- KTD6. Heading/order equality preserves grouping only. Where plan text changed, use the current plan for downstream acceptance; do not reuse a clean pass or skip for changed unit requirements without new evidence or authorization. A former check cannot pass on a changed tree merely because the command and module diff match.
- KTD7. Verify imported code through a destination-only verification route, never by manufacturing an implementation agent result. Keep recorded structured evidence as historical context and recollect it where current policy requires it. Reject ambiguous out-of-band scope rather than hiding it in the next module’s base.
- KTD8. Persist launch intent before entering Archon. If launch acceptance cannot be established, preserve the claim and recover by positive run identity; absence from a bounded list is not proof of non-launch.

### High-Level Technical Design

- Data flow: Archon node/round state + validated source Git objects and artifacts → typed ledger → compatibility against destination → selected action, imported commits and attribution → token.
- Run flow: read-only preview → re-inspect under lock → durable launch/claim → retryable journal transaction → seed destination → existing workflow gates.
- Stage flow: plan → partition → implement → implementation verification → simplify → verified → review[N] → fix[N] → fix verified[N] → next review or clean. Final scope uses the same review sequence. A failed/incomplete receipt is history, not a state transition to clean.
- Baselines: source review base selects the patch; destination approval selects the current plan, configuration and protected-path baseline; audit HEAD anchors the initial run. Keep these separate after module advancement.

### Repository Evidence

- `acceptance_cli.resolve_run` already checks exact stopped run, project, worktree and marker; refactor its lookup to reuse it from another checkout in the same common directory. `linked_run` knows pinned runtime locations and validates partition and skipped prefixes.
- `plan_modules` renders the structured modules journal; `review_commits` and `journal_commit` implement replayable staged audit writes. `stage_jump` demonstrates `skipped_by_human` attribution and how not to copy working review state blindly.
- `execute_plan.begin` and `verified_review_patch_metadata` bind patch/base/scope; `review_continuation` and `provider_inspect` account for local and carried rounds. Existing gates in `stage_gates` verify implementation and fixes.
- Version history: `f81220d` (0.6), `2a8d5fa` (0.7), `ac6242f` (0.8) used one `verified` step; `0e07b11` (0.9) added implementation/simplify checkpoints; `0ed7823` (0.10) adds reconciliation and stronger review policy. Branch snapshots can vary within a version: reject unfamiliar shapes and validate evidence at use.
- In the named reproduction, unit headings are identical, but the destination plan blob differs from the partition source. `cc6bc249` touches U2 paths and appears strictly after `5c71f204`. Derive the reviewed patch with original base, disclose deliberate plan/audit metadata exclusions, and preserve all other relevant changes.

## Implementation Units

### U1. Normalize stopped-run evidence into a versioned ledger

**Files:** `skills/execute-plan/scripts/adoption_sources.py` (new), `skills/execute-plan/scripts/acceptance_cli.py`, `skills/execute-plan/scripts/linked_run.py`, `skills/execute-plan/tests/test_adoption_sources.py` (new).

Validate workspace and source identity without executing old code; bind snapshots, source refs/HEADs, artifacts and Archon attempts. Cross-check artifacts with object IDs, reviewed Git commits/journal sections and completed node/round evidence. Do not count a raw agent result as a completed gate. Distinguish a missing expected artifact from a stage that never ran. Preserve review history even when not reusable. Use explicit version/shape adapters and no writes in preview.

**Tests:** Record shapes based on historical 0.6–0.10 commits and the real reproducer (with synthetic data); false completion flags, mismatched journals, unknown version, dirty/running source, missing or symlinked evidence, and cross-repo refusal.

### U2. Select a compatible resume prefix and bind context

**Depends on U1. Files:** `skills/execute-plan/scripts/adoption_ledger.py` (new), `skills/execute-plan/scripts/plan_markdown.py` (if needed), `skills/execute-plan/tests/test_adoption_ledger.py` (new).

Match plan blobs for acceptance, actual U-headings/declared order for partition, and ancestors plus cumulative patch/path history for module proof. Select across compatible sources deterministically, never convert a stale or rejected candidate to clean. Expose the destination review range, imported commits, budget and recorded findings, stale reason and earliest next stage. Bind ordered sources and inputs to a re-derived canonical token, not to caller-supplied candidate records.

**Tests:** Multi-source and explicit earlier or numbered targets; heading change vs body change; changed covered path, reverted changes and changed check/review policy; earlier-tree or failed receipt never counts as clean; stale evidence reruns verification rather than implementation.

### U3. Launch and execute the selected checkpoint once

**Depends on U2. Files:** `skills/execute-plan/scripts/adoption_run.py` (new), `skills/execute-plan/scripts/execute_plan.py`, `skills/execute-plan/assets/.archon/workflows/execute-plan.yaml`, `skills/execute-plan/scripts/stage_gates.py`, `skills/execute-plan/scripts/stage_diagnostics.py`, `skills/execute-plan/scripts/run_watch.py`, recovery helpers as needed, `skills/execute-plan/tests/test_adoption_run.py` (new).

Add `adopt-context`, `approve --adopt` and linked `adopt`. Re-derive under writer/launch locks before staging, bind to specific actors, and use private persisted launch state. Never start an ambiguous duplicate after a launch interruption: reconcile the prior launch by its unique private input/claim before retrying. Use the existing journal transaction helpers or the same write-ahead checks; commit only the two audit paths with hooks. Seed only validated checkpoints re-anchored after the audit. Enforce current driver checks and evidence gates when stale, re-run review as required, preserve pending findings and reduced round budget, and allow the next module/final review to proceed normally. Expose adoption in existing diagnostic surfaces.

**Tests:** Crash before and after audit, concurrent calls, mutations between preview/apply and launch/intake, failed hooks, current-tree mandatory checks, skipped status remains skipped, fresh review blockers, and completion/advance from the retained range.

### U4. Verify the CLI and document the operator workflow

**Depends on U3. Files:** `skills/execute-plan/SKILL.md`, `skills/execute-plan/references/configuration.md`, `skills/execute-plan/tests/test_adoption_run.py`, `README.md` if needed.

Document preview, authorized apply, and inspection, including unavailable proof and retry guidance. Exercise a synthetic multi-run replay through initialization and routing with `U1 → U5 → U2 → U3 → U4`, asserting the imported commit, U2 base, checks and first fresh review; run existing jump, switch, continuation and whole driver suites.

## Verification Contract

Use temporary repos and Archon fixture responses for mutating tests. Compare source trees, runtime and artifact bytes before and after. Use `python3 -m unittest discover -s skills/execute-plan/tests`, `archon validate workflows execute-plan --workflow-source skills/execute-plan/assets`, and `git diff --check`. If local example artifacts remain available, run only the real read-only preview with the destination commit bound explicitly; no authorization or reuse of existing run worktrees for test writes.

## Definition of Done

The driver can preview and apply verifiable progress at supported boundaries, preserving the source and reducing repeated work without awarding unearned passes. The reproduction reaches U2 verification/review, and invalid evidence, concurrency and crash recovery are covered. Existing recovery behavior remains green.
