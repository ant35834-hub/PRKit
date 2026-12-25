# Changelog

All notable changes to PRKit will be documented in this file.

## [0.1.0] - 2026-12-25

### Added
- **Core Review Engine (P0):**
  - Pure-stdlib Python CLI (`prkit`) with reproducible PEP 517 wheel build and SHA-256 checksums.
  - Operator-controlled `registry.toml` keyed by `(host, installation_id, repo_id)` with default-deny enrollment and rename/transfer validation.
  - Private SQLite state store with transactional round claims, recoverable leases, per-PR USD/token budgets, uncertain timeout-billing guard, and disposition audit trail.
  - Parallel specialist reviewers (`security`, `integration`, automatic `recovery` trigger) with high-effort routing across `openai`, `openrouter`, `anthropic`, `opencode_go`, `local`, and `mock` adapters.
  - Safe patch builder and isolated Git-index dry-run applicator (`accept --apply`, `modify`, `reject`, `resolve`, `verify`).
  - Outbound GitHub API poller with ETag conditional requests, pagination, post-enrollment activation scope, plus HMAC-SHA256 webhook signature and replay verification.
  - No-key local golden-path demonstration (`prkit demo`) and reproducible synthetic benchmark (`prkit benchmark`).
- **Optional Sandbox (P1):**
  - Disposable `--network=none`, `--read-only`, `--cap-drop=ALL`, non-root Docker execution for pinned `python` (`unittest`) and `node` (`node:test`) images.
- **Optional Distributed Runners (P2):**
  - Read-only host capability and network diagnostics (`prkit doctor --host`), reversible registration plans (`prkit host add --dry-run`), `[[suite]]` validation, and hardened GitHub Actions workflow generator.
