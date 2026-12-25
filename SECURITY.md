# Security Policy

## Threat Model Summary

PRKit is designed around strict least privilege and local-first custody:

1. **Untrusted PR content:** All PR diffs, source files, commit messages, PR comments, and CI logs are treated strictly as untrusted data. Models are never given shell, network, GitHub token, or repository write access.
2. **Base-branch trust boundary:** `.prkit/project.toml` and `.prkit/guides.toml` are always loaded from the trusted base branch for an active PR. A PR cannot authorize itself, lower requirements, alter model endpoints, or inject commands.
3. **Default-deny repository enrollment:** Unknown repositories are disabled by default. Fork PRs are blocked by default unless explicitly opted in by the operator.
4. **Secret protection:** Private paths (`.env*`, `*.pem`, `*.key`, `credentials*`, etc.) and secret patterns are redacted or excluded before diffs leave the machine. Secrets are stored in OS-protected storage (Windows DPAPI or mode-`0600` POSIX files) or environment variables — never in Git, manifests, or logs.
5. **Safe patch application:** Automatic application rejects path traversal, symlinks, binary files, `.github/workflows/`, `.prkit/`, and `AGENTS.md`. Patches are verified by SHA-256 digest and dry-run in an isolated Git index before touching the working tree.

## Reporting a Vulnerability

Please report security vulnerabilities privately via GitHub Security Advisories on this repository rather than opening a public issue. Include reproduction steps, affected version, and impact. We will acknowledge reports within 72 hours.
