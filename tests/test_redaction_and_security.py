"""Security, redaction, path safety, lookup bounds, and webhook tests."""
from __future__ import annotations

import hashlib
import hmac
import json

import pytest

from prkit.errors import PatchError
from prkit.github import verify_webhook_signature
from prkit.patches import build_patch, is_safe_patch_path
from prkit.redact import PEM_MARKER, clean_line, is_private_path, scrub_markdown
from prkit.roles import prepare_diff, safe_lookup


def test_redaction_of_secrets_emails_and_home_paths():
    assert clean_line("token=1234567890abcdef") == "token=[redacted]"
    assert clean_line("Error for user@example.org") == "Error for [redacted]"
    assert "abcdefghijklmnop" not in clean_line("Authorization: Bearer abcdefghijklmnop")
    assert "[redacted]" in clean_line("Authorization: Bearer abcdefghijklmnop")
    assert clean_line(r"C:\Users\alice\proj\app.py") == r"[home]\proj\app.py"
    assert clean_line("/home/alice/proj/app.py") == "[home]/proj/app.py"
    assert clean_line("/Users/Alice Smith/app.py") == "[home]/app.py"
    assert clean_line("src/users/profile.py") == "src/users/profile.py"


def test_private_paths_and_pem_excluded_from_diff():
    assert is_private_path(".env")
    assert is_private_path("config/.env.production")
    assert is_private_path("keys/server.pem")
    assert is_private_path("../escape.py")
    assert not is_private_path("src/app.py")

    files = [
        {"filename": ".env", "patch": "@@ -0,0 +1 @@\n+API_KEY=secret1234567890"},
        {"filename": "key.py", "patch": "@@ -0,0 +1 @@\n+-----BEGIN " + PEM_MARKER},
        {"filename": "src/app.py", "patch": "@@ -1,1 +1,1 @@\n-x = 1\n+x = 2"},
    ]
    diff_text, allowed, omitted = prepare_diff(files)
    assert "src/app.py" in diff_text
    assert ".env" in omitted
    assert "key.py" in omitted
    assert ("src/app.py", 1) in allowed


def test_safe_lookup_handles_malformed_requests_without_crashing():
    source = {"src/a.py": ["line1", "line2", "line3"], "empty.py": []}
    for bad_line in (None, "1-5", {}, [], True, 1.5, "9" * 500):
        res = json.loads(safe_lookup(source, [{"file": "src/a.py", "line": bad_line}, {"file": "src/a.py", "line": "2"}]))
        assert res == {"src/a.py:2": ["line2", "line3"]}
    assert json.loads(safe_lookup(source, [{"file": "../secret.key"}])) == {}
    assert json.loads(safe_lookup(source, [{"file": "empty.py"}])) == {}


def test_patch_path_traversal_and_sensitive_workflow_blocked():
    for bad in (
        "../escape.py",
        "/etc/passwd",
        "C:/Windows/win.ini",
        ".git/config",
        ".github/workflows/ci.yml",
        ".prkit/project.toml",
        "AGENTS.md",
        "src/con.py",
    ):
        assert not is_safe_patch_path(bad), f"Expected {bad} to be rejected"

    source = {"src/app.py": "def f():\n    return 1\n"}
    with pytest.raises(PatchError):
        build_patch(source, [{"path": ".github/workflows/ci.yml", "old": "", "new": "name: evil"}])
    with pytest.raises(PatchError):
        build_patch(source, [{"path": "src/app.py", "old": "return 1", "new": "api_key='sk-123456789012345678901234'"}])
    with pytest.raises(PatchError):
        # Empty old only allowed for new test files
        build_patch(source, [{"path": "src/new_module.py", "old": "", "new": "x = 1\n"}])


def test_webhook_hmac_verification():
    secret = "whsec_test_secret"
    payload = b'{"action":"opened"}'
    good_sig = "sha256=" + hmac.new(secret.encode(), payload, hashlib.sha256).hexdigest()
    assert verify_webhook_signature(secret, payload, good_sig)
    assert not verify_webhook_signature(secret, payload, "sha256=deadbeef")
    assert not verify_webhook_signature(secret, payload + b" ", good_sig)
    assert scrub_markdown("Click https://evil.example @everyone `code`") == "Click  everyone code"
