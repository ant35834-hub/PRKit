# Agent Integration Recipes

PRKit's CLI and JSON output are completely independent of any coding agent's SDK.

> **Important:** An unopened agent session cannot automatically wake up to act on findings. PRKit persists all findings and patch artifacts in local SQLite for your next session. Never configure PRKit to launch autonomous background developers.

## Copyable Agent Instruction Block

Add this block to your repository's `AGENTS.md` (or run `prkit init --agents-block`):

```markdown
## Independent AI Peer Review (PRKit)

Before merging a pull request, check PRKit review status and resolve every finding with evidence:

1. `prkit status --pr <N> --json`
2. `prkit review list --pr <N> --json`
3. `prkit review show --pr <N> --finding <ID> --json`
4. Apply verbatim (`prkit review accept --pr <N> --finding <ID> --apply`), adapt (`modify` then `resolve`), or disprove (`reject --reason ...`).
5. Run project tests and verify with `prkit review verify --pr <N> --json`.
```

## Integration Status by Client

| Client | Status | Integration Pattern |
|---|---|---|
| **Human Developer (CLI)** | **Tested** (golden-path demo & pytest suite) | Run `prkit review list/show/accept --apply/verify` directly in terminal. |
| **Gemini CLI / Antigravity** | **Example-only** (CLI/JSON contract tested) | Include the `AGENTS.md` block; instruct the agent to run `prkit status --pr N --json` before merge. |
| **Codex CLI** | **Example-only** (CLI/JSON contract tested) | Include the `AGENTS.md` block in `AGENTS.md`; Codex reads JSON findings and invokes `--apply` or edits manually. |
| **Claude Code** | **Example-only** (CLI/JSON contract tested) | Reference the block in `CLAUDE.md`; Claude Code inspects `prkit review show --json`, applies or adapts patches, runs tests, and calls `prkit review verify`. |
| **OpenCode** | **Example-only** (CLI/JSON contract tested) | Add the block to project instructions; OpenCode executes the CLI commands via its shell tool. |
