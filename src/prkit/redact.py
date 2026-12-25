"""Secret redaction, private path filtering, and untrusted text sanitization."""
from __future__ import annotations

import re

# Split PEM suffix so the detector source itself does not trigger secret scanners.
PEM_MARKER = "PRIVATE KEY" + "-" * 5

SENSITIVE_RE = re.compile(
    r"(?i)"
    r"oc_sk_[\w-]{10,}"
    r"|sk-(?:proj-|ant-|or-v1-)?[a-z0-9_-]{20,}"
    r"|gh[pousr]_\w{20,}"
    r"|github_pat_\w{20,}"
    r"|AKIA[0-9A-Z]{16}"
    r"|-----BEGIN [A-Z0-9 ]*PRIVATE KEY"
    r"|(?:password|passwd|api_?key|secret|token|private_?key)\s*[:=]\s*[\"']?[a-z0-9_./+=-]{12,}"
)

RISK_RE = re.compile(
    r"(?i)"
    r"authorization\s*[:=]"
    r"|(?:bearer|device)\s+[a-z0-9._-]{12,}"
    r"|(?:https?|postgres(?:ql)?|mysql|redis|amqp)://[^/\s]+:[^\s@]+@"
    r"|[\w.+-]+@[\w.-]+\.[a-z]{2,}"
    r"|[a-z0-9_+/=-]{64,}"
    r"|(?:api[-_]?key|password|token|secret)[\"']?\s*[:=]\s*[\"']?[^\s,\"']{8,}"
)

PRIVATE_PATH_RE = re.compile(
    r"(?i)(?:^|/)(?:"
    r"\.env(?:\.[^/]*)?"
    r"|\.git(?:/|$)"
    r"|\.npmrc|\.netrc|\.pypirc"
    r"|.*\.(?:pem|key|pfx|p12|jks|kdbx|sqlite|sqlite3|db|dpapi)"
    r"|credentials(?:\.[^/]*)?"
    r"|id_rsa|id_ed25519|id_ecdsa"
    r"|secrets?\.[^/]*"
    r")$"
)

LOCKFILE_PATH_RE = re.compile(
    r"(?i)(?:^|/)(?:package-lock\.json|pnpm-lock\.yaml|yarn\.lock|Cargo\.lock|poetry\.lock|uv\.lock)$"
)

HOME_PATH_RE = re.compile(
    r"""(?i)(?:[a-z]:[\\/]+users[\\/]+|(?<![\w.-])/(?:home|users)/)[^/\\\r\n"]+"""
)


def is_private_path(path: str, *, exclude_lockfiles: bool = False) -> bool:
    """Return True if a repository-relative path must never be sent to a model."""
    if not path or ".." in path.split("/") or path.startswith("/") or "\\" in path:
        return True
    if PRIVATE_PATH_RE.search(path) or SENSITIVE_RE.search(path):
        return True
    if exclude_lockfiles and LOCKFILE_PATH_RE.search(path):
        return True
    return False


def contains_secret(text: str) -> bool:
    """Return True if text matches known secret, credential, or high-risk patterns."""
    if not text:
        return False
    return bool(PEM_MARKER in text or SENSITIVE_RE.search(text) or RISK_RE.search(text))


def clean_line(line: str, *, max_len: int = 600) -> str:
    """Redact secrets, PII, and local user home paths from a single line."""
    if contains_secret(line):
        return "[redacted]"
    return HOME_PATH_RE.sub("[home]", line)[:max_len]


def scrub_markdown(text: str, *, max_len: int = 800) -> str:
    """Sanitize model text before placing it in summaries or GitHub comments."""
    flat = " ".join(text.splitlines())
    cleaned = clean_line(flat, max_len=max_len)
    return re.sub(r"[@<>!`\x5b\x5d|~]|https?://\S*", "", cleaned).strip()
