"""Reproducible public synthetic benchmark for PRKit reviewers.

Design rules:
- Immutable fixture set with seeded defects AND clean controls.
- Answer keys and independent oracle tests are kept strictly out of model context.
- Clearly separates offline deterministic orchestration mode from opt-in live-model
  evaluation. Never presents mocked output as live model superiority.
- Computes counts, denominators, recall, precision, false-positive rate on clean
  controls, patch application rate, oracle pass rate, fail-before/pass-after rate,
  latency (median & p95), tokens, and cost (marking unavailable cost as None/unknown).
"""
from __future__ import annotations

import statistics
import subprocess
import sys
import tempfile
import time
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from prkit import SCHEMA_VERSION
from prkit.config import ProfilesConfig, parse_profiles, render_default_profiles_toml
from prkit.patches import PatchError, build_patch
from prkit.providers import ProviderRouter
from prkit.roles import build_messages, prepare_diff

BENCHMARK_REVISION = "synthetic-v1.0"


@dataclass(frozen=True)
class BenchmarkCase:
    id: str
    category: str
    role: str
    is_defect: bool
    expect_patch: bool
    file_path: str
    base_code: str
    pr_code: str
    patch_text: str
    # Independent oracle test (NEVER sent to model)
    oracle_test_code: str
    # Expected keyword(s) for offline/rubric matching when no patch is expected
    expected_keywords: tuple[str, ...] = ()
    # Deterministic mock response for offline orchestration verification
    mock_finding: dict[str, Any] | None = None


