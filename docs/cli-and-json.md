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

- `prkit setup [--demo-profile]` — Initialize `PRKIT_HOME` (`profiles.toml`, `registry.toml`, `prkit.sqlite`).
- `prkit init [--dry-run] [--review] [--sandbox] [--runners] [--all] [--agents-block]` — Create or preview `.prkit/project.toml`.
- `prkit doctor [--host]` — Validate installation, config, and optional host/network diagnostics with **zero paid calls**.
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
