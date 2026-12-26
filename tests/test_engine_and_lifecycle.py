"""End-to-end review lifecycle, idempotency, resume, patch refusal, verify, and poller tests."""
from __future__ import annotations

import hashlib
import hmac
import json
import subprocess
import tomllib
from pathlib import Path
from typing import Any

import pytest

from prkit.config import RepoEnrollment, parse_profiles, render_default_profiles_toml
from prkit.engine import ReviewEngine
from prkit.errors import ActionRequiredError, PatchError, PendingError, PolicyError
from prkit.github import GitHubClient
from prkit.poller import CoordinatorService
from prkit.providers import ProviderRouter
from prkit.state import StateStore


def _init_git_repo(repo_dir: Path, files: dict[str, str], branch: str = "feat/test") -> str:
    def git(*args: str) -> str:
        return subprocess.run(
            ["git", *args], cwd=str(repo_dir), capture_output=True, text=True, check=True
        ).stdout.strip()

    repo_dir.mkdir(parents=True, exist_ok=True)
    git("init", "-b", branch)
    git("config", "core.autocrlf", "false")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.invalid")
    git("config", "commit.gpgsign", "false")
    for rel, text in files.items():
        p = repo_dir / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8", newline="\n")
    git("add", ".")
    git("commit", "-m", "snapshot")
    return git("rev-parse", "HEAD")


class _StubGitHub(GitHubClient):
    def __init__(self, pr: dict[str, Any], files: list[dict[str, Any]], snapshot: dict[str, str], checks=None):
        super().__init__(host="github.com", token="stub")
        self.pr = pr
        self.files = files
        self.snapshot = snapshot
        self.checks = checks if checks is not None else []
        self.posted_reviews: list[dict[str, Any]] = []
        self.etag_calls = 0

    def list_open_prs(self, repo: str, *, etag: str = ""):
        self.etag_calls += 1
        if etag == '"etag-1"':
            return 304, [], etag
        return 200, [self.pr], '"etag-1"'

    def get_pr(self, repo: str, pr_number: int) -> dict[str, Any]:
        return self.pr

    def list_pr_files(self, repo: str, pr_number: int) -> list[dict[str, Any]]:
        return self.files

    def get_snapshot(self, repo: str, sha: str) -> dict[str, str]:
        return dict(self.snapshot)

    def post_review_comment(self, repo: str, pr_number: int, commit_id: str, body: str) -> dict[str, Any]:
        entry = {"repo": repo, "pr": pr_number, "commit_id": commit_id, "body": body}
        self.posted_reviews.append(entry)
        return entry

    def get_check_runs(self, repo: str, sha: str) -> list[dict[str, Any]]:
        return list(self.checks)