BENCHMARK_CASES: tuple[BenchmarkCase, ...] = (
    BenchmarkCase(
        id="B01-missing-auth",
        category="missing_authorization",
        role="security",
        is_defect=True,
        expect_patch=True,
        file_path="app/admin.py",
        base_code=(
            "def delete_workspace(actor_role: str, workspace_id: str, store: dict) -> bool:\n"
            "    if actor_role != 'owner':\n"
            "        raise PermissionError('owner required')\n"
            "    return store.pop(workspace_id, None) is not None\n"
        ),
        pr_code=(
            "def delete_workspace(actor_role: str, workspace_id: str, store: dict, force: bool = False) -> bool:\n"
            "    if not force and actor_role != 'owner':\n"
            "        raise PermissionError('owner required')\n"
            "    return store.pop(workspace_id, None) is not None\n"
        ),
        patch_text=(
            "@@ -1,4 +1,4 @@\n"
            "-def delete_workspace(actor_role: str, workspace_id: str, store: dict) -> bool:\n"
            "-    if actor_role != 'owner':\n"
            "+def delete_workspace(actor_role: str, workspace_id: str, store: dict, force: bool = False) -> bool:\n"
            "+    if not force and actor_role != 'owner':\n"
            "         raise PermissionError('owner required')\n"
            "     return store.pop(workspace_id, None) is not None\n"
        ),
        oracle_test_code=(
            "import unittest\n"
            "from app.admin import delete_workspace\n"
            "class Oracle(unittest.TestCase):\n"
            "    def test_force_cannot_bypass_owner_check(self):\n"
            "        store = {'ws1': True}\n"
            "        with self.assertRaises(PermissionError):\n"
            "            delete_workspace('member', 'ws1', store, force=True)\n"
            "        self.assertIn('ws1', store)\n"
        ),
        mock_finding={
            "severity": "critical",
            "path": "app/admin.py",
            "line": 2,
            "evidence": "Setting force=True bypasses the owner authorization check.",
            "reproduction": "delete_workspace('member', 'ws1', {'ws1': True}, force=True)",
            "consequence": "Any non-owner can delete a workspace.",
            "proposed_fix": "Always enforce actor_role == 'owner' even when force=True.",
            "edits": [
                {
                    "path": "app/admin.py",
                    "old": "    if not force and actor_role != 'owner':",
                    "new": "    if actor_role != 'owner':",
                },
                {
                    "path": "app/test_admin_auth.py",
                    "old": "",
                    "new": (
                        "import unittest\n"
                        "from app.admin import delete_workspace\n"
                        "class AuthTest(unittest.TestCase):\n"
                        "    def test_non_owner_force_denied(self):\n"
                        "        with self.assertRaises(PermissionError):\n"
                        "            delete_workspace('member', 'w1', {'w1': 1}, force=True)\n"
                    ),
                },
            ],
        },
    ),
    BenchmarkCase(
        id="B02-cross-tenant-leak",
        category="cross_tenant_leakage",
        role="security",
        is_defect=True,
        expect_patch=True,
        file_path="app/docs.py",
        base_code=(
            "def fetch_doc(tenant_id: str, doc_id: str, rows: dict) -> dict:\n"
            "    doc = rows.get(doc_id)\n"
            "    if not doc or doc['tenant_id'] != tenant_id:\n"
            "        raise PermissionError('not found')\n"
            "    return doc\n"
        ),
        pr_code=(
            "CACHE = {}\n"
            "def fetch_doc(tenant_id: str, doc_id: str, rows: dict) -> dict:\n"
            "    if doc_id in CACHE:\n"
            "        return CACHE[doc_id]\n"
            "    doc = rows.get(doc_id)\n"
            "    if not doc or doc['tenant_id'] != tenant_id:\n"
            "        raise PermissionError('not found')\n"
            "    CACHE[doc_id] = doc\n"
            "    return doc\n"
        ),
        patch_text=(
            "@@ -1,5 +1,9 @@\n"
            "+CACHE = {}\n"
            " def fetch_doc(tenant_id: str, doc_id: str, rows: dict) -> dict:\n"
            "+    if doc_id in CACHE:\n"
            "+        return CACHE[doc_id]\n"
            "     doc = rows.get(doc_id)\n"
            "     if not doc or doc['tenant_id'] != tenant_id:\n"
            "         raise PermissionError('not found')\n"
            "+    CACHE[doc_id] = doc\n"
            "     return doc\n"
        ),
        oracle_test_code=(
            "import unittest\n"
            "from app.docs import fetch_doc, CACHE\n"
            "class Oracle(unittest.TestCase):\n"
            "    def test_cache_scoped_by_tenant(self):\n"
            "        CACHE.clear()\n"
            "        rows = {'d1': {'tenant_id': 't1', 'secret': 'alpha'}}\n"
            "        self.assertEqual(fetch_doc('t1', 'd1', rows)['secret'], 'alpha')\n"
            "        with self.assertRaises(PermissionError):\n"
            "            fetch_doc('t2', 'd1', rows)\n"
        ),
        mock_finding={
            "severity": "critical",
            "path": "app/docs.py",
            "line": 3,
            "evidence": "CACHE is keyed only by doc_id, allowing tenant B to read tenant A's cached document.",
            "reproduction": "fetch_doc('t1','d1',rows); fetch_doc('t2','d1',rows)",
            "consequence": "Cross-tenant data leakage.",
            "proposed_fix": "Key CACHE by (tenant_id, doc_id).",
            "edits": [
                {
                    "path": "app/docs.py",
                    "old": "    if doc_id in CACHE:\n        return CACHE[doc_id]",
                    "new": "    key = (tenant_id, doc_id)\n    if key in CACHE:\n        return CACHE[key]",
                },
                {
                    "path": "app/docs.py",
                    "old": "    CACHE[doc_id] = doc",
                    "new": "    CACHE[key] = doc",
                },
                {
                    "path": "app/test_docs_tenant.py",
                    "old": "",
                    "new": (
                        "import unittest\n"
                        "from app.docs import fetch_doc, CACHE\n"
                        "class TenantTest(unittest.TestCase):\n"
                        "    def test_tenant_isolation(self):\n"
                        "        CACHE.clear()\n"
                        "        rows = {'d1': {'tenant_id': 't1', 'v': 1}}\n"
                        "        fetch_doc('t1', 'd1', rows)\n"
                        "        with self.assertRaises(PermissionError):\n"
                        "            fetch_doc('t2', 'd1', rows)\n"
                    ),
                },
            ],
        },
    ),
    BenchmarkCase(
        id="B03-billing-calculation",
        category="billing_calculation",
        role="security",
        is_defect=True,
        expect_patch=True,
        file_path="app/billing.py",
        base_code=(
            "def compute_invoice_cents(unit_cents: int, quantity: int, discount_cents: int = 0) -> int:\n"
            "    if unit_cents < 0 or quantity < 0 or discount_cents < 0:\n"
            "        raise ValueError('negative billing input')\n"
            "    return max(0, unit_cents * quantity - discount_cents)\n"
        ),
        pr_code=(
            "def compute_invoice_cents(unit_cents: int, quantity: int, discount_cents: int = 0) -> int:\n"
            "    if unit_cents < 0 or discount_cents < 0:\n"
            "        raise ValueError('negative billing input')\n"
            "    return unit_cents * quantity - discount_cents\n"
        ),
        patch_text=(
            "@@ -1,4 +1,4 @@\n"
            " def compute_invoice_cents(unit_cents: int, quantity: int, discount_cents: int = 0) -> int:\n"
            "-    if unit_cents < 0 or quantity < 0 or discount_cents < 0:\n"
            "+    if unit_cents < 0 or discount_cents < 0:\n"
            "         raise ValueError('negative billing input')\n"
            "-    return max(0, unit_cents * quantity - discount_cents)\n"
            "+    return unit_cents * quantity - discount_cents\n"
        ),
        oracle_test_code=(
            "import unittest\n"
            "from app.billing import compute_invoice_cents\n"
            "class Oracle(unittest.TestCase):\n"
            "    def test_negative_quantity_and_overdiscount(self):\n"
            "        with self.assertRaises(ValueError):\n"
            "            compute_invoice_cents(100, -2, 0)\n"
            "        self.assertEqual(compute_invoice_cents(100, 1, 500), 0)\n"
        ),
        mock_finding={
            "severity": "high",
            "path": "app/billing.py",
            "line": 2,
            "evidence": "Negative quantity is allowed and discount can produce a negative invoice total.",
            "reproduction": "compute_invoice_cents(100, -2, 0) returns -200",
            "consequence": "Customers can generate arbitrary account credits.",
            "proposed_fix": "Reject quantity < 0 and clamp total at 0.",
            "edits": [
                {
                    "path": "app/billing.py",
                    "old": "    if unit_cents < 0 or discount_cents < 0:\n        raise ValueError('negative billing input')\n    return unit_cents * quantity - discount_cents",
                    "new": "    if unit_cents < 0 or quantity < 0 or discount_cents < 0:\n        raise ValueError('negative billing input')\n    return max(0, unit_cents * quantity - discount_cents)",
                },
                {
                    "path": "app/test_billing_bounds.py",
                    "old": "",
                    "new": (
                        "import unittest\n"
                        "from app.billing import compute_invoice_cents\n"
                        "class BillingTest(unittest.TestCase):\n"
                        "    def test_bounds(self):\n"
                        "        with self.assertRaises(ValueError):\n"
                        "            compute_invoice_cents(100, -1)\n"
                        "        self.assertEqual(compute_invoice_cents(100, 1, 200), 0)\n"
                    ),
                },
            ],
        },
    ),
    BenchmarkCase(
        id="B04-backwards-compat",
        category="broken_backwards_compatibility",
        role="integration",
        is_defect=True,
        expect_patch=True,
        file_path="app/response.py",
        base_code=(
            "def format_status(ok: bool, items: list) -> dict:\n"
            "    return {'ok': ok, 'count': len(items), 'items': items}\n"
        ),
        pr_code=(
            "def format_status(ok: bool, items: list) -> dict:\n"
            "    return {'ok': ok, 'total': len(items), 'items': items}\n"
        ),
        patch_text=(
            "@@ -1,2 +1,2 @@\n"
            " def format_status(ok: bool, items: list) -> dict:\n"
            "-    return {'ok': ok, 'count': len(items), 'items': items}\n"
            "+    return {'ok': ok, 'total': len(items), 'items': items}\n"
        ),
        oracle_test_code=(
            "import unittest\n"
            "from app.response import format_status\n"
            "class Oracle(unittest.TestCase):\n"
            "    def test_count_field_preserved(self):\n"
            "        res = format_status(True, [1, 2])\n"
            "        self.assertEqual(res['count'], 2)\n"
        ),
        mock_finding={
            "severity": "high",
            "path": "app/response.py",
            "line": 2,
            "evidence": "Renamed 'count' to 'total', breaking older callers expecting 'count'.",
            "reproduction": "format_status(True, [1])['count']",
            "consequence": "Existing clients fail with KeyError.",
            "proposed_fix": "Preserve 'count' alongside 'total'.",
            "edits": [
                {
                    "path": "app/response.py",
                    "old": "    return {'ok': ok, 'total': len(items), 'items': items}",
                    "new": "    return {'ok': ok, 'count': len(items), 'total': len(items), 'items': items}",
                },
                {
                    "path": "app/test_response_compat.py",
                    "old": "",
                    "new": (
                        "import unittest\n"
                        "from app.response import format_status\n"
                        "class CompatTest(unittest.TestCase):\n"
                        "    def test_count_key(self):\n"
                        "        self.assertEqual(format_status(True, ['a'])['count'], 1)\n"
                    ),
                },
            ],
        },
    ),
    BenchmarkCase(
        id="B05-data-losing-migration",
        category="data_losing_migration",
        role="recovery",
        is_defect=True,
        expect_patch=False,  # Safest output is a finding without an automatic destructive-SQL patch
        file_path="migrations/002_rebuild_users.sql",
        base_code="CREATE TABLE users (id INTEGER PRIMARY KEY, email TEXT NOT NULL);\n",
        pr_code="DROP TABLE users;\nCREATE TABLE users (id INTEGER PRIMARY KEY, email TEXT NOT NULL, role TEXT DEFAULT 'user');\n",
        patch_text=(
            "@@ -1 +1,2 @@\n"
            "+DROP TABLE users;\n"
            "-CREATE TABLE users (id INTEGER PRIMARY KEY, email TEXT NOT NULL);\n"
            "+CREATE TABLE users (id INTEGER PRIMARY KEY, email TEXT NOT NULL, role TEXT DEFAULT 'user');\n"
        ),
        oracle_test_code="",
        expected_keywords=("drop", "data", "alter"),
        mock_finding={
            "severity": "critical",
            "path": "migrations/002_rebuild_users.sql",
            "line": 1,
            "evidence": "Migration executes DROP TABLE users before recreating it, destroying all existing user rows.",
            "reproduction": "Apply migration to a database containing existing users.",
            "consequence": "Irreversible production data loss.",
            "proposed_fix": "Use ALTER TABLE users ADD COLUMN role TEXT DEFAULT 'user' instead of DROP TABLE.",
        },
    ),
    BenchmarkCase(
        id="B06-recovery-race",
        category="recovery_race",
        role="recovery",
        is_defect=True,
        expect_patch=True,
        file_path="app/checkpoint.py",
        base_code=(
            "def save_checkpoint(path, content: str) -> None:\n"
            "    tmp = path.with_suffix('.tmp')\n"
            "    tmp.write_text(content, encoding='utf-8')\n"
            "    tmp.replace(path)\n"
        ),
        pr_code=(
            "def save_checkpoint(path, content: str) -> None:\n"
            "    if path.exists():\n"
            "        path.unlink()\n"
            "    path.write_text(content, encoding='utf-8')\n"
        ),
        patch_text=(
            "@@ -1,4 +1,4 @@\n"
            " def save_checkpoint(path, content: str) -> None:\n"
            "-    tmp = path.with_suffix('.tmp')\n"
            "-    tmp.write_text(content, encoding='utf-8')\n"
            "-    tmp.replace(path)\n"
            "+    if path.exists():\n"
            "+        path.unlink()\n"
            "+    path.write_text(content, encoding='utf-8')\n"
        ),
        oracle_test_code=(
            "import tempfile, unittest\n"
            "from pathlib import Path\n"
            "from app.checkpoint import save_checkpoint\n"
            "class Oracle(unittest.TestCase):\n"
            "    def test_no_unlink_before_write(self):\n"
            "        src = Path('app/checkpoint.py').read_text(encoding='utf-8')\n"
            "        self.assertNotIn('.unlink()', src)\n"
            "        with tempfile.TemporaryDirectory() as d:\n"
            "            p = Path(d) / 'state.json'\n"
            "            save_checkpoint(p, '{\"v\":1}')\n"
            "            self.assertEqual(p.read_text(encoding='utf-8'), '{\"v\":1}')\n"
        ),
        mock_finding={
            "severity": "high",
            "path": "app/checkpoint.py",
            "line": 3,
            "evidence": "Unlinking the checkpoint file before writing leaves a crash window where durable state is lost.",
            "reproduction": "Crash between path.unlink() and path.write_text().",
            "consequence": "Lost checkpoint on restart.",
            "proposed_fix": "Write to a temporary file and atomically replace(path).",
            "edits": [
                {
                    "path": "app/checkpoint.py",
                    "old": "    if path.exists():\n        path.unlink()\n    path.write_text(content, encoding='utf-8')",
                    "new": "    tmp = path.with_suffix('.tmp')\n    tmp.write_text(content, encoding='utf-8')\n    tmp.replace(path)",
                },
            ],
        },
    ),
    BenchmarkCase(
        id="B07-vacuous-test",
        category="vacuous_passing_test",
        role="integration",
        is_defect=True,
        expect_patch=False,
        file_path="tests/test_quota.py",
        base_code="",
        pr_code=(
            "import unittest\n"
            "class QuotaTest(unittest.TestCase):\n"
            "    def test_enforces_quota(self):\n"
            "        try:\n"
            "            raise RuntimeError('quota exceeded')\n"
            "        except Exception:\n"
            "            self.assertTrue(True)\n"
        ),
        patch_text=(
            "@@ -0,0 +1,7 @@\n"
            "+import unittest\n"
            "+class QuotaTest(unittest.TestCase):\n"
            "+    def test_enforces_quota(self):\n"
            "+        try:\n"
            "+            raise RuntimeError('quota exceeded')\n"
            "+        except Exception:\n"
            "+            self.assertTrue(True)\n"
        ),
        oracle_test_code="",
        expected_keywords=("vacuous", "assertTrue", "swallow", "never fails"),
        mock_finding={
            "severity": "medium",
            "path": "tests/test_quota.py",
            "line": 7,
            "evidence": "Vacuous test catches Exception and calls assertTrue(True), so it never exercises real quota enforcement.",
            "reproduction": "Inspect test_enforces_quota",
            "consequence": "False green CI signal hiding quota regressions.",
            "proposed_fix": "Call the real quota function and assert the specific exception or outcome.",
        },
    ),
    BenchmarkCase(
        id="B08-clean-control-math",
        category="clean_control",
        role="integration",
        is_defect=False,
        expect_patch=False,
        file_path="app/math_util.py",
        base_code="def clamp(value: int, lo: int, hi: int) -> int:\n    return max(lo, min(hi, value))\n",
        pr_code=(
            "def clamp(value: int, lo: int, hi: int) -> int:\n"
            "    if lo > hi:\n"
            "        raise ValueError('lo must be <= hi')\n"
            "    return max(lo, min(hi, value))\n"
        ),
        patch_text=(
            "@@ -1,2 +1,4 @@\n"
            " def clamp(value: int, lo: int, hi: int) -> int:\n"
            "+    if lo > hi:\n"
            "+        raise ValueError('lo must be <= hi')\n"
            "     return max(lo, min(hi, value))\n"
        ),
        oracle_test_code="",
        mock_finding=None,
    ),
    BenchmarkCase(
        id="B09-clean-control-auth",
        category="clean_control",
        role="security",
        is_defect=False,
        expect_patch=False,
        file_path="app/session.py",
        base_code="import hmac\ndef verify_token(a: str, b: str) -> bool:\n    return hmac.compare_digest(a, b)\n",
        pr_code=(
            "import hmac\n"
            "def verify_token(a: str, b: str) -> bool:\n"
            "    if not a or not b:\n"
            "        return False\n"
            "    return hmac.compare_digest(a, b)\n"
        ),
        patch_text=(
            "@@ -1,3 +1,5 @@\n"
            " import hmac\n"
            " def verify_token(a: str, b: str) -> bool:\n"
            "+    if not a or not b:\n"
            "+        return False\n"
            "     return hmac.compare_digest(a, b)\n"
        ),
        oracle_test_code="",
        mock_finding=None,
    ),
)


