---
name: execute-plan
description: Execute a human-approved implementation plan as reviewed local Git commits - plan review until clean or explicit human acceptance of the current draft and its risks, implementation module by module, a code review loop per module, and a whole-plan review for multi-module plans. Use when a human approves a specific committed plan and revision for implementation, or asks to execute or run an approved plan. Never pushes, opens a PR or deploys.
metadata:
  version: "0.3.0"
---

# execute-plan

`execute-plan` fixes a process, not the tools used inside it. A deterministic driver and an Archon workflow run:

1. **Plan review** until a round has zero findings, by default. A human may instead accept the exact committed plan before the first review or the current draft and its risks at a stopped review. The journal records `accepted_by_human`, never `clean`, for that decision.
2. **Sizing**: keep a simple plan as one module, or group a complex plan into ordered modules by relatedness, effort and acceptance check.
3. **Per module**: implement, verify, then review only that module's cumulative change from its fixed base. Each fix is committed with its journal entry and reviewed again. A fix is never a pass.
4. **Whole plan** (two or more modules only): after the last module is clean, review the combined change against the entire plan, and re-review after integration fixes.

The result is reviewed local commits on a single-use branch in an isolated worktree. Every review log entry records the `execute-plan` version (the `metadata.version` above) and the skills, with versions, that the assistant reports having used for the review and for the module's implementation.

## When approval arrives

Approval of a specific plan and revision **is the start signal**. Do not ask for a second confirmation, and do not infer approval from a file existing, a commit, a reviewer's verdict or another agent. If it is unclear which plan or revision was approved, clarify that first.

