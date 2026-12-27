# Configuration Reference

**Version boundary** — This page describes the current review and audit settings. The [planned spending policy](execution-and-approvals.md#money) introduces a finite project total, explicit approval by default and optional bounded automatic approval. The existing per-PR and audit settings alone cannot enforce that policy. No new settings in the design are active yet.

PRKit separates **operator-controlled configuration** (in `PRKIT_HOME`) from **repository-local configuration** (in `.prkit/`).

## 1. Operator Registry (`<PRKIT_HOME>/registry.toml`)

Controls which repositories PRKit is authorized to review, their budgets, and privacy policies. Unknown repositories default to **disabled**.

```toml
schema = 1

[[repos]]
host = "github.com"
installation_id = 123456
repo_id = 987654321
full_name = "owner/my-app"
enabled = true
allowed_bases = ["main"]
external_processing_approved = true
allow_forks = false
publish_github_summary = false
max_usd_per_pr = 2.0
max_tokens_per_pr = 250000
sandbox_enabled = false         # Post-patch validation sandbox (default off)
agent_sandbox_enabled = true    # In-loop agentic_sandbox container execution (default on)
max_auto_rounds = 1             # 1 = single initial round; >1 enables push re-reviews up to limit
denied_paths = ["secrets/**"]   # Folders/globs models can never read, search, or write
token_ref = "env:GITHUB_TOKEN"
# Optional CI verification contract:
# ci_workflow = "ci.yml"
# required_jobs = ["unit", "e2e"]
```

- **Keyed by `(host, installation_id, repo_id)`:** Repository renames or transfers are detected and rejected until the operator updates the registry.
- **Secret references:** Use `env:VAR`, `store:NAME` (OS-protected DPAPI / mode-0600 store), or `file:/abs/path`. Never put raw secrets in TOML files.

## 2. Model Routing (`<PRKIT_HOME>/profiles.toml`)

The single place where model IDs, adapters, endpoints, effort levels (`low`, `medium`, `high`, `max`), and pinned sandbox images live. Changing models requires zero repository or workflow edits.

Supported adapters: `openai`, `openrouter`, `anthropic`, `gemini`, `opencode_go`, `openai_compatible` (any `https://` or loopback OpenAI-compatible API), `local` (loopback only unless `allow_remote_private = true`), and `mock`.

```toml
effort = "high"
workers = 3
timeout = 420
cooldown = 300
max_tokens = 16384
strict_precision = false
# Optional context & lookup bounds (defaults shown):
lookup_lines = 85
max_lookups = 8
lookup_max_chars = 24000
diff_max_chars = 120000
lookup_rounds = 1

[roles]
security = "standard"
integration = "standard"
recovery = "standard"

[[standard]]
name = "primary-openai"
adapter = "openai"
model = "gpt-5.4"
api_key_ref = "env:OPENAI_API_KEY"
input_cost_per_mtok = 2.5
output_cost_per_mtok = 10.0

[[standard]]
name = "fallback-openrouter"
adapter = "openrouter"
model = "deepseek/deepseek-r1"
endpoint = "provider-slug"
reported = "ProviderName"
api_key_ref = "store:openrouter_api_key"
```

## 3. Project Manifest (`.prkit/project.toml`)

Always read from the **trusted base branch** during a PR review. A PR can propose manifest changes for future PRs, but cannot weaken rules or authorize itself.

```toml
schema = 1
base = "main"
review_profile = "standard"
automatic_roles = ["security", "integration"]
recovery_paths = ["migrations/**", "src/sync/**"]

[guides]
security = ["SECURITY.md"]
integration = ["README.md"]
```

Larger guide maps can live in `.prkit/guides.toml`. Operators without repository write access can omit `.prkit/project.toml` entirely and rely on default role guides.

## 4. Custom Agents & Codebase Audits (`[agents.<name>]` and `[audit]`)

Define arbitrary specialist agents in `.prkit/project.toml` with their own role, goal, instructions, documentation (`guides`), code scopes (`paths` / `exclude_paths`), `effort` (`low`/`medium`/`high`/`max`), and route `profile`. These definitions apply to **both** PR reviews (via `pr_trigger = "always" | "paths" | "manual"`) and read-only codebase audits (`prkit audit run`).

```toml
denied_paths = ["private/**"]   # Repo-wide hard-deny list (unioned with registry denied_paths)
agent_sandbox_enabled = true    # Separate toggle for agentic_sandbox test execution (default true)

[audit]
schedule_utc = "02:00"
report_dir = "audits"
report_filename_format = "{day:02d}-{month:02d}-{year}-codebase-audit.md"
agents = ["backend", "frontend"]
max_usd_per_audit = 0.0         # 0 = unlimited
max_tokens_per_audit = 0        # 0 = unlimited
max_files_per_agent = 0         # 0 = unlimited
max_chars_per_agent = 0         # 0 = default 120,000-char inline cap
lookup_rounds = 2
guide_max_chars = 0             # 0 = unlimited

[agents.backend]
role = "Backend & Security Auditor"
goal = "Find auth leaks, race conditions, and data integrity bugs."
instructions = "Verify tenant boundaries and check error handling."
effort = "max"
profile = "standard"
mode = "agentic_sandbox"        # fast_diff | agentic_sandbox
max_turns = 8
sandbox_enabled = true
test_profiles = ["unit"]
guides = ["docs/architecture.md", "SECURITY.md"]
paths = ["server/**", "api/**"] # Writable in sandbox; other non-denied files stay read-only
exclude_paths = ["**/*.test.*"]
denied_paths = ["server/legacy-keys/**"]
pr_trigger = "paths"
audit_enabled = true
max_findings = 10

[test_profiles.unit]
command = ["python", "-B", "-m", "unittest"]
image = "python:3.12-slim@sha256:<64-hex>"
timeout_s = 300
```

Run a read-only audit, inspect findings, and explicitly approve/apply, modify, or reject patches:

```bash
prkit audit run --approve-external
prkit audit list --audit latest --json
prkit audit show --audit latest --finding A-backend-1 --json
prkit audit accept --audit latest --finding A-backend-1 --apply
prkit audit reject --audit latest --finding A-backend-2 --reason "False positive"
prkit audit schedule --time 02:00 --json
```

## Session caching and long reviews

Leave `context_window` unset for automatic discovery. After a successful call PRKit reads the limit from the response or queries model metadata on the same provider. OpenRouter uses the pinned endpoint tag or serving provider before consulting the model catalog. Other adapters read Anthropic and Gemini model details, OpenCode Go limits, OpenAI model details, and compatible model catalogs. Local servers can also expose active limits via Ollama, LM Studio or llama.cpp.

PRKit caches resolved limits per router, route, model and serving provider for 15 minutes. If no positive input limit is available, PRKit assumes **1,000,000 tokens** and retries discovery after 60 seconds. This assumption may exceed the real window of a smaller model. To override discovery, set `context_window` to a positive integer in that route. Remove any old explicit 128000 setting to use discovery.

The default `compact_at = 0.55` triggers at 576,716 tokens for a 1,048,576-token endpoint and 550,000 tokens for the fallback. Set it to zero to disable summary calls. This threshold controls input history, independently of the output and reasoning budget. Compaction cannot shrink an oversized initial prompt.

The explicit synthetic provider test reports `context_window`, `context_source` (configured, response, metadata or fallback) and `compact_after`. Metadata requests contain no prompts. The synthetic inference itself may be billable.

An agent can request a paid summary after at least four tool turns and at most once per four further turns. This uses the review profile, approval rules and session. The summary includes facts, inspected files, candidate findings and open questions. The original prefix, explicit candidate evidence and two newest raw turns stay available. The agent can retrieve archived tool exchanges by turn using recall until the review ends. Invalid structured summaries or summaries larger than the replaced history leave the raw history in place. Summary calls count toward reported attempts, tokens and cost.

Each session prefers its last successful route. An unpinned OpenRouter route requests the last downstream provider first and allows failover. Explicit provider restrictions remain in force. A pinned endpoint returning HTTP 404 enters a 30-minute cooldown. Run prkit doctor to see active warnings without a paid call. An explicit prkit provider test --route NAME --role ROLE --synthetic --approve-external probes that route even during cooldown and clears the warning upon success.

## Container-only agent tests

Read-only review, tool lookups and in-memory edits work without Docker. Running agent commands or validating proposed tests requires Docker or Podman and a locally available image pinned by digest under [images] or in the test profile. PRKit never pulls an image or runs agent commands in a temporary host directory. Missing prerequisites leave validation unverified. An agentic review can still propose a patch for manual testing.
