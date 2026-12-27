# PRKit

> **PRKit — independent AI code review for AI-assisted development.**
>
> Give your coding agent a second opinion. Specialist reviewers inspect your pull request and propose fixes with regression tests. You or your coding agent decide what to apply. Bring your own models and keep your existing CI.

---

## Why PRKit?

When a coding agent opens a pull request, asking the same session to grade its own work misses blind spots. PRKit runs independent, read-only specialist reviewers (`security`, `integration`, and optional `recovery`) in parallel against your pinned PR snapshot, returning structured findings with directly applicable patches and regression tests.

- **Works with your existing CI** — GitHub Actions, local tests, or no CI at all. Review-only setup never edits `.github/workflows`.
- **Single-laptop friendly** — Pure Python standard library core, SQLite local state, outbound GitHub API polling (no open ports), zero Docker or secondary machines required.
- **Bring your own models** — OpenAI, OpenRouter (with explicit provider allowlists), Anthropic, Gemini, OpenCode Go, OpenAI-compatible HTTPS/loopback endpoints, or a local loopback/private endpoint.
- **Read-only codebase audits & custom agents** — Configure specialist `[agents.*]` with roles, goals, instructions, guides, writable path scopes, hard-denied folders (`denied_paths`), and daily UTC audit scheduling (`prkit audit run` / `prkit audit schedule`).
- **Safe patch handoff** — Patches are verified by SHA-256 digest and dry-run in an isolated Git index before touching your working tree. PRKit never auto-commits, pushes, approves, or merges.

---

## Review-Only Quickstart (Under 5 Minutes)

### 1. Install from a local wheel (isolated venv)

**PowerShell (Windows):**
```powershell
.\scripts\install.ps1 -Wheel .\dist\prkit-0.2.0a1-py3-none-any.whl
```

**POSIX (macOS / Linux):**
```bash
./scripts/install.sh ./dist/prkit-0.2.0a1-py3-none-any.whl
```

### 2. Try the no-key local demo first

```bash
prkit demo
```

This creates a temporary synthetic repository with an account-recovery leak and a backwards-compatibility break, runs parallel specialist review, applies one patch verbatim, adapts another, rejects a false positive, and runs `unittest` — with zero API keys and zero Docker.

### 3. Configure & initialize a repository

```bash
prkit setup
prkit init --dry-run
prkit init
prkit doctor
```

### 4. Inspect findings and apply a verified patch

```bash
prkit status --pr 12 --json
prkit review list --pr 12 --json
prkit review show --pr 12 --finding F-sec-1 --json

# Choose one disposition per finding:
prkit review accept --pr 12 --finding F-sec-1 --apply
prkit review modify --pr 12 --finding F-int-1 --reason "Preserve v1 response field"
prkit review reject --pr 12 --finding F-sec-2 --reason "False positive: dict() already copies"

# After integrating modifications and running your tests:
prkit review resolve --pr 12 --finding F-int-1 --evidence "Preserved v1 key; unittest green"
prkit review verify --pr 12 --json
```

### Sample finding & patch contract

```json
{
  "schema": 1,
  "pr": 12,
  "reviewed_sha": "a1b2c3d4e5f6...",
  "round": "initial",
  "finding": {
    "id": "F-sec-1",
    "role": "security",
    "severity": "high",
    "path": "src/accounts.py",
    "line": 12,
    "evidence": "get_account_for_recovery allows acct-2 to read acct-1 when any recovery_token is supplied",
    "patch_sha256": "<sha256>",
    "test_id": "test_account_boundary",
    "validation": "unverified",
    "decision": "pending",
    "resolution": "open"
  }
}
```

---

## Workflow Overview

```text
Ready PR -> [Existing CI runs in parallel]
         -> [PRKit parallel specialists: security + integration (+ recovery)]
         -> Structured findings + verified patch artifacts (local SQLite)
         -> Primary coding agent or human: accept --apply | modify | reject | resolve
         -> Push fixes once -> Existing CI verifies -> prkit review verify -> Merge
```