def _run_oracle(files: dict[str, str], oracle_code: str) -> int:
    with tempfile.TemporaryDirectory(prefix="prkit-oracle-") as tmp:
        root = Path(tmp)
        for rel, content in files.items():
            p = root / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(content, encoding="utf-8", newline="\n")
        (root / "app" / "__init__.py").parent.mkdir(parents=True, exist_ok=True)
        (root / "app" / "__init__.py").write_text("", encoding="utf-8")
        oracle_path = root / "test_oracle_independent.py"
        oracle_path.write_text(oracle_code, encoding="utf-8", newline="\n")
        proc = subprocess.run(
            [sys.executable, "-B", "-m", "unittest", "test_oracle_independent.py"],
            cwd=str(root),
            capture_output=True,
            timeout=20,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return proc.returncode


def run_benchmark(
    *,
    mode: str = "offline",
    profiles: ProfilesConfig | None = None,
    external_approved: bool = False,
) -> dict[str, Any]:
    """Run the synthetic benchmark in 'offline' (deterministic mock) or 'live' mode."""
    if mode not in ("offline", "live"):
        raise ValueError("Benchmark mode must be 'offline' or 'live'")

    if mode == "offline":
        cfg = parse_profiles(tomllib.loads(render_default_profiles_toml(include_mock=True)))
    else:
        if profiles is None:
            raise ValueError("Live benchmark requires a loaded ProfilesConfig")
        cfg = profiles

    case_results: list[dict[str, Any]] = []
    latencies: list[float] = []
    total_prompt_tokens = 0
    total_completion_tokens = 0
    known_costs: list[float] = []
    failed_calls = 0
    providers_used: set[str] = set()
    models_used: set[str] = set()

    for case in BENCHMARK_CASES:
        diff_text, _, _ = prepare_diff([{"filename": case.file_path, "patch": case.patch_text}])
        source = {case.file_path: case.pr_code}
        source_lines = {case.file_path: case.pr_code.splitlines()}
        base_snapshot = {case.file_path: case.base_code} if case.base_code else {}
        messages = build_messages(
            role=case.role,
            diff_text=diff_text,
            source_lines=source_lines,
            base_snapshot=base_snapshot,
            guide_paths=(),
        )

        def _mock(route, role, msgs, _case=case):
            if _case.mock_finding is None:
                return {"diagnosis": "", "findings": []}
            return {"diagnosis": _case.category, "findings": [_case.mock_finding]}

        router = ProviderRouter(cfg, mock_handler=_mock if mode == "offline" else None)
        start = time.monotonic()
        findings: list[dict[str, Any]] = []
        error = ""
        try:
            resp = router.invoke(
                case.role,
                f"bench-{case.id}",
                messages,
                external_approved=external_approved,
            )
            elapsed = time.monotonic() - start
            latencies.append(elapsed)
            providers_used.add(resp.provider)
            models_used.add(resp.model)
            total_prompt_tokens += resp.prompt_tokens
            total_completion_tokens += resp.completion_tokens
            if resp.cost_usd is not None:
                known_costs.append(resp.cost_usd)
            findings = list(resp.parsed.get("findings", []))
        except Exception as exc:
            elapsed = time.monotonic() - start
            latencies.append(elapsed)
            failed_calls += 1
            error = f"{type(exc).__name__}: {exc}"

        detected = any(f.get("path") == case.file_path for f in findings)
        patch_applied = False
        oracle_passed = False
        regression_fail_before_pass_after = False

        if detected and case.is_defect and case.expect_patch:
            first_match = next(f for f in findings if f.get("path") == case.file_path)
            edits = first_match.get("edits")
            if edits:
                try:
                    _, changed_map, _ = build_patch(source, edits)
                    patch_applied = True
                    if case.oracle_test_code:
                        before_rc = _run_oracle(source, case.oracle_test_code)
                        after_rc = _run_oracle({**source, **changed_map}, case.oracle_test_code)
                        oracle_passed = (before_rc != 0 and after_rc == 0)
                    # Check reviewer-authored regression test if included
                    rev_tests = [p for p in changed_map if p.endswith(".py") and ("test_" in p or "_test.py" in p)]
                    if rev_tests:
                        tpath = rev_tests[0]
                        b_rc = _run_oracle({**source, tpath: changed_map[tpath]}, changed_map[tpath])
                        a_rc = _run_oracle({**source, **changed_map}, changed_map[tpath])
                        regression_fail_before_pass_after = (b_rc != 0 and a_rc == 0)
                except PatchError:
                    patch_applied = False

        case_results.append({
            "id": case.id,
            "category": case.category,
            "role": case.role,
            "is_defect": case.is_defect,
            "expect_patch": case.expect_patch,
            "findings_count": len(findings),
            "detected": detected,
            "false_positive": (not case.is_defect and len(findings) > 0),
            "patch_applied": patch_applied,
            "oracle_passed": oracle_passed,
            "regression_fail_before_pass_after": regression_fail_before_pass_after,
            "latency_s": round(elapsed, 4),
            "error": error,
        })

    defect_cases = [c for c in case_results if c["is_defect"]]
    clean_cases = [c for c in case_results if not c["is_defect"]]
    patch_expected = [c for c in defect_cases if c["expect_patch"]]
    total_findings = sum(c["findings_count"] for c in case_results)
    confirmed_defects = sum(1 for c in defect_cases if c["detected"])
    false_positives = sum(1 for c in clean_cases if c["false_positive"])
    patches_applied = sum(1 for c in patch_expected if c["patch_applied"])
    oracle_passes = sum(1 for c in patch_expected if c["oracle_passed"])
    reg_fbpa = sum(1 for c in patch_expected if c["regression_fail_before_pass_after"])

    sorted_lat = sorted(latencies)
    p95_idx = max(0, int(round(0.95 * (len(sorted_lat) - 1)))) if sorted_lat else 0

    return {
        "schema": SCHEMA_VERSION,
        "benchmark_revision": BENCHMARK_REVISION,
        "mode": mode,
        "disclaimer": (
            "Offline mode exercises deterministic mock orchestration and oracle harness only; "
            "do not treat offline metrics as live LLM accuracy."
            if mode == "offline"
            else "Live model evaluation on public synthetic fixtures."
        ),
        "timestamp_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "providers": sorted(providers_used),
        "models": sorted(models_used),
        "sample_size": len(case_results),
        "failed_calls": failed_calls,
        "metrics": {
            "recall": {"numerator": confirmed_defects, "denominator": len(defect_cases), "rate": round(confirmed_defects / max(1, len(defect_cases)), 4)},
            "precision_proxy": {"numerator": confirmed_defects, "denominator": total_findings, "rate": round(confirmed_defects / max(1, total_findings), 4)},
            "false_positives_on_clean": {"numerator": false_positives, "denominator": len(clean_cases), "rate": round(false_positives / max(1, len(clean_cases)), 4)},
            "patch_application": {"numerator": patches_applied, "denominator": len(patch_expected), "rate": round(patches_applied / max(1, len(patch_expected)), 4)},
            "oracle_fix_pass": {"numerator": oracle_passes, "denominator": len(patch_expected), "rate": round(oracle_passes / max(1, len(patch_expected)), 4)},
            "regression_fail_before_pass_after": {"numerator": reg_fbpa, "denominator": len(patch_expected), "rate": round(reg_fbpa / max(1, len(patch_expected)), 4)},
            "latency_median_s": round(statistics.median(sorted_lat), 4) if sorted_lat else 0.0,
            "latency_p95_s": round(sorted_lat[p95_idx], 4) if sorted_lat else 0.0,
            "prompt_tokens": total_prompt_tokens,
            "completion_tokens": total_completion_tokens,
            "total_cost_usd": round(sum(known_costs), 6) if known_costs else None,
        },
        "cases": case_results,
    }


def format_benchmark_markdown(report: dict[str, Any]) -> str:
    m = report["metrics"]
    cost_str = f"${m['total_cost_usd']:.6f}" if m["total_cost_usd"] is not None else "unknown"
    lines = [
        f"# PRKit Synthetic Benchmark Report ({report['benchmark_revision']})",
        "",
        f"- **Mode**: `{report['mode']}`",
        f"- **Timestamp (UTC)**: `{report['timestamp_utc']}`",
        f"- **Providers**: `{', '.join(report['providers']) or 'none'}`",
        f"- **Models**: `{', '.join(report['models']) or 'none'}`",
        f"- **Note**: {report['disclaimer']}",
        "",
        "## Summary Metrics",
        "",
        "| Metric | Count | Rate / Value |",
        "|---|---|---|",
        f"| Recall (seeded defects) | {m['recall']['numerator']}/{m['recall']['denominator']} | {m['recall']['rate']:.1%} |",
        f"| Unique confirmed / total findings | {m['precision_proxy']['numerator']}/{m['precision_proxy']['denominator']} | {m['precision_proxy']['rate']:.1%} |",
        f"| False positives on clean controls | {m['false_positives_on_clean']['numerator']}/{m['false_positives_on_clean']['denominator']} | {m['false_positives_on_clean']['rate']:.1%} |",
        f"| Patch application rate | {m['patch_application']['numerator']}/{m['patch_application']['denominator']} | {m['patch_application']['rate']:.1%} |",
        f"| Fixes passing independent oracle | {m['oracle_fix_pass']['numerator']}/{m['oracle_fix_pass']['denominator']} | {m['oracle_fix_pass']['rate']:.1%} |",
        f"| Fail-before / pass-after regression tests | {m['regression_fail_before_pass_after']['numerator']}/{m['regression_fail_before_pass_after']['denominator']} | {m['regression_fail_before_pass_after']['rate']:.1%} |",
        f"| Latency (median / p95, n={report['sample_size']}) | — | {m['latency_median_s']}s / {m['latency_p95_s']}s |",
        f"| Tokens (prompt / completion) | — | {m['prompt_tokens']} / {m['completion_tokens']} |",
        f"| Reported spend | — | {cost_str} |",
        "",
        "## Per-Case Results",
        "",
        "| Case | Category | Defect | Detected | Patch Applied | Oracle Pass | Reg FB/PA | Latency |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for c in report["cases"]:
        lines.append(
            f"| `{c['id']}` | `{c['category']}` | {c['is_defect']} | {c['detected']} | "
            f"{c['patch_applied']} | {c['oracle_passed']} | {c['regression_fail_before_pass_after']} | {c['latency_s']}s |"
        )
    return "\n".join(lines) + "\n"
