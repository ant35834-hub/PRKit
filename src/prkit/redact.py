"""Span-level secret redaction, private path filtering, and untrusted text sanitization.

Security invariants:
- Replaces only secret spans (`[redacted]`) rather than destroying entire code lines,
  and does not truncate arbitrary long source lines.
- Blocks actual credential/secret files (`.env`, `*.pem`, `*.key`, `credentials.json`,
  `.aws/`, `.ssh/`, `kubeconfig`, `*.tfvars`, etc.) without false-positiving on source
  code files like `credentials.rs` or `auth_token.ts`.
- Detects real PEM private key blocks (`-----BEGIN ... PRIVATE KEY-----` with key material)
  without dropping source files that merely reference the string `-----BEGIN` in a regex.
"""
from __future__ import annotations

import re
from pathlib import Path

# Split PEM suffix so the detector source itself does not trigger secret scanners.
PEM_MARKER = "PRIVATE KEY" + "-" * 5

# Actual PEM private key block (header + base64 body) — avoids false positives on code string literals
PEM_BLOCK_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\r\n]+[A-Za-z0-9+/=\r\n]{32,}"
)

SENSITIVE_RE = re.compile(
    r"(?i)"
    r"oc_sk_[\w-]{10,}"
    r"|sk-(?:proj-|ant-|or-v1-|live-|test-)?[a-z0-9_-]{20,}"
    r"|sk_(?:live|test)_[a-z0-9]{16,}"
    r"|rk_(?:live|test)_[a-z0-9]{16,}"
    r"|whsec_[a-z0-9]{16,}"
    r"|gh[pousr]_\w{20,}"
    r"|github_pat_\w{20,}"
    r"|hf_[a-z0-9]{20,}"
    r"|npm_[a-z0-9]{20,}"
    r"|SG\.[a-z0-9_-]{16,}\.[a-z0-9_-]{16,}"
    r"|xox[baprs]-[a-z0-9-]{16,}"
    r"|AKIA[0-9A-Z]{16}"
    r"|AIza[0-9A-Za-z_-]{35}"
    r"|eyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"
    r"|-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"
    r"|((?:password|passwd|api_?key|secret|token|private_?key)\s*[:=]\s*[\"']?)([a-z0-9_./+=-]{12,})"
)

RISK_RE = re.compile(
    r"(?i)"
    r"(authorization\s*[:=]\s*[\"']?)([^\s,\"']{12,})"
    r"|((?:bearer|device)\s+)([a-z0-9._-]{12,})"
    r"|((?:https?|postgres(?:ql)?|mysql|redis|amqp)://[^/\s:]+:)([^\s@]+)(@)"
    r"|((?:api[-_]?key|password|token|secret)[\"']?\s*[:=]\s*[\"']?)([^\s,\"']{12,})"
)

_IDENTIFIER_ONLY_RE = re.compile(r"^[a-z_]+$")


def _looks_like_unquoted_identifier(prefix: str, value: str) -> bool:
    """Avoid redacting bare variable/function names like `password = get_user_password`."""
    if prefix.rstrip().endswith(('"', "'")):
        return False
    return bool(_IDENTIFIER_ONLY_RE.fullmatch(value))

EMAIL_RE = re.compile(r"\b[\w.+-]+@[\w.-]+\.[a-z]{2,}\b", re.IGNORECASE)

CODE_SOURCE_EXTS = frozenset({
    ".py", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx",
    ".rs", ".go", ".java", ".kt", ".c", ".h", ".cpp", ".hpp",
    ".cs", ".rb", ".php", ".swift", ".scala", ".zig", ".vue", ".svelte", ".astro",
})

