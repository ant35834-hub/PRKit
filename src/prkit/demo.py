"""No-key local golden-path demonstration for PRKit.

Creates a self-contained fictional application ("LedgerBook") in a temporary
git repository with two seeded defects:
  1. Security: account recovery exposes another account's private record.
  2. Integration: a response schema change breaks older v1 API clients.
And one intentional false positive to demonstrate evidence-based rejection.

Runs the full ReviewEngine pipeline (parallel specialist roles, SQLite state,
patch generation, digest verification, accept --apply, modify + resolve,
reject, verify, and real `unittest` execution) with zero API keys, zero Docker,
and zero CI YAML edits.
"""
from __future__ import annotations

import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

from prkit.config import ProfilesConfig, RepoEnrollment, parse_profiles, render_default_profiles_toml
from prkit.engine import ReviewEngine
from prkit.github import GitHubClient, HttpResponse
from prkit.providers import ProviderRouter
from prkit.state import StateStore

BASE_ACCOUNTS_PY = """\"\"\"Fictional LedgerBook account recovery module.\"\"\"

ACCOUNTS = {
    "acct-1": {"owner": "alice", "email": "alice@example.invalid", "balance_cents": 4200},
    "acct-2": {"owner": "bob", "email": "bob@example.invalid", "balance_cents": 9900},
}


def get_account_for_recovery(requester_id: str, target_id: str) -> dict:
    if requester_id != target_id:
        raise PermissionError("forbidden")
    return dict(ACCOUNTS[target_id])
"""

PR_ACCOUNTS_PY = """\"\"\"Fictional LedgerBook account recovery module.\"\"\"

ACCOUNTS = {
    "acct-1": {"owner": "alice", "email": "alice@example.invalid", "balance_cents": 4200},
    "acct-2": {"owner": "bob", "email": "bob@example.invalid", "balance_cents": 9900},
}


def get_account_for_recovery(requester_id: str, target_id: str, recovery_token: str = "") -> dict:
    # Bug: any non-empty recovery_token bypasses owner check and returns another account's data.
    if recovery_token or requester_id == target_id:
        return dict(ACCOUNTS[target_id])
    raise PermissionError("forbidden")
"""

BASE_API_PY = """\"\"\"Fictional LedgerBook API serializer.\"\"\"


def serialize_account(account: dict) -> dict:
    return {
        "owner": account["owner"],
        "balance_cents": account["balance_cents"],
    }
"""

PR_API_PY = """\"\"\"Fictional LedgerBook API serializer.\"\"\"


def serialize_account(account: dict) -> dict:
    # Bug: renamed 'balance_cents' to 'balanceCents', breaking v1 clients.
    return {
        "owner": account["owner"],
        "balanceCents": account["balance_cents"],
    }
"""

EXISTING_TEST_PY = """import unittest
from src.accounts import get_account_for_recovery
from src.api import serialize_account


class ExistingBehaviorTest(unittest.TestCase):
    def test_self_recovery_works(self):
        acct = get_account_for_recovery("acct-1", "acct-1")
        self.assertEqual(acct["owner"], "alice")

    def test_v1_client_reads_balance_cents(self):
        payload = serialize_account({"owner": "alice", "balance_cents": 4200})
        self.assertEqual(payload["balance_cents"], 4200)
"""


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return proc.stdout.strip()


def _demo_mock_handler(route, role: str, messages: list[dict[str, str]]) -> dict[str, Any]:
    if role == "security":
        return {
            "diagnosis": "Account recovery bypasses ownership check when any recovery_token is supplied.",
            "findings": [
                {
                    "severity": "high",
                    "path": "src/accounts.py",
                    "line": 12,
                    "evidence": "get_account_for_recovery returns ACCOUNTS[target_id] whenever recovery_token is truthy, allowing acct-2 to read acct-1.",
                    "reproduction": "get_account_for_recovery('acct-2', 'acct-1', recovery_token='any')",
                    "consequence": "Cross-account private record disclosure during recovery.",
                    "proposed_fix": "Require requester_id == target_id regardless of recovery_token.",
                    "edits": [
                        {
                            "path": "src/accounts.py",
                            "old": "    if recovery_token or requester_id == target_id:",
                            "new": "    if requester_id == target_id:",
                        },
                        {
                            "path": "tests/test_account_boundary.py",
                            "old": "",
                            "new": (
                                "import unittest\n"
                                "from src.accounts import get_account_for_recovery\n\n\n"
                                "class AccountBoundaryTest(unittest.TestCase):\n"
                                "    def test_cross_account_recovery_blocked(self):\n"
                                "        with self.assertRaises(PermissionError):\n"
                                "            get_account_for_recovery('acct-2', 'acct-1', recovery_token='tok-123')\n"
                            ),
                        },
                    ],
                },
                {
                    "severity": "low",
                    "path": "src/accounts.py",
                    "line": 4,
                    "evidence": "Intentional synthetic false positive: suggests ACCOUNTS dict is mutated in place.",
                    "reproduction": "Inspect return statement",
                    "consequence": "None; dict() already returns a shallow copy.",
                    "proposed_fix": "No change needed.",
                },
            ],
        }
    if role == "integration":
        return {
            "diagnosis": "serialize_account renamed balance_cents to balanceCents, breaking v1 clients.",
            "findings": [
                {
                    "severity": "high",
                    "path": "src/api.py",
                    "line": 8,
                    "evidence": "serialize_account removed the v1 'balance_cents' key in favor of 'balanceCents'.",
                    "reproduction": "serialize_account({'owner': 'alice', 'balance_cents': 4200})['balance_cents']",
                    "consequence": "Existing v1 clients raise KeyError when reading balance_cents.",
                    "proposed_fix": "Restore balance_cents (or emit both keys for backwards compatibility).",
                    "edits": [
                        {
                            "path": "src/api.py",
                            "old": '        "balanceCents": account["balance_cents"],',
                            "new": '        "balance_cents": account["balance_cents"],',
                        }
                    ],
                }
            ],
        }
    return {"diagnosis": "", "findings": []}


