# Optional Distributed Self-Hosted Testing (`[runners]`)

The runners module is an **optional companion addon** that works independently of the AI reviewer (zero model credentials required). You do not need this module to use PRKit's AI code reviewer.

## Host Setup & Diagnostics

Run read-only diagnostics first:

```bash
prkit doctor --host --json
```

Preview a reversible host registration plan:

```bash
prkit host add --platforms windows,wsl --pool local --dry-run
```

- **Repository vs. Organization scope:** Repository-scoped runners serve only their own repository — a shared label alone cannot enroll another repository. For multi-repo sharing on personal hardware, either use an organization runner group limited to trusted repositories or create separate dedicated registrations with isolated `_work` directories and caches. Never copy `.runner` or `.credentials`.
- **Host capacity:** Default to 1 Windows slot and 1 Linux/WSL slot per physical PC, with unique `COMPOSE_PROJECT_NAME` and cache namespaces per repository/suite. Never globally prune Docker.
- **Network & VPNs:** `prkit doctor --host` checks DNS and HTTPS reachability to GitHub, PyPI, and npm under the current identity without altering VPNs or machine-wide DNS. Keep WSL NAT and mirrored networking distinct.

## Project Suite Manifest (`.prkit/project.toml`)

```toml
schema = 1
base = "main"
pool = "local"

[[suite]]
id = "unit"
os = "linux"
entry = "ci/unit.sh"
timeout_minutes = 15

[[suite]]
id = "e2e"
os = "linux"
entry = "ci/e2e.sh"
kind = "e2e"
requires = ["docker"]
timeout_minutes = 25
```

Validation enforces unique IDs, safe relative paths, allowed script interpreters (`.sh`, `.ps1`, `.py`), positive integer timeouts (`>= 1` min), existing script files, and at least one genuine `kind = "e2e"` suite.

Generate a hardened parallel GitHub Actions workflow preview:

```bash
prkit init --runners --pool local --dry-run --generate-workflow
```

Generated workflows pin `actions/checkout` by full commit SHA, set `permissions: { contents: read }`, disable `persist-credentials`, cancel superseded runs per PR only, and run suites in parallel.

## Security Boundary for Persistent Hosts

Persistent personal machines are **only** for explicitly trusted contributors and code. Never run untrusted public fork PRs on persistent personal hosts, and never use `pull_request_target` to execute PR code. Keep PRKit coordinator credentials outside runner service accounts and user profiles.
