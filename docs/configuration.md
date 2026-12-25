# Configuration Reference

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
sandbox_enabled = false
token_ref = "env:GITHUB_TOKEN"
# Optional CI verification contract:
# ci_workflow = "ci.yml"
# required_jobs = ["unit", "e2e"]
```

- **Keyed by `(host, installation_id, repo_id)`:** Repository renames or transfers are detected and rejected until the operator updates the registry.
- **Secret references:** Use `env:VAR`, `store:NAME` (OS-protected DPAPI / mode-0600 store), or `file:/abs/path`. Never put raw secrets in TOML files.

## 2. Model Routing (`<PRKIT_HOME>/profiles.toml`)

The single place where model IDs, adapters, endpoints, and pinned sandbox images live. Changing models requires zero repository or workflow edits.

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