def test_draft_to_ready_single_initial_round_followup_resume_and_patch_refusal(tmp_path: Path):
    repo_dir = tmp_path / "repo"
    data_dir = tmp_path / "home"
    src = {"src/calc.py": "def add(a, b):\n    return a - b\n"}
    head_sha = _init_git_repo(repo_dir, src)
    base_sha = "1" * 40

    pr = {
        "number": 7,
        "state": "open",
        "draft": True,
        "changed_files": 1,
        "created_at": "2026-12-25T10:00:00Z",
        "updated_at": "2026-12-25T10:05:00Z",
        "base": {"ref": "main", "sha": base_sha},
        "head": {"ref": "feat/test", "sha": head_sha, "repo": {"full_name": "acme/demo"}},
    }
    pr_files = [{"filename": "src/calc.py", "patch": "@@ -1,2 +1,2 @@\n def add(a, b):\n-    return a + b\n+    return a - b"}]
    gh = _StubGitHub(pr, pr_files, src)
    profiles = parse_profiles(tomllib.loads(render_default_profiles_toml(include_mock=True)))
    state = StateStore(data_dir / "prkit.sqlite")
    enrollment = RepoEnrollment(
        host="github.com",
        installation_id=1,
        repo_id=42,
        full_name="acme/demo",
        enabled=True,
        allowed_bases=("main",),
        publish_github_summary=True,
    )

    calls: list[str] = []
    fail_security = {"fail": True}

    def mock_handler(route, role, messages):
        calls.append(role)
        if role == "security" and fail_security["fail"]:
            raise RuntimeError("transient model failure")
        if role == "integration":
            return {
                "diagnosis": "Subtraction used instead of addition",
                "findings": [
                    {
                        "severity": "high",
                        "path": "src/calc.py",
                        "line": 2,
                        "evidence": "add() subtracts b instead of adding b.",
                        "edits": [{"path": "src/calc.py", "old": "    return a - b", "new": "    return a + b"}],
                    }
                ],
            }
        return {"diagnosis": "", "findings": []}

    engine = ReviewEngine(
        data_dir=data_dir,
        profiles=profiles,
        state=state,
        router=ProviderRouter(profiles, state=state, mock_handler=mock_handler),
        github=gh,
    )

    # 1. Draft PR defers automatic review
    with pytest.raises(PendingError, match="draft"):
        engine.run_review(enrollment, 7, request_id="initial")

    # 2. Mark ready; security fails once -> round is incomplete, integration result is cached
    pr["draft"] = False
    with pytest.raises(RuntimeError):
        engine.run_review(enrollment, 7, request_id="initial")
    assert len(gh.posted_reviews) == 0
    status = engine.status(enrollment, 7)
    assert status["rounds"][0]["roles"]["security"]["error_detail"] == "RuntimeError"
    assert "cache_hit_percent" in status["usage"]

    # 3. Resume completes only missing security role (does not re-run cached integration role)
    fail_security["fail"] = False
    calls.clear()
    res = engine.run_review(enrollment, 7, request_id="initial", retry=True)
    assert res["state"] == "complete"
    assert calls == ["security"]
    assert len(gh.posted_reviews) == 1

    # 4. Subsequent push (synchronize) reuses existing initial round — NO automatic second billing!
    pr["head"]["sha"] = "9" * 40
    calls.clear()
    res2 = engine.run_review(enrollment, 7, request_id="initial")
    assert res2["reviewed_sha"] == head_sha
    assert calls == []

    # 5. Explicit follow-up with caller-supplied request_id runs fresh round; duplicate delivery reuses it
    pr["head"]["sha"] = head_sha
    calls.clear()
    fu1 = engine.run_review(enrollment, 7, request_id="req-followup-1", explicit_role="security", focus="recheck")
    fu2 = engine.run_review(enrollment, 7, request_id="req-followup-1", explicit_role="security", focus="recheck")
    assert fu1["state"] == "complete" and fu2["state"] == "complete"
    assert calls == ["security"]

    # 6. Verify blocks while finding is still open
    with pytest.raises(ActionRequiredError):
        engine.verify(enrollment, 7)

    # 7. Dirty worktree refuses --apply without overwriting user edits
    (repo_dir / "src" / "calc.py").write_text("dirty edit\n", encoding="utf-8")
    with pytest.raises(PatchError, match="uncommitted"):
        engine.decide_finding(enrollment, 7, "F-int-1", action="accept", apply_patch=True, repo_dir=repo_dir)
    (repo_dir / "src" / "calc.py").write_text(src["src/calc.py"], encoding="utf-8", newline="\n")

    # 8. Clean worktree accepts --apply verbatim and updates file
    dec = engine.decide_finding(enrollment, 7, "F-int-1", action="accept", apply_patch=True, repo_dir=repo_dir)
    assert dec["apply"]["applied"] is True
    assert "return a + b" in (repo_dir / "src" / "calc.py").read_text(encoding="utf-8")

    # 9. Verify reports CI unavailable honestly when no checks exist, and rejects failing CI
    v_no_ci = engine.verify(enrollment, 7)
    assert v_no_ci["verified"] is True
    assert v_no_ci["ci_status"] == "unavailable"

    gh.checks = [{"name": "unit", "conclusion": "failure"}]
    with pytest.raises(PolicyError, match="not passing"):
        engine.verify(enrollment, 7)

    gh.checks = [{"name": "unit", "conclusion": "success"}]
    v_green = engine.verify(enrollment, 7)
    assert v_green["ci_status"] == "passing"


