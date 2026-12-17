---
name: execute-plan-setup
description: Prepare a repository for the execute-plan workflow - install what it needs (Python 3.11+, Bun 1.3+, the Archon CLI) through the repository's mise.toml, then configure which skill or method does each step (plan review, implementation, code review, fixes), where plans live, which verification commands the driver runs and which paths a run may not change. Use when setting up execute-plan in a repository, when its dependencies are missing, when the user wants a step to use a specific skill, or when they ask to switch to or away from a built-in template such as compound-engineering.
---

# execute-plan setup

`execute-plan` only fixes the process. Its tools come from the repository's toolchain, and how each step is done, where plans live and which test commands gate a module are repository configuration.

Your job has two parts: make the dependencies available through the repository's `mise.toml`, then write `.execute-plan/config.toml`. Do not start a plan run and do not commit; show the results and let the user commit them.

`<driver>` below is `scripts/execute_plan.py` in the `execute-plan` skill's directory (a sibling of this skill's directory). If that skill is not installed, say so and stop.

## 1. Install the dependencies

`execute-plan` needs Git, Python 3.11+, Bun 1.3+ and the Archon CLI. Git is a host prerequisite. Python, Bun and Archon are installed by [mise](https://mise.jdx.dev/) from the repository's `mise.toml`, so every checkout and worktree of the repository gets the same versions.

1. Check what is already there, from the repository root:

   ```sh
   git --version
   mise --version
   mise exec -- python3 -c 'import sys; print(sys.version_info >= (3, 11))'
   mise exec -- bun --version
   mise exec -- archon --version
   ```

   If `mise` itself is missing, do not install it. Tell the user it is required, point to the mise installation guide, and stop. If Python 3.11+, Bun 1.3+ and Archon already resolve, skip to step 4.

2. Edit the `mise.toml` at the repository root (create it if the repository has none). Add only what is missing and leave every other entry as it is:

   ```toml
   [tools]
   python = "latest"   # only if no Python 3.11+ resolves; keep an existing pin that is 3.11 or newer

   bun = "1.3.12"     # only if Bun 1.3+ is missing; used for YAML and URL parsing

   # Archon runs the execute-plan workflow. Use the official CLI asset, never the server
   # or one of the provider binaries.
   [tools."github:coleam00/Archon"]
   version = "0.18.0"
   matching_regex = "^archon-(darwin|linux|windows)-"
   bin = "archon"
   ```

   - `0.18.0` is the Archon version `execute-plan` is tested with. Keep an existing Archon entry unless the user asks to change it.
   - If the repository pins Python below 3.11 for its own reasons, do not change the pin. Tell the user the driver cannot run with it and ask how they want to provide a newer Python.
   - Do not add `ARCHON_HOME` or other environment variables unless the user asks. Without it Archon keeps its state in its default home directory, shared by all repositories.

3. Install:

   ```sh
   mise trust ./mise.toml   # only if mise reports the file as untrusted; say that you are doing it
   mise install
   ```

   Then repeat the checks from step 1. If an install fails (for example a GitHub rate limit), report the error as it is; do not work around it by installing the tool some other way.

4. Check that Archon has an assistant:

   ```sh
   mise exec -- archon doctor
   ```

   If none is configured, tell the user to run `mise exec -- archon setup --scope home` themselves. It is interactive and asks for credentials; do not run it for them or enter credentials. For an existing adapter, `mise exec -- archon ai default <provider> [model] --scope install` changes the default.

Prefix the driver commands in the rest of this skill with `mise exec --`.

## 2. Look before asking

From the repository root:

```sh
mise exec -- python3 <driver> templates            # built-in template names
cat .execute-plan/config.toml 2>/dev/null          # existing configuration, if any
cat .compound-engineering/config.yaml 2>/dev/null  # Compound Engineering config, if any
```

Then find out two things yourself:

- **Are the Compound Engineering skills available to the assistant Archon will run?** Treat them as available only when `ce-doc-review`, `ce-work`, `ce-simplify-code` and `ce-code-review` all appear in your own list of available skills, or all four exist as skill directories of that assistant. A `.compound-engineering/` directory alone shows the repository uses them, not that they are installed.
- **How does this repository run its tests?** Read its task runner and CI configuration (Makefile, package.json scripts, mise or just tasks, CI workflow files, contributor docs) and note the command for each independently testable area and the paths it covers.

## 3. Recommend

- All four skills available: recommend `template = "compound-engineering"` and say why in one sentence. It is a recommendation; the user may decline.
- Otherwise: recommend no template (the generic defaults, which need no skill). If the repository has `.compound-engineering/` but the skills are missing, say so, because a run with that template would stop with a blocker instead of reviewing.
- If the user names another skill or command for a step, put it in `[stages]` for that step only.
- Propose one `[[verify]]` entry per test command you found, with the narrowest paths that should trigger it. Propose only commands you found in the repository; do not invent one. If a command needs a tool that is not in `mise.toml`, say so.
- Every proposed command must pass in a clean checkout, because a run happens in a fresh worktree that has no installed dependencies (`node_modules`, virtual environments, build output) and no untracked files such as `.env`. Test each one before proposing it:

  ```sh
  tmp="$(cd "$(mktemp -d)" && pwd -P)/clean" && git worktree add --detach "$tmp" HEAD   # a real path, no symlink
  (cd "$tmp" && mise exec -- <command>)      # once per proposed command, in file order
  git worktree remove --force "$tmp"
  ```

  If a command fails only because dependencies are missing, put the repository's own install command (for example `pnpm install --frozen-lockfile`) in a `[[verify]]` entry with the same `paths` directly before it, and test again. If it needs an untracked file, a secret or a running service, do not propose it; tell the user why and leave that area to the implementing step.

Ask only what you could not detect: which recommendation to take, any per-step override, and whether the proposed verification entries are right.

## 4. Write the configuration

```toml
# Optional. Where plans and review logs live. When omitted: <docs_root>/plans from
# .compound-engineering/config.yaml if that file exists, otherwise docs/plans.
plan_dir = "docs/plans"

# Optional. A built-in template; omit for the generic defaults.
template = "compound-engineering"

# Optional. Extra paths a run may never change (the plan directory, .execute-plan/,
# .githooks/, AGENTS.md and the Compound Engineering config are always protected).
protected = ["CLAUDE.md"]

# Optional. Per-step overrides on top of the template or the defaults.
# Allowed keys: plan_review, implement, simplify, code_review, fix.
[stages]
code_review = "Load the <skill> skill and run it against the base SHA in the scope file."

# Optional. Requires a template or [stages].simplify method.
# [simplify]
# enabled = true
# min_lines = 10
# size_cutoff = 30
# risk_paths = ["src/critical/*"]

# Optional. Override the default 10-round limit for plan_review, code_review, or final_review
# (positive integers >= 1; omitting [final_review] inherits [code_review].max_iterations).
# [code_review]
# max_iterations = 15

# Optional, repeatable. Run `run` when a changed path matches `paths` and not `except`.
# Entries run in file order, so an install entry goes before the test that needs it.
[[verify]]
paths = ["ui/*"]
run = ["pnpm", "--dir", "ui", "install", "--frozen-lockfile"]

[[verify]]
paths = ["ui/*"]
run = ["pnpm", "--dir", "ui", "test"]
```

Rules:

- Top-level keys (`plan_dir`, `template`, `protected`) come before the first `[section]`, as TOML requires.
- Generic runs skip simplification unless configured. The CE template enables it unless `implement` is overridden; opt back in with `[simplify].enabled = true` or `[stages].simplify`. Explicit `false` disables it. Explain that edits trigger a second verification pass. Keep `min_lines` ≥ 0 and `size_cutoff` ≥ 1 (integers); `risk_paths` adds nonempty globs.
- Stage text is written in English, as an instruction to the assistant: which skill or method to use and with which arguments. Keep it to a few sentences.
- Do not restate or weaken the rules of a step. The workflow always adds them: what may be edited, that reviews are read-only, that the implementer commits and the fixer does not, the review scope, and the receipt fields. A stage text cannot turn those off.
- A replacement that cannot produce the receipt (for example a reviewer that cannot say whether its coverage was complete) is not a valid replacement; tell the user instead of configuring it.
- `run` is an argument list executed from the repository root without a shell. Patterns are shell-style against the whole repository-relative path, and `*` also crosses directories (`ui/*` is everything under `ui/`; `go.mod` is only the root file).
- Review limit tables (`[plan_review]`, `[code_review]`, `[final_review]`) only accept `max_iterations` as a positive integer (`>= 1`). Omitting `[final_review]` inherits `[code_review].max_iterations` (or `10`), so set `[final_review]` explicitly if you want a different integration-review cap.
- Omit `plan_dir` when the detected default is already right. Omit any section you have nothing to put in.

The full reference is `references/configuration.md` in the `execute-plan` skill.

## 5. Check and hand over

```sh
for s in plan_review implement simplify code_review fix; do mise exec -- python3 <driver> stage "$s"; done
mise exec -- python3 <driver> review-limits
```

Each command must print the instruction or JSON review limits you expect; an error names the bad key. Show the user what you changed in `mise.toml`, the configuration file, the four printed instructions and the resolved review limits, and tell them:

- Both files must be committed before a plan is approved. A run happens in a fresh worktree of the approved commit, so it sees only the committed `mise.toml` and `.execute-plan/config.toml` (mise treats a new worktree of a trusted repository as trusted, so no extra `mise trust` is needed there), and approval is refused while `.execute-plan/` has uncommitted changes.
- A run cannot change `.execute-plan/`; fixes that touch it are rejected.
- The review log records only findings, so a clean result is as strong as the review step they configured.
- To start a run after approval, use the `execute-plan` skill.
