# Security & Privacy Threat Model

## What Leaves Your Machine

Local orchestration does **not** make a remote LLM request private. When a repository has `external_processing_approved = true` and uses a cloud adapter (`openai`, `openrouter`, `anthropic`, `opencode_go`), PRKit sends:

1. Filtered, redacted unified diffs of changed text files (up to 120 KB).
2. Bounded read-only source excerpts around changed lines and up to one batch of model-requested lookups (up to 24 KB).
3. Approved trusted base-branch guide documents (up to 4.5 KB per guide).

PRKit **never** sends:
- Private paths (`.env*`, `*.pem`, `*.key`, `*.p12`, `*.sqlite`, `credentials*`, `id_rsa`, `secrets.*`, lockfiles).
- Lines matching secret, API key, PEM private key, bearer token, database-URL credential, or email patterns (replaced with `[redacted]`).
- Local user home paths (`C:\Users\<name>`, `/home/<name>`, `/Users/<name>` replaced with `[home]`).
- Binary files or files > 4 MB.
- Cross-project context, caches, or retrieval (every repository is strictly isolated by `(host, installation_id, repo_id)`).

To keep all code 100% on-machine, leave `external_processing_approved = false` and use the `local` adapter (loopback-only) or `mock` adapter.

## Telemetry & Storage

- **Telemetry:** Zero telemetry by default (no analytics, crash reporting, or phone-home).
- **Local storage:** All state (`prkit.sqlite`), round snapshots, and patch artifacts live in your private `PRKIT_HOME` directory (`%LOCALAPPDATA%\PRKit` on Windows; `~/.local/share/prkit` on POSIX).
- **GitHub summaries:** Disabled by default (`publish_github_summary = false`). When enabled, summaries contain redacted findings only — full private patches stay local.
- **Retention & purge:** Data is retained locally until you delete it. To purge all data for a PR or repository, remove its folder under `<PRKIT_HOME>/artifacts/` and delete matching rows from `prkit.sqlite` (or remove `<PRKIT_HOME>` entirely).

## Untrusted Input & Patch Defenses

- Models never receive shell, network, GitHub token, or repository write access.
- `.prkit/project.toml` is always read from the trusted base branch for an active PR.
- Automatic patch application rejects traversal (`..`), symlinks, binary files, `.github/workflows/`, `.prkit/`, and `AGENTS.md`, and verifies SHA-256 digests and output hashes in an isolated Git index before touching the working tree.
- Fork PRs are blocked by default (`allow_forks = false`).