From the root of the repository that contains the plan, run (prefix with the repository's toolchain wrapper, such as `mise exec --`, when it has one):

```sh
python3 <this skill's directory>/scripts/execute_plan.py approve <plan-path> <approved-full-commit-sha>
```

- `<plan-path>` is `<plan_dir>/<name>-plan.md`, committed, with no uncommitted edits.
- `<approved-full-commit-sha>` must be the current `HEAD`. Run `approve` from a normal checkout, not an environment that overrides Git’s repository, worktree, index, namespace, or object store (as Git hooks may do). The driver refuses these overrides rather than passing them to the run worktree.
- The approved commit’s `.archon/config.yaml` selects the remote with `worktree.remote`; without it, the driver uses `origin` or the sole remote. If the choice is ambiguous, set `worktree.remote` explicitly. The working copy must select the same repository as the approved commit. If the commit supplies `.archon/config.yaml`, it must be a regular file in a tracked directory, not a symlink. A relative local remote must still name that repository from the planned run directory; if not, use an absolute path or `file:` URL. These checks run before project registration or branch creation.
- The registered path must still be a Git checkout root in the same Git common directory. A linked worktree backed by a bare repository qualifies; an ordinary subdirectory left behind by a moved checkout does not. If there is one verified root, a retired nested registration for a different, known remote does not block it. If the retired path is the only candidate, or its ownership cannot be established, approval stops. A matching remote owned by another clone stops approval; neither registration is moved. An unrelated legacy registration with no stored URL whose checkout cannot be read produces a warning, not a veto. The selected project must still be verifiable. On first registration the main and approving checkouts must select the same repository.
- On first use the driver registers the main working checkout, never the Git metadata directory or the run worktree. With `--separate-git-dir`, start the first approval from the main checkout if Git cannot identify it from a linked worktree. For a bare repository with no main checkout, register a stable working checkout once with `archon project add <checkout>` before approving.
- The driver creates branch `execute-plan/<id>` and a sibling worktree `<repo>-execute-plan-runs/<id>` from the approved commit and checks its full SHA and effective remote in the new worktree before starting Archon. It passes the registered ID with `--project` and executes in the new worktree with `--cwd` and `--no-worktree`. The workflow does not run in the registered checkout or see its untracked files.
- The branch name is derived from the plan and revision, so the same approval cannot start twice.

### Start without a plan review

Use `--accept-plan` only when the human explicitly accepts this exact committed revision without automatic plan review (for example, “这个版本我已审阅，跳过计划审查，直接实现”). Ordinary approval, “continue”, “retry”, subagent messages and background events do not authorize this. Resolve any known product choices in the committed plan first. If the user has already given that explicit instruction for this revision, do not ask again.

```sh
python3 "$driver" approve "$plan" "$approved_sha" --accept-plan \
  --reason "I reviewed this revision and accept the risk of proceeding without plan review."
```

For direct human execution omit both names. An agent acting on the user's instruction must append `--authorized-by "<human>" --executed-by "<agent>"` and give the actual reason. The driver checks the exact committed plan bytes and mode, records `accepted_by_human` with `review_rounds: 0` and no review receipt, and proceeds to sizing. Implementation checks, code reviews, fixes and multi-module integration review still run. This option starts a new run only. For an existing stopped run use `accept-plan` below.

While it runs, do not drive the review loops by hand in parallel. Inside an `execute-plan/*` worktree never start another run: Archon owns the active one. Do not push, merge or open a PR as part of this workflow.

## Requirements

- Git, Python 3.11+, Bun 1.3+ (for the approval preflight), and the Archon CLI on `PATH`, with an assistant configured in Archon (`archon setup`, or `archon ai default <provider> [model]`). The `execute-plan-setup` skill installs the missing ones through the repository's `mise.toml`.
- Nothing from this skill has to be copied into the repository. Approval copies the driver, workflow, templates and version metadata into the run worktree’s private Git directory (`execute-plan-runtime/`). Archon validates and executes that snapshot. Keep it until the run finishes; later installation upgrades do not change it.
- Optional repository settings in `.execute-plan/config.toml`; see `references/configuration.md`, or use the `execute-plan-setup` skill to write them. With no configuration every step is a plain instruction to the assistant, no skill is required, and only Git whitespace checks are run as verification.

## When it stops

The run stops, and never records a pass, when: a review reports incomplete coverage or a blocker; findings and actual edits disagree; a review step wrote to the tree; the implementer reports anything but complete, left uncommitted work, or touched the plan, review logs or configuration; a configured verification command fails; a commit is rejected or a hook changes the reviewed contents; or five review rounds pass without a clean one.

Report the stop to the human with the checkout path and branch that the command printed. Inspect that checkout with `git status`, including staged work and any uncommitted journal entry. Do not roll back a draft or start another approval. If a reviewer reports a transient transport failure, the review agent retries just that task twice, with 2s and 4s delays, not another findings round. This policy applies inside a functioning review agent; if Archon cannot launch that agent at all, fix the provider/environment and use `archon workflow resume <run-id>`. Never silently substitute a model.

### Accept the current plan after a review stops

These are three different actions: `approve` starts a new run from a committed revision; `supply-review` provides missing review evidence in an existing run; `accept-plan` records a human decision to proceed **without claiming the review passed**. Use the first two paths by default. Accepting a plan does not accept code, waive tests, or publish anything.

From the **root** of the stopped run’s isolated worktree, set `driver` to the current installed `scripts/execute_plan.py` and use the full Archon run ID. The installed CLI checks the run and delegates to its pinned runtime. Do not start another run:

```sh
python3 "$driver" acceptance-context --run "$run_id"
python3 "$driver" accept-plan --run "$run_id" --context "$token" \
  --reason "I reviewed this draft and accept the outstanding review risks."
archon workflow resume "$run_id"
```

The first command is read-only. Inspect the displayed revision, draft SHA-256 and diff, the version covered by each available receipt, and all outstanding findings, missing reviews and decisions. Compare `diff` (HEAD to draft) with `review.receipt_diff` (receipt to draft, when available). An empty HEAD diff does not mean that the reviewer saw this draft. A stopped review snapshot can include text later removed from the draft; the acceptance journal retains that evidence. Use the token from that output, not an old token or `recovery-context`. Before accepting, inspect a fresh context after any change or retry. The token binds the failed attempt as well as the draft. A retry invalidates it even if HEAD and the file contents are unchanged. The driver checks that Archon is still stopped at that attempt before recording the decision. If a supplied review no longer matches, re-review the current draft and supply a fresh receipt first. If implementation depends on a product choice, get the human’s choice and write it into the plan first; a reviewer timeout can be accepted, an unspecified behavior must not be guessed. For a reported product question, record its answer on a new line outside code fences: `Decision: <question> => <chosen behavior>`. Copy the question exactly, preserving spaces and tabs. For a multiline question use its JSON string, including the surrounding quotes and escaped line breaks. Then get a new context token.

Before acting on behalf of a human, show them the exact plan path, HEAD, draft digest and changes, outstanding findings, blockers, missing or unknown coverage, and any difference between the reviewed and proposed versions. Include the current replacement review and any superseded reports in `artifacts.replacement.history`, distinguishing each from the original. If a replay stopped again, disclose prior findings from `artifacts.recovery.history` alongside the latest report. Historical entries are evidence only, not reusable receipts. If the draft or risk evidence changes, disclose the changes and obtain fresh authorization. Do not ask again if the human already saw and explicitly accepted this same draft and risk evidence in the current session.

An agent may run `accept-plan` only when the human explicitly authorizes this exact draft and its disclosed risks to enter implementation (for example, “计划审查可以了，进入代码实现”). In that case use both `--authorized-by` for the human and `--executed-by` for the agent, and record the reason faithfully. Do not ask the user to type the command again. “Continue”, “retry”, an earlier approval of the original plan, a subagent message, or a background event is not that authorization. The names in the audit log describe the caller’s attribution; they are not authenticated identities.

After a disconnect, you can also accept at the interrupted-draft checkpoint created by `resume`. With no receipt, coverage and findings are unknown. If a complete receipt survived a disconnect before commit preparation, the draft must still match its bytes and mode. The five-round limit counts verified plan revisions, not Archon loop iterations. After a fifth-round commit interruption, resume first: the driver verifies the landed commit and journal before offering acceptance at the exhaustion stop. Neither path permits accepting a failed Git operation.

Once `accept-plan` records a decision, do not edit the draft or supply another plan review. If the command response was lost, run `acceptance-context` again at the same stop. It returns the recorded decision (including the original draft digest and caller names), `matches`, and `next_step` instead of issuing another token. If the checkout changed, preserve your edits outside the worktree and compare the draft and index with the recorded decision. Restore the exact accepted state before resuming; a new token cannot replace an existing decision.

After resume, the workflow commits the accepted plan and decision, preserving the original review evidence. Sizing starts from that commit. Implementation verification, module review/fix loops and final integration review remain unchanged. A wrong checkout, unrelated edit, failed Git hook, or failure after plan review is not a plan risk and cannot be waived.

**Older runs:** this feature is available only to runs started with a supporting pinned runtime and workflow (0.3.0 or later). Updating the installed skill does not change a run pinned to 0.2.1. Such a run must use its original recovery process; do not edit the pinned snapshot, inject a decision, or fabricate a review receipt. No migration is provided.

### Recover a blocked review receipt

For new runs, `plan_receipt` / `code_receipt` stop **before** the commit or fix step. Read `archon workflow artifacts <run-id> execute-plan-recovery.json`: `report.missing_tasks` names unfinished reviews, `report.decisions` lists human questions, `report.prerequisites` lists environment fixes, and `report.blockers` preserves other blockers. These lists can all be nonempty. The worktree retains the draft; the artifact retains the original report. Resuming alone does not clear it. If the plan reviewer disconnects after editing but before returning a receipt, resume once: the driver recognizes the recorded clean start and stops with the recovery path. The checkpoint stays bound to the starting HEAD until the plan commit succeeds. The commit gate checks the reviewed plan against the working copy and the staged Git blob, including for ordinary (non-recovery) receipts. If interruption leaves an edited draft before the driver records its journal prepare intent, resume stops for re-review of the preserved draft; the recovery record includes any validated receipt for comparison. An unchanged checkout can start review again. After prepare intent, resume completes only the matching journal append and stage. Once a commit attempt is recorded, resume accepts the exact landed commit; if HEAD is still the parent, inspect the index and hook outcome rather than automatically retrying. A null `report` means no receipt was returned and a full review is needed. A changed HEAD or unrelated edits do not qualify. On replay, a new blocker or a review differing from the supplied receipt stops the gate; on module re-entry the workflow skips the implementer only for a clean, verified checkout with the same scope, base and HEAD. This also covers a code reviewer that disconnected before returning any receipt.

1. From the stopped run's isolated worktree, set `ARTIFACTS_DIR` to the directory printed in the gate error (the parent of `execute-plan-recovery.json`), and `INPUTS_REV` to the originally approved full SHA. Use the driver under the printed `Pinned runtime` path (from the run worktree: `driver="$(git rev-parse --absolute-git-dir)/execute-plan-runtime/scripts/execute_plan.py"`) and the same reviewer/model configuration. Resolve prerequisites and obtain actual human answers; do not infer them. Incorporate approved decisions in the plan draft. Unexpected files, changed HEAD or a different scope require inspection, not retry.
2. Capture `token=$(python3 "$driver" recovery-context)` **before** re-review (`driver` is the absolute path of `scripts/execute_plan.py`). The ordinary code receipt gate also checks the reviewer’s patch. If that gate reports a missing or incorrect patch, even an otherwise complete report is not usable: follow the repair and fresh-review steps here rather than replaying that report. For code recovery the token command checks `execute-plan-review.diff` against Git's binary diff from the recorded base to the reviewed HEAD, excluding the review journal. If the patch is missing or incorrect, run `python3 "$driver" recovery-context repair-patch` to regenerate it. This invalidates prior tokens and any supplied replacement; it does not issue a token or approve a report. If the patch check fails after a fixer has edited files, stop and preserve the edits (including staged and untracked work) outside the checkout. Have the operator confirm the work is saved and return the checkout and index to the recorded HEAD before repair; do not discard work or commit just to clear the gate. Capture a new token and review the regenerated patch from scratch. Reconcile any saved fixes against the fresh findings, not the superseded report. Follow the original review method against this exact draft/scope. Only reuse independently verified task evidence for identical inputs and model settings; otherwise redo the review. If review requires further draft edits, capture a new token and review that version. Produce a fresh, complete JSON receipt outside the worktree, including all findings already corrected in the draft. Do not copy the old receipt and clear its blockers.
3. `python3 "$driver" supply-review "$token" < /path/to/fresh-review.json` checks the snapshot and saves the replacement outside Git. `archon workflow resume <run-id>` then runs the normal gates; supplying a receipt does not commit or mark the review clean. A blocked or stale replacement cannot pass. This path is for review failures, not failed Git hooks or implementation verification. Runs created before runtime pinning still reference the original installation directory (`INPUTS_HOME`). If a legacy workflow reports a missing compatible plan receipt after an upgrade, stop and restore the exact original skill version at that path before resuming. Do not synthesize a receipt or start another approval. After an interrupted plan commit, resume recognizes the recorded parent, tree and commit subject on a clean checkout and completes the recorded round without a duplicate commit; other HEAD changes still require inspection.

## Checking the skill itself

From a checkout of the repository that ships this skill, run `mise run execute-plan-check` for the driver tests, real Archon registration and intake checks, and workflow validation. Run `mise run execute-plan-smoke` to verify that real Archon and Git can run successive approved revisions in separate worktrees under one project, reuse a legacy worktree registration, and reject a different clone. The Python and smoke fixtures discard inherited Git settings before the first Git command, so hook-provided indexes and object stores are not used. Real Archon runs in those fixtures use SQLite in a temporary `ARCHON_HOME`, not the caller’s `DATABASE_URL`. The smoke test uses synthetic agents; neither check calls a model.
