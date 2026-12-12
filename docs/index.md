# tensor-grep documentation

`tensor-grep` (`tg`) helps you search text and code, inspect relationships between symbols, and prepare bounded context for a code change. Start with the [first-search user guide](getting-started.md) if you are new to `tg` or to command-line code analysis, or [Upgrading (v1.x to v2.0)](migration-v2.md) if you are moving from `v1.x`.

Run `tg --help` for the **12-command core workflow** (`search`, `find`, `run`, `scan`, `orient`, `defs`, `callers`, `blast-radius`, `prepare`, `diff-impact`, `checkpoint`, `mcp`), or `tg --help-all` for the full command list. Planning and orientation commands default to concise plain text and accept `--json` (or `--json --compact` for `<= 4 KB` payloads) for automation.

## Recommended reading path (new users & junior analysts)

1. **[Installation](installation.md)** — pick the right install channel for your OS, verify `tg --version`, and run `tg doctor --fast --json`.
2. **[User guide & first search](getting-started.md)** — follow the 4-layer mental model, practice project, annotated JSON field guide, day-1 cheat sheet, and plain-English safety overview.
3. **[Architecture](architecture.md)** — see which engine runs for each command and where local caches, sessions, and rollback checkpoints live.
4. **[Cache management](runbooks/cache-management.md)** — learn which local folders are safe to rebuild (`.tg_cache/`) vs. which hold recovery data (`.tensor-grep/checkpoints/`).
5. **[Automation recipes](harness_cookbook.md)** & **[Contracts](CONTRACTS.md)** — integrate `tg` into scripts, CI review bundles, or MCP coding assistants.

## Choose a task

- Find words or a pattern in logs and files: [Getting started](getting-started.md#search-a-sample-log).
- Find code by its structure, such as a function call: [AST search](getting-started.md#search-code-structure).
- Investigate an unfamiliar repo, trace callers, and assess diff impact: [Investigate a change step by step](getting-started.md#investigate-a-change-step-by-step).
- Connect an AI assistant with the 14-tool compact MCP surface and `tg_batch`: [Connect an AI assistant](getting-started.md#connect-an-ai-assistant-mcp).
- Reuse a project snapshot across requests: [Sessions](getting-started.md#reuse-a-session).
- Save and restore one file during an edit: [Checkpoints](getting-started.md#save-a-checkpoint-before-an-edit).
- Install `tg` or check platform support: [Installation](installation.md) and [support matrix](SUPPORT_MATRIX.md).

## Use and integration

- [Experimental features](EXPERIMENTAL.md) describes optional features, their setup, and limits.
- [Cache management](runbooks/cache-management.md) distinguishes search indexes, AST data, sessions, and checkpoints.
- [Harness cookbook](harness_cookbook.md) gives task examples for AI and editor integrations.
- [Harness API](harness_api.md) documents the CLI and MCP machine-readable interfaces; [session daemon](session_daemon_protocol.md) covers repeated session requests.

## How it works

[Architecture](architecture.md) maps the Rust and Python entry points, search engines, caches, and source directories. For the maintained search-routing rules, see [routing policy](routing_policy.md). For compatibility promises, see [contracts](CONTRACTS.md).

## Maintainers and operators

- [Benchmarks](benchmarks.md) records accepted comparisons and their limits.
- [Tool comparison](tool_comparison.md) describes workload-specific strengths and limits.
- [CI pipeline](CI_PIPELINE.md), [release checklist](RELEASE_CHECKLIST.md), and [package publishing](package_manager_publish.md) cover delivery.
- [Hotfix procedure](HOTFIX_PROCEDURE.md) and [enterprise review bundle](enterprise_review_bundle_ci.md) cover operational workflows.
- [GPU troubleshooting](runbooks/gpu-troubleshooting.md) and [resident worker runbook](runbooks/resident-worker.md) cover optional paths.