def test_poller_etag_preview_fork_blocking_and_webhook_replay(tmp_path: Path):
    data_dir = tmp_path / "home"
    src = {"src/a.py": "x = 1\n"}
    pr = {
        "number": 9,
        "state": "open",
        "draft": False,
        "changed_files": 1,
        "created_at": "2026-12-25T10:00:00Z",
        "updated_at": "2026-12-25T10:05:00Z",
        "base": {"ref": "main", "sha": "1" * 40},
        "head": {"ref": "pr-9", "sha": "2" * 40, "repo": {"full_name": "fork-user/demo"}},
    }
    gh = _StubGitHub(pr, [{"filename": "src/a.py", "patch": "@@ -1 +1 @@\n-x=0\n+x=1"}], src)
    profiles = parse_profiles(tomllib.loads(render_default_profiles_toml(include_mock=True)))
    state = StateStore(data_dir / "prkit.sqlite")
    enrollment = RepoEnrollment(
        host="github.com", installation_id=1, repo_id=99, full_name="acme/demo", enabled=True, allow_forks=False
    )
    engine = ReviewEngine(
        data_dir=data_dir, profiles=profiles, state=state,
        router=ProviderRouter(profiles, state=state), github=gh,
    )
    svc = CoordinatorService(engine)

    # Fork PR is skipped without billing
    r1 = svc.reconcile_repo(enrollment, dry_run=False)
    assert r1["processed"] == [{"pr": 9, "action": "skipped_fork"}]

    # Second poll gets HTTP 304 Not Modified via ETag
    r2 = svc.reconcile_repo(enrollment, dry_run=False)
    assert r2["not_modified"] is True

    # Webhook signature & replay filtering
    pr["head"]["repo"]["full_name"] = "acme/demo"
    secret = "whsec_123"
    payload = json.dumps({"action": "ready_for_review", "pull_request": {"number": 9}}).encode()
    sig = "sha256=" + hmac.new(secret.encode(), payload, hashlib.sha256).hexdigest()

    wh1 = svc.handle_webhook(
        secret=secret, delivery_id="deliv-1", event="pull_request",
        signature_header=sig, payload_bytes=payload, enrollment=enrollment,
    )
    assert wh1["accepted"] is True and wh1["state"] == "complete"

    wh2 = svc.handle_webhook(
        secret=secret, delivery_id="deliv-1", event="pull_request",
        signature_header=sig, payload_bytes=payload, enrollment=enrollment,
    )
    assert wh2["accepted"] is False and "replay" in wh2["reason"]


def test_checked_batch_adjacent_edits_conflicts_and_dirty_tree(tmp_path):
    from prkit.patches import build_patch, apply_verified_patches, sha256_bytes

    source = {"restore.sh": "first\nsecond\nthird\nlast\n"}
    head = _init_git_repo(tmp_path, source)

    def patch(old, new):
        diff, changed, _ = build_patch(source, [{"path": "restore.sh", "old": old, "new": new}])
        return diff, {"id": new, "reviewed_sha": head, "patch_sha256": sha256_bytes(diff),
                      "patch_files": ["restore.sh"],
                      "patch_outputs": {"restore.sh": sha256_bytes(changed["restore.sh"].encode())}}

    batch = [patch("second", "2"), patch("first", "1\nextra"), patch("last", "4")]
    target = tmp_path / "restore.sh"
    with pytest.raises(PatchError, match="Overlapping"):
        apply_verified_patches(tmp_path, batch + [patch("second", "two")])
    broken = patch("third", "3")
    broken[1]["patch_outputs"]["restore.sh"] = "bad"
    with pytest.raises(PatchError, match="hash mismatch"):
        apply_verified_patches(tmp_path, batch + [broken])
    apply_verified_patches(tmp_path, batch, dry_run=True)
    assert target.read_text() == source["restore.sh"]
    apply_verified_patches(tmp_path, batch)
    assert target.read_text() == "1\nextra\n2\nthird\n4\n"
    with pytest.raises(PatchError, match="uncommitted"):
        apply_verified_patches(tmp_path, batch)
