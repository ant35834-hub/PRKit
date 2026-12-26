# CLI & JSON Contract (`schema = 1`)

All `prkit` commands emit deterministic JSON (or Markdown when `--format markdown` is requested on `benchmark`) and stable exit codes so coding agents and scripts can integrate cleanly without an SDK.

## Exit Codes

| Code | Meaning | When Returned |
|---|---|---|
| `0` | Ready / OK | Command succeeded, review complete with all findings resolved, or verification passed |
| `1` | Operational error | Network outage, provider failure, I/O error, or unexpected runtime failure |
| `2` | Pending | Review round is missing, in progress, incomplete, or required CI job is missing |
| `3` | Action required | One or more findings remain `open` and need `accept`, `modify`+`resolve`, or `reject` |
| `4` | Policy / config error | Invalid TOML/schema, unenrolled repo, fork blocked, budget exceeded, patch mismatch, or failing CI |

## Core Commands

- `prkit setup [--demo-profile] [--wizard] [--provider ADAPTER --model MODEL --api-key-ref REF --effort EFFORT] [--force]` — Initialize or update `PRKIT_HOME` (`profiles.toml`, `registry.toml`, `prkit.sqlite`). Running `--wizard` on a TTY prompts interactively.
- `prkit init [--dry-run] [--review] [--audit] [--sandbox] [--runners] [--all] [--agents-block]` — Create or preview `.prkit/project.toml`.
- `prkit doctor [--host]` — Validate installation, config, and optional host/network diagnostics with **zero paid calls** (returns exit code `4` on invalid config or missing `git`).
- `prkit secret list|set|delete` — Manage OS-protected secrets (Win32 DPAPI / POSIX `0600`).
- `prkit repo list|enroll|disable|remove` — Manage `registry.toml` atomically (`--max-auto-rounds`, `--denied-paths`, `--no-agent-sandbox`, `--sandbox`, auto-detects GitHub default branch when `--base` is omitted).
- `prkit provider list|add|remove|set-role|set-image|set-defaults|test` — Manage `profiles.toml` routes, roles, pinned images, and defaults without hand-editing TOML.
- `prkit agent list|validate|add|remove` — Manage `.prkit/project.toml` `[agents.*]` (`validate` returns exit code `4` on missing guides).
- `prkit audit config|run|list|report|show|accept|modify|reject|resolve|schedule` — Configure and run pinned Git-snapshot codebase audits (`--no-agent-sandbox`, `--denied-paths`, `--allow-base-branch`, `--no-approve-external` on `schedule`).
- `prkit artifact purge [--days N] [--dry-run] [--purge-db]` — Clean old artifact directories (and optionally matching audit DB rows).
- `prkit service run-once [--dry-run]` / `prkit service run [--interval S] [--max-cycles N]` / `prkit service schedule [--interval-minutes N]` — Poll enrolled repos via outbound GitHub API.
- `prkit status --pr N [--repo OWNER/REPO] --json` — Report rounds, reviewed SHAs, unreviewed head drift, open findings, and token/cost totals.
- `prkit review start --pr N` — Idempotently claim and run the `initial` round.
- `prkit review resume --pr N [--request ID]` — Resume only incomplete/missing roles in a failed round.
- `prkit review request --pr N [--request ID] [--role ROLE] [--focus TEXT]` — Explicitly request a paid follow-up round.
- `prkit review list --pr N` — List all findings across rounds.
- `prkit review show --pr N --finding ID` — Show full finding metadata and verified unified diff.
- `prkit review accept --pr N --finding ID [--apply]` — Accept a finding (and optionally apply its verified patch).
- `prkit review modify --pr N --finding ID --reason TEXT [--apply]` — Mark a finding for adapted integration (stays `open` until `resolve`).
- `prkit review reject --pr N --finding ID --reason TEXT` — Dismiss a disproved finding with concrete evidence.
- `prkit review resolve --pr N --finding ID --evidence TEXT` — Mark a modified or manually fixed finding resolved.
- `prkit review verify --pr N` — Verify review completion, all dispositions, head alignment, and CI status (reporting `ci_status: "unavailable"` honestly when CI is absent).
- `prkit provider list` / `prkit provider test --synthetic --route NAME --approve-external` — Inspect routes or run an explicit synthetic probe (incurs provider billing for cloud routes).
- `prkit service run-once [--dry-run]` — Reconcile enrolled repos via outbound GitHub API polling.
- `prkit demo` — Run the no-key local golden-path demonstration.
- `prkit benchmark --mode offline|live [--format json|markdown] [--out FILE]` — Run the synthetic benchmark.

## Reviewing and scheduling audits

Run `prkit audit schedule --time 02:00 --repo-dir "C:\work\my project" --json` to generate the Windows registration command and a cron entry. Generation does not register a task. Review the generated arguments before installation. The schedule includes external model approval. On Windows, activate the intended PRKit environment before running the PowerShell snippet. It resolves the executable at registration and sets a UTC boundary. Use the cron entry on a scheduler that supports CRON_TZ. A run reviews the checkout's committed HEAD by default. The scheduler does not fetch changes.

Use `prkit status --pr 12 --json` and `prkit audit list --audit latest --json` to see per-reviewer errors, token counts and cache percentages. The aggregate percentage divides all reported cache reads by all prompt tokens. Missing cache counters contribute zero. Anthropic input totals include cache reads and writes. A reported zero alone does not establish that a provider disabled caching.

## Checked patch batches

These illustrative IDs belong to a single review or audit. Start on a clean working branch at the reviewed commit.

~~~sh
prkit review accept --pr 12 --finding F-integration-1,F-security-2 --dry-run
prkit review accept --pr 12 --finding F-integration-1,F-security-2 --apply
prkit audit accept --audit latest --finding A-core-1,A-core-2 --dry-run
prkit audit accept --audit latest --finding A-core-1,A-core-2 --apply
~~~

Group edits to the same file in a single command. Each result is verified independently against HEAD. PRKit combines disjoint line changes, checks the merged output in an isolated index, and stages it with one Git operation. Conflicts, dirty targets, stale commits and failed integrity checks stop the batch. Review the staged diff and run the relevant tests before committing.
