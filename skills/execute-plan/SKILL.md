---
name: execute-plan
description: Execute a human-approved implementation plan as reviewed local Git commits - plan review until clean, implementation module by module, a code review loop per module, and a whole-plan review for multi-module plans. Use when a human approves a specific committed plan and revision for implementation, or asks to execute or run an approved plan. Never pushes, opens a PR or deploys.
metadata:
  version: "0.1.0"
---

# execute-plan

`execute-plan` fixes a process, not the tools used inside it. A deterministic driver and an Archon workflow run:

1. **Plan review** until a round has zero findings. Each round with findings commits the corrected plan together with its review log.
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
- `<approved-full-commit-sha>` must be the current `HEAD`.
- The command creates branch `execute-plan/<id>` and a sibling worktree `<repo>-execute-plan-runs/<id>` from that exact commit, then runs the workflow there. The current checkout and its untracked files are not used.
- The branch name is derived from the plan and revision, so the same approval cannot start twice.

While it runs, do not drive the review loops by hand in parallel. Inside an `execute-plan/*` worktree never start another run: Archon owns the active one. Do not push, merge or open a PR as part of this workflow.

## Requirements

- Git, Python 3.11 or newer, and the Archon CLI on `PATH`, with an assistant configured in Archon (`archon setup`, or `archon ai default <provider> [model]`). The `execute-plan-setup` skill installs the missing ones through the repository's `mise.toml`.
- Nothing from this skill has to be copied into the repository. The driver, the workflow and the templates are read from this skill's directory at the version installed when the run starts.
- Optional repository settings in `.execute-plan/config.toml`; see `references/configuration.md`, or use the `execute-plan-setup` skill to write them. With no configuration every step is a plain instruction to the assistant, no skill is required, and only Git whitespace checks are run as verification.

## When it stops

The run stops, and never records a pass, when: a review reports incomplete coverage or a blocker; findings and actual edits disagree; a review step wrote to the tree; the implementer reports anything but complete, left uncommitted work, or touched the plan, review logs or configuration; a configured verification command fails; a commit is rejected or a hook changes the reviewed contents; or five review rounds pass without a clean one.

Report the stop to the human with the checkout path and branch that the command printed. Inspect that checkout with `git status`, including staged work and any uncommitted journal entry. There is no automatic rollback or resume; the human decides what to do with the branch.

## Checking the skill itself

From a checkout of the repository that ships this skill: `mise run execute-plan-check` (unit tests and workflow validation) and `mise run execute-plan-smoke` (real Archon and Git in a disposable repository, with synthetic agents in place of the prompts). Neither calls a model.