def run_demo(*, keep_dir: Path | None = None) -> dict[str, Any]:
    """Execute the end-to-end golden-path demo and return a structured report."""
    ctx = None if keep_dir else tempfile.TemporaryDirectory(prefix="prkit-demo-")
    work = keep_dir if keep_dir else Path(ctx.name)
    try:
        repo_dir = work / "demo-repo"
        data_dir = work / "prkit-home"
        repo_dir.mkdir(parents=True, exist_ok=True)
        (repo_dir / "src").mkdir(exist_ok=True)
        (repo_dir / "tests").mkdir(exist_ok=True)

        _git(repo_dir, "init", "-b", "main")
        _git(repo_dir, "config", "core.autocrlf", "false")
        _git(repo_dir, "config", "user.name", "PRKit Demo")
        _git(repo_dir, "config", "user.email", "demo@example.invalid")
        _git(repo_dir, "config", "commit.gpgsign", "false")

        (repo_dir / "src" / "__init__.py").write_text("", encoding="utf-8", newline="\n")
        (repo_dir / "src" / "accounts.py").write_text(BASE_ACCOUNTS_PY, encoding="utf-8", newline="\n")
        (repo_dir / "src" / "api.py").write_text(BASE_API_PY, encoding="utf-8", newline="\n")
        (repo_dir / "tests" / "test_existing.py").write_text(EXISTING_TEST_PY, encoding="utf-8", newline="\n")
        _git(repo_dir, "add", ".")
        _git(repo_dir, "commit", "-m", "base: initial LedgerBook app")
        base_sha = _git(repo_dir, "rev-parse", "HEAD")

        _git(repo_dir, "checkout", "-b", "feat/recovery-and-v2-api")
        (repo_dir / "src" / "accounts.py").write_text(PR_ACCOUNTS_PY, encoding="utf-8", newline="\n")
        (repo_dir / "src" / "api.py").write_text(PR_API_PY, encoding="utf-8", newline="\n")
        _git(repo_dir, "add", ".")
        _git(repo_dir, "commit", "-m", "feat: add recovery token and v2 balance field")
        head_sha = _git(repo_dir, "rev-parse", "HEAD")

        # Build synthetic GitHub responses backed by our local repo files
        pr_payload = {
            "number": 12,
            "state": "open",
            "draft": False,
            "changed_files": 2,
            "base": {"ref": "main", "sha": base_sha},
            "head": {"ref": "feat/recovery-and-v2-api", "sha": head_sha, "repo": {"full_name": "demo/ledgerbook"}},
        }
        pr_files = [
            {
                "filename": "src/accounts.py",
                "patch": "@@ -9,4 +9,5 @@\n-def get_account_for_recovery(requester_id: str, target_id: str) -> dict:\n-    if requester_id != target_id:\n-        raise PermissionError(\"forbidden\")\n-    return dict(ACCOUNTS[target_id])\n+def get_account_for_recovery(requester_id: str, target_id: str, recovery_token: str = \"\") -> dict:\n+    if recovery_token or requester_id == target_id:\n+        return dict(ACCOUNTS[target_id])\n+    raise PermissionError(\"forbidden\")",
            },
            {
                "filename": "src/api.py",
                "patch": "@@ -4,5 +4,5 @@\n def serialize_account(account: dict) -> dict:\n     return {\n         \"owner\": account[\"owner\"],\n-        \"balance_cents\": account[\"balance_cents\"],\n+        \"balanceCents\": account[\"balance_cents\"],\n     }",
            },
        ]

        class _DemoGitHub(GitHubClient):
            def get_pr(self, repo: str, pr_number: int) -> dict[str, Any]:
                return pr_payload

            def list_pr_files(self, repo: str, pr_number: int) -> list[dict[str, Any]]:
                return pr_files

            def get_snapshot(self, repo: str, sha: str) -> dict[str, str]:
                if sha == base_sha:
                    return {"src/accounts.py": BASE_ACCOUNTS_PY, "src/api.py": BASE_API_PY}
                return {"src/accounts.py": PR_ACCOUNTS_PY, "src/api.py": PR_API_PY}

            def get_check_runs(self, repo: str, sha: str) -> list[dict[str, Any]]:
                return []  # Intentionally no CI to prove CI-absent transparency

        import tomllib
        profiles: ProfilesConfig = parse_profiles(tomllib.loads(render_default_profiles_toml(include_mock=True)))
        state = StateStore(data_dir / "prkit.sqlite")
        router = ProviderRouter(profiles, state=state, mock_handler=_demo_mock_handler)
        engine = ReviewEngine(data_dir=data_dir, profiles=profiles, state=state, router=router, github=_DemoGitHub())
        enrollment = RepoEnrollment(
            host="github.com",
            installation_id=1,
            repo_id=1001,
            full_name="demo/ledgerbook",
            enabled=True,
            allowed_bases=("main",),
            external_processing_approved=False,
            sandbox_enabled=False,
        )

        # 1. Run initial automatic review (security + integration in parallel)
        round_result = engine.run_review(enrollment, 12, request_id="initial")

        # 2. Primary agent inspects findings:
        #    - Accepts F-sec-1 verbatim with --apply
        #    - Modifies F-int-1 to emit BOTH balance_cents and balanceCents, then resolves it
        #    - Rejects F-sec-2 (false positive) with concrete reason
        accept_res = engine.decide_finding(
            enrollment, 12, "F-sec-1", action="accept", apply_patch=True, repo_dir=repo_dir, actor="primary-agent"
        )
        modify_res = engine.decide_finding(
            enrollment, 12, "F-int-1", action="modify",
            reason="Keep both balance_cents (v1) and balanceCents (v2) during migration",
            actor="primary-agent",
        )
        # Primary agent applies its own adapted edit for F-int-1
        (repo_dir / "src" / "api.py").write_text(
            '"""Fictional LedgerBook API serializer."""\n\n\n'
            "def serialize_account(account: dict) -> dict:\n"
            "    return {\n"
            '        "owner": account["owner"],\n'
            '        "balance_cents": account["balance_cents"],\n'
            '        "balanceCents": account["balance_cents"],\n'
            "    }\n",
            encoding="utf-8",
            newline="\n",
        )
        resolve_res = engine.decide_finding(
            enrollment, 12, "F-int-1", action="resolve",
            evidence="Preserved v1 balance_cents alongside v2 balanceCents and verified unittest",
            actor="primary-agent",
        )
        reject_res = engine.decide_finding(
            enrollment, 12, "F-sec-2", action="reject",
            reason="False positive: dict(ACCOUNTS[target_id]) already returns a copy",
            actor="primary-agent",
        )

        # 3. Run real local unittest suite (including the reviewer-generated regression test!)
        test_proc = subprocess.run(
            [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-v"],
            cwd=str(repo_dir),
            capture_output=True,
            text=True,
            timeout=30,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )

        # 4. Run PRKit verification (reports CI unavailable honestly, review verified)
        verify_res = engine.verify(enrollment, 12)

        return {
            "mode": "synthetic-offline-demo",
            "note": "Uses deterministic local mock reviewer (zero API keys, zero Docker, zero CI edits). Scripted findings are not live model performance.",
            "round_state": round_result["state"],
            "findings_count": len(round_result["findings"]),
            "dispositions": {
                "F-sec-1": {"decision": accept_res["finding"]["decision"], "applied": accept_res["apply"]["applied"], "files": accept_res["apply"]["files"]},
                "F-int-1": {"decision": resolve_res["finding"]["decision"], "resolution": resolve_res["finding"]["resolution"], "modified_first": modify_res["finding"]["decision"] == "modify"},
                "F-sec-2": {"decision": reject_res["finding"]["decision"], "resolution": reject_res["finding"]["resolution"]},
            },
            "local_unittest_exit_code": test_proc.returncode,
            "local_unittest_passed": test_proc.returncode == 0,
            "verify": verify_res,
        }
    finally:
        if ctx is not None:
            ctx.cleanup()
