"""Configuration trust boundary, multi-repo isolation, leases, and budget tests."""
from __future__ import annotations

import time
import tomllib
from pathlib import Path

import pytest

from prkit.config import find_enrollment, parse_project_manifest, parse_registry
from prkit.errors import BudgetExceededError, ConfigError, PendingError, PolicyError
from prkit.state import RepoScope, StateStore


def test_registry_unknown_disabled_and_rename_detection():
    reg = parse_registry({
        "schema": 1,
        "repos": [
            {
                "host": "github.com",
                "installation_id": 10,
                "repo_id": 500,
                "full_name": "acme/alpha",
                "enabled": True,
            },
            {
                "host": "github.com",
                "installation_id": 10,
                "repo_id": 501,
                "full_name": "acme/disabled",
                "enabled": False,
            },
        ],
    })
    assert find_enrollment(reg, full_name="acme/alpha").repo_id == 500
    with pytest.raises(PolicyError, match="not enrolled"):
        find_enrollment(reg, full_name="acme/unknown")
    with pytest.raises(PolicyError, match="disabled"):
        find_enrollment(reg, full_name="acme/disabled")
    with pytest.raises(PolicyError, match="rename/transfer"):
        find_enrollment(reg, full_name="evil/hijacked", repo_id=500)


def test_project_manifest_validation_for_review_and_suites():
    manifest = parse_project_manifest(tomllib.loads("""
        schema = 1
        base = "main"
        review_profile = "standard"
        automatic_roles = ["security", "integration"]
        [guides]
        security = ["docs/security.md"]
    """))
    assert manifest.base == "main"
    assert manifest.guides["security"] == ("docs/security.md",)

    with pytest.raises(ConfigError, match="schema"):
        parse_project_manifest({"schema": 99, "base": "main"})

    with pytest.raises(ConfigError, match="genuine kind = 'e2e'"):
        parse_project_manifest({
            "schema": 1,
            "base": "main",
            "suite": [{"id": "unit", "os": "linux", "entry": "ci/unit.sh", "kind": "unit"}],
        })

    with pytest.raises(ConfigError, match="allowed script interpreter"):
        parse_project_manifest({
            "schema": 1,
            "base": "main",
            "suite": [{"id": "e2e", "os": "linux", "entry": "ci/e2e.exe", "kind": "e2e"}],
        })


def test_sqlite_multi_repo_collision_isolation_leases_and_budgets(tmp_path: Path):
    store = StateStore(tmp_path / "state.sqlite")
    repo_a = RepoScope("github.com", 1, 100)
    repo_b = RepoScope("github.com", 1, 200)

    # Identical PR #12 in two different repos stay completely isolated
    acq_a, _ = store.claim_round(repo_a, pr_number=12, request_id="initial", head_sha="a" * 40, base_sha="1" * 40)
    acq_b, _ = store.claim_round(repo_b, pr_number=12, request_id="initial", head_sha="b" * 40, base_sha="2" * 40)
    assert acq_a and acq_b

    # Active lease prevents concurrent duplicate execution
    with pytest.raises(PendingError):
        store.claim_round(repo_a, pr_number=12, request_id="initial", head_sha="a" * 40, base_sha="1" * 40)

    # Expired lease can be recovered
    store.update_round(repo_a, 12, "initial", lease_expires_at=time.time() - 5)
    recovered, _ = store.claim_round(repo_a, pr_number=12, request_id="initial", head_sha="a" * 40, base_sha="1" * 40)
    assert recovered

    # Budget enforcement across roles
    store.upsert_role_run(repo_a, 12, "initial", "security", state="complete", prompt_tokens=1000, completion_tokens=500, cost_usd=1.2)
    store.upsert_role_run(repo_a, 12, "initial", "integration", state="complete", prompt_tokens=1000, completion_tokens=500, cost_usd=0.9)
    with pytest.raises(BudgetExceededError):
        store.check_budget(repo_a, 12, max_usd=2.0, max_tokens=500_000)

    # Uncertain timeout billing blocks automatic re-billing until reconciled
    store.upsert_role_run(repo_b, 12, "initial", "security", state="failed", billing_uncertain=True)
    with pytest.raises(BudgetExceededError, match="uncertain"):
        store.check_budget(repo_b, 12, max_usd=10.0, max_tokens=500_000)


def test_profiles_configurable_context_bounds():
    from prkit.config import parse_profiles
    cfg = parse_profiles({
        "effort": "high",
        "workers": 2,
        "timeout": 120,
        "cooldown": 60,
        "max_tokens": 8192,
        "lookup_lines": 200,
        "max_lookups": 16,
        "lookup_max_chars": 64000,
        "diff_max_chars": 200000,
        "lookup_rounds": 2,
        "roles": {"security": "standard"},
        "standard": [{"name": "m", "adapter": "mock", "model": "mock-1"}],
    })
    assert cfg.lookup_lines == 200
    assert cfg.max_lookups == 16
    assert cfg.lookup_max_chars == 64000
    assert cfg.diff_max_chars == 200000
    assert cfg.lookup_rounds == 2
    with pytest.raises(ConfigError, match="lookup_lines"):
        parse_profiles({
            "effort": "high",
            "lookup_lines": 5,
            "roles": {"security": "standard"},
            "standard": [{"name": "m", "adapter": "mock", "model": "mock-1"}],
        })
