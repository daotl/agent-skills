# Skills for agents by DAOT Labs

A repository for reusable AI agent skills from DAOT Labs.

## Setup

Install [mise](https://mise.jdx.dev/) and [aube](https://github.com/aubepkg/aube), then run:

```sh
mise install node
mise exec -- aube install --frozen-lockfile
mise exec -- aube exec -- skills --help
```

The `skills` CLI is the published package from [vercel-labs/skills](https://github.com/vercel-labs/skills).

## Skills

- [`execute-plan`](skills/execute-plan/SKILL.md): execute a human-approved implementation plan as reviewed local Git commits. It fixes the process (plan review, module-by-module implementation, a review loop per module, a whole-plan review for multi-module plans) and leaves the method of each step to repository configuration. Requires Git, Python 3.11+, Bun 1.3+ and the [Archon](https://github.com/coleam00/Archon) CLI.
- [`execute-plan-setup`](skills/execute-plan-setup/SKILL.md): prepare a repository for `execute-plan`: install Python, Bun and the Archon CLI through the repository's `mise.toml`, then write `.execute-plan/config.toml` (step methods, plan directory, verification commands, protected paths).

Checks for `execute-plan`, neither of which calls a model:

```sh
mise install
mise run execute-plan-check   # unit tests and Archon workflow validation
mise run execute-plan-smoke   # real Archon and Git in a disposable repository, synthetic agents
mise run execute-plan-adoption-smoke   # resume from stale prior-run evidence without repeating implementation
```

## License

This repository is licensed under the [MIT License](LICENSE).
