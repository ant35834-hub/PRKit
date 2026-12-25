# Quickstart (Review-Only)

This guide takes you from zero to your first independent AI peer review in under five minutes on a single laptop — without Docker, WSL, self-hosted runners, or editing `.github/workflows`.

## Prerequisites (separate from setup time)

- Python 3.11+ and Git installed locally.
- An existing GitHub repository with a GitHub App installation token (recommended: read-only `metadata`, `contents`, `pull_requests`) or a scoped token in `GITHUB_TOKEN`.
- At least one supported model API key (OpenAI, OpenRouter, Anthropic, OpenCode Go) or a local OpenAI-compatible server.

## Step 1 — Install the isolated wheel

**Windows (PowerShell):**
```powershell
.\scripts\install.ps1 -Wheel .\dist\prkit-0.1.0-py3-none-any.whl
```

**macOS / Linux:**
```bash
./scripts/install.sh ./dist/prkit-0.1.0-py3-none-any.whl
```

## Step 2 — Run the no-key local demo

```bash
prkit demo
```

Confirm `"local_unittest_passed": true` and `"verified": true`.

## Step 3 — Initialize per-user state & configure a model

```bash
prkit setup
```

Edit `<PRKIT_HOME>/profiles.toml` to point to your chosen model and secret reference (e.g. `env:OPENAI_API_KEY` or `store:my_api_key`), and enroll your repository in `<PRKIT_HOME>/registry.toml` with `enabled = true` and `external_processing_approved = true` (required for cloud providers).

## Step 4 — Initialize your repository

```bash
cd /path/to/your-repo
prkit init --dry-run
prkit init
prkit doctor
```

Review-only `prkit init` creates `.prkit/project.toml` using your actual default branch and existing docs. It never edits `.github/workflows`. Re-running `prkit init` produces no diff.

## Step 5 — Run or poll a review and decide findings

```bash
# Preview eligible PRs without spending tokens
prkit service run-once --dry-run

# Or start an initial review for a specific ready PR
prkit review start --pr 12 --json

# Inspect and apply
prkit review list --pr 12 --json
prkit review show --pr 12 --finding F-sec-1 --json
prkit review accept --pr 12 --finding F-sec-1 --apply
prkit review verify --pr 12 --json
```

## Upgrade, Rollback, and Removal

- **Upgrade:** Re-run `install.ps1 -Wheel <new.whl>` or `install.sh <new.whl>`. Your SQLite state, registry, profiles, and secrets are preserved.
- **Rollback:** Re-run the installer with the previous wheel.
- **Uninstall:** Run `install.ps1 -Uninstall` or `install.sh --uninstall`. Repository files and CI workflows are untouched.