---

## Feature Matrix

| Module | Status | Requirements | Description |
|---|---|---|---|
| **Review (Core)** | **Available** | Python 3.11+, Git, GitHub token/App, model API key (or `local`/`mock`) | Automatic PR review (single-round default, configurable `max_auto_rounds`), parallel specialists, fallback routing, safe patch handoff, decision audit trail, verification |
| **Codebase Audits** | **Available** | Python 3.11+, Git, model API key (or `local`/`mock`) | Pinned Git-snapshot multi-agent codebase audits, Markdown reports, per-finding patch approval, OS schedule generation |
| **Agentic Sandbox** | **Optional (default on)** | Docker or Podman + pinned `@sha256:` image | Separate `agent_sandbox_enabled` toggle for ephemeral container test runs inside `agentic_sandbox` agents (never runs on host) |
| **Patch Sandbox (`[sandbox]`)** | **Optional (default off)** | Local Docker/Podman + pinned `@sha256:` image | Separate `sandbox_enabled` toggle for post-patch `--network=none` container validation (`unittest`, `node:test`, or `[[test_profiles]]`). Unsupported runtimes stay visibly `unverified`. |
| **Runners (`[runners]`)** | **Optional** | Self-hosted GitHub Actions runners (Windows/Linux/WSL) | Host capability & network diagnostics, reversible host registration plans, `[[suite]]` manifest validation, hardened workflow generation. Works with zero model credentials. |
| **Signed Webhooks** | **Available (library)** | Operator-hosted TLS ingress | HMAC-SHA256 signature verification, repo-ID matching, and SQLite delivery-ID replay protection feeding the same reconciliation engine. |

### Honest Limitations

- **Not all patches are automatically executed:** Without the optional Docker sandbox, patches are emitted as `unverified` for local inspection and your existing CI. With the sandbox, only self-contained `python unittest` and `node --test` suites are validated; Rust, browser E2E, and external-dependency tests remain `unverified` pending your CI.
- **External providers are not free and not private:** Model providers bill your account directly and receive filtered diffs/excerpts once you explicitly opt a repository into `external_processing_approved = true`.
- **Agent sessions are not auto-woken:** An unopened coding-agent session cannot automatically apply findings; PRKit persists pending findings in SQLite for your next session.

---

## Develop alpha

[Run a verified Python CLI build](docs/develop-alpha.md) from a JSON assignment, or test a local script in a pinned offline container. The optional DeepSeek route requires explicit approval. See the [evidence and open gates](docs/develop-evidence.md) before use.

## Documentation

**Development roadmap** — PRKit is expanding from independent review to persistent, user-directed software development. The following links describe agreed goals and planned work. The feature matrix above describes the current release.

- [Product vision and 30 acceptance examples](VISION.md)
- [Development architecture and agent coordination](docs/development-pipeline-design.md)
- [Harnesses, external access and spending approvals](docs/execution-and-approvals.md)
- [Implementation backlog and first assignment](docs/implementation-plan.md)

**Current release** — Use these guides for the commands and configuration available today.

- [Quickstart](docs/quickstart.md)
- [Configuration Reference](docs/configuration.md)
- [CLI & JSON Contract](docs/cli-and-json.md)
- [Model Adapters](docs/model-adapters.md)
- [Agent Integration Recipes](docs/agent-integrations.md)
- [Security & Privacy Threat Model](docs/security-and-privacy.md)
- [Optional Distributed Runners](docs/runners.md)
- [Synthetic Benchmark](docs/benchmark.md)
- [Troubleshooting](docs/troubleshooting.md)
- [Release Checklist](docs/release-checklist.md)

## License

Licensed under the [Apache License, Version 2.0](LICENSE). See [NOTICE](NOTICE) and [PROVENANCE.md](PROVENANCE.md).
