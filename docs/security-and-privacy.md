# Security & Privacy Threat Model

**Current release** — This page covers the Review and audit runtime. The [planned execution controls](execution-and-approvals.md) describe how Develop would isolate agents and mediate external access. The existing external processing setting does not grant an agent permission to browse, deploy or rent compute.

## What Leaves Your Machine

Local orchestration does **not** make a remote LLM request private. When a repository has `external_processing_approved = true` and uses a cloud adapter (`openai`, `openrouter`, `anthropic`, `gemini`, `opencode_go`, `openai_compatible`), PRKit sends:

1. Filtered, redacted unified diffs of changed text files (default `diff_max_chars = 120,000`, configurable; `0` = unlimited).
2. Bounded read-only source excerpts around changed lines and model-requested lookup batches (`lookup_rounds`, default `1`; `lookup_max_chars = 24,000`) or multi-turn `agentic_sandbox` tool responses.
3. Approved trusted base-branch guide documents (default `guide_max_chars = 0` = unlimited, configurable in `[audit]`).

PRKit **never** sends:
- Private paths (`.env*`, `*.env`, `*.pem`, `*.key`, `*.p12`, `*.sqlite`, `credentials.*`, `id_rsa`, `secrets.*`, `.aws/`, `.ssh/`, `.git/`, lockfiles).
- User- or operator-configured `denied_paths` (enforced across diffs, snapshots, guides, `safe_lookup`, `AgenticSandboxSession` tools, container tar inputs, and patches).
- Lines matching secret, API key (`sk-`, `sk_live_`, `sk_test_`, `rk_`, `whsec_`, `gh*`, `hf_`, `npm_`, `SG.`, `AIza`, `AKIA`, JWTs), PEM private key blocks, bearer token, database-URL credential, or email patterns (replaced with `[redacted]`).
- Local user home paths (`C:\Users\<name>`, `/home/<name>`, `/Users/<name>` replaced with `[home]`).
- Binary files, symlinks, gitlinks, or ignored build/cache folders (`node_modules`, `dist`, `target`, etc.).
- Cross-project context, caches, or retrieval (every repository is strictly isolated by `(host, installation_id, repo_id)`).

To keep all code 100% on-machine, leave `external_processing_approved = false` and use the `local` adapter (loopback-only unless `allow_remote_private = true`) or `mock` adapter.

## Telemetry & Storage

- **Telemetry:** Zero telemetry by default (no analytics, crash reporting, or phone-home).
- **Local storage:** All state (`prkit.sqlite`), round snapshots, and patch artifacts live in your private `PRKIT_HOME` directory (`%LOCALAPPDATA%\PRKit` on Windows; `~/.local/share/prkit` on POSIX).
- **GitHub summaries:** Disabled by default (`publish_github_summary = false`). When enabled, summaries contain redacted findings only — full private patches stay local.
- **Retention & purge:** Data is retained locally until you delete it. To purge all data for a PR or repository, remove its folder under `<PRKIT_HOME>/artifacts/` and delete matching rows from `prkit.sqlite` (or remove `<PRKIT_HOME>` entirely).

## Untrusted Input & Patch Defenses

- Models never receive host shell, network, GitHub token, or real repository write access. In `agentic_sandbox` mode (controlled by `agent_sandbox_enabled`, default `true`), models can edit only an ephemeral in-memory copy (non-denied files inside their `paths` scope, plus new test files) and execute tests exclusively inside a hardened `--network=none`, `--read-only`, `--cap-drop=ALL`, UID `65534` disposable container pinned by `@sha256:` digest. The container and workspace are terminated after each run.
- Secret redaction (`clean_line`) preserves code syntax in local SQLite findings, JSON responses, and Markdown audit reports; stricter `scrub_markdown` runs only when rendering public GitHub PR comments.
- `.prkit/project.toml` is always read from the trusted base branch for an active PR.
- Automatic patch application rejects traversal (`..`), symlinks, binary files, `.github/workflows/`, `.prkit/`, and `AGENTS.md`, and verifies SHA-256 digests and output hashes in an isolated Git index before touching the working tree.
- Fork PRs are blocked by default (`allow_forks = false`).