PRIVATE_PATH_RE = re.compile(
    r"(?i)(?:^|/)(?:"
    r"\.env(?:\.[^/]*)?"
    r"|[^/]+\.env"
    r"|\.git(?:/|$)"
    r"|\.aws(?:/|$)"
    r"|\.ssh(?:/|$)"
    r"|\.docker/config\.json"
    r"|kubeconfig(?:\.[^/]*)?"
    r"|\.pgpass|\.netrc|\.npmrc|\.pypirc"
    r"|.*\.(?:pem|key|pfx|p12|jks|kdbx|keystore|sqlite|sqlite3|db|dpapi|tfvars|secret)"
    r"|id_rsa|id_ed25519|id_ecdsa"
    r"|secrets?\.(?:json|yaml|yml|toml|txt|env|ini|cfg|conf)"
    r"|credentials(?:\.(?:json|yaml|yml|toml|txt|env|ini|cfg|conf|xml))?"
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
    if exclude_lockfiles and LOCKFILE_PATH_RE.search(path):
        return True
    if SENSITIVE_RE.search(path):
        return True
    # Source code files (e.g. commands/credentials.rs) are not secret data files unless
    # they live inside .aws/, .ssh/, .git/ or match sensitive extensions.
    ext = Path(path).suffix.lower()
    if ext in CODE_SOURCE_EXTS and not re.search(r"(?i)(?:^|/)\.(?:aws|ssh|git)(?:/|$)", path):
        return False
    if PRIVATE_PATH_RE.search(path):
        return True
    return False


def contains_pem_private_key(text: str) -> bool:
    """Return True only when text contains an actual PEM private key block (header + body)."""
    if not text or PEM_MARKER not in text:
        return False
    return bool(PEM_BLOCK_RE.search(text))


def contains_secret(text: str) -> bool:
    """Return True if text matches known secret, credential, or high-risk patterns."""
    if not text:
        return False
    if contains_pem_private_key(text):
        return True
    for m in SENSITIVE_RE.finditer(text):
        if m.group(1) and m.group(2) and _looks_like_unquoted_identifier(m.group(1), m.group(2)):
            continue
        return True
    for m in RISK_RE.finditer(text):
        if m.group(8) and m.group(9) and _looks_like_unquoted_identifier(m.group(8), m.group(9)):
            continue
        if m.group(1) and m.group(2) and _looks_like_unquoted_identifier(m.group(1), m.group(2)):
            continue
        return True
    return False


def redact_text(text: str) -> str:
    """Mask only secret spans and local user home paths while preserving surrounding code."""
    if not text:
        return ""
    out = PEM_BLOCK_RE.sub("[redacted-pem]", text)

    def _mask_sensitive(m: re.Match[str]) -> str:
        if m.group(1) and m.group(2):
            if _looks_like_unquoted_identifier(m.group(1), m.group(2)):
                return m.group(0)
            return f"{m.group(1)}[redacted]"
        return "[redacted]"

    def _mask_risk(m: re.Match[str]) -> str:
        if m.group(1) and m.group(2):
            if _looks_like_unquoted_identifier(m.group(1), m.group(2)):
                return m.group(0)
            return f"{m.group(1)}[redacted]"
        if m.group(3) and m.group(4):
            return f"{m.group(3)}[redacted]"
        if m.group(5) and m.group(6) and m.group(7):
            return f"{m.group(5)}[redacted]{m.group(7)}"
        if m.group(8) and m.group(9):
            if _looks_like_unquoted_identifier(m.group(8), m.group(9)):
                return m.group(0)
            return f"{m.group(8)}[redacted]"
        return "[redacted]"

    out = SENSITIVE_RE.sub(_mask_sensitive, out)
    out = RISK_RE.sub(_mask_risk, out)
    out = EMAIL_RE.sub("[redacted]", out)
    out = HOME_PATH_RE.sub("[home]", out)
    return out


def clean_line(line: str, *, max_len: int | None = None) -> str:
    """Span-redact secrets and local home paths from a line without truncating unless requested."""
    cleaned = redact_text(line)
    if max_len is not None and max_len > 0:
        return cleaned[:max_len]
    return cleaned


def scrub_markdown(text: str, *, max_len: int | None = None) -> str:
    """Sanitize model text before placing it in summaries or GitHub comments."""
    flat = " ".join(text.splitlines())
    cleaned = clean_line(flat, max_len=max_len)
    return re.sub(r"[@<>!`\x5b\x5d|~]|https?://\S*", "", cleaned).strip()
