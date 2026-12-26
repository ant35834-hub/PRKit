"""Behavioral tests covering audit remediation fixes and user-configured policy features."""
from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import json
import subprocess
import tomllib
from pathlib import Path

import pytest

from prkit.agent_loop import AgenticSandboxSession, SUMMARY_REQUEST, compact_history
from prkit.audit import AuditEngine, read_git_snapshot
from prkit.cli import run_cli
from prkit.config import (
    RepoEnrollment,
    SAFE_IMAGE_RE,
    load_profiles,
    load_project_manifest,
    load_registry,
    parse_profiles,
    parse_registry,
    render_default_profiles_toml,
    render_registry_toml,
)
from prkit.context_window import FALLBACK_WINDOW
from prkit.engine import ReviewEngine
from prkit.errors import BudgetExceededError, ConfigError, EXIT_OK, EXIT_POLICY_ERROR, PolicyError
from prkit.github import GitHubClient
from prkit.poller import CoordinatorService, plan_service_schedule
from prkit.providers import ProviderResponse, ProviderRouter
from prkit.redact import clean_line, is_private_path, scrub_markdown
from prkit.roles import expand_guide_paths, safe_lookup
from prkit.sandbox import run_harness_in_docker, validate_patch_in_sandbox
from prkit.state import RepoScope, StateStore


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True
    ).stdout.strip()


def _init_repo(repo: Path, files: dict[str, str], branch: str = "main") -> str:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", branch)
    _git(repo, "config", "core.autocrlf", "false")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.invalid")
    _git(repo, "config", "commit.gpgsign", "false")
    for rel, text in files.items():
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8", newline="\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")
    return _git(repo, "rev-parse", "HEAD")


def test_secret_set_rejects_invalid_name_before_shell_prompt(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: pytest.fail("shell must not run for invalid secret name"))
    with pytest.raises(ConfigError, match="Invalid secret name"):
        run_cli(["--data-dir", str(tmp_path), "secret", "set", "bad'; calc; #"])


def test_denied_paths_hard_blocked_and_non_scope_read_only(tmp_path: Path):
    snap = {
        "src/app.py": "def f():\n    return 1\n",
        "lib/helper.py": "def h():\n    return 2\n",
        "vault/secret.txt": "TOP_SECRET_VALUE\n",
    }
    sess = AgenticSandboxSession(
        snapshot=snap,
        images={},
        write_paths=("src/**",),
        denied_paths=("vault/**",),
    )
    # Denied folder is invisible across read, list, glob, search, and write.
    assert not sess.execute_tool_call({"tool": "read_file", "path": "vault/secret.txt"})["ok"]
    assert "vault" not in sess.execute_tool_call({"tool": "list_dir", "path": ""})["entries"]
    assert "vault/secret.txt" not in sess.execute_tool_call({"tool": "glob", "pattern": "**/*"})["matches"]
    assert sess.execute_tool_call({"tool": "search", "query": "TOP_SECRET_VALUE"})["count"] == 0
    assert not sess.execute_tool_call({"tool": "write_file", "path": "vault/new.txt", "content": "x"})["ok"]

    # Non-denied file outside write_paths is readable, but NOT writable.
    assert sess.execute_tool_call({"tool": "read_file", "path": "lib/helper.py"})["ok"]
    res_edit = sess.execute_tool_call({"tool": "apply_edit", "path": "lib/helper.py", "old": "return 2", "new": "return 3"})
    assert not res_edit["ok"] and "Read-only" in res_edit["error"]

    # Writable inside paths scope, and creating a new test file outside denied_paths is allowed.
    assert sess.execute_tool_call({"tool": "apply_edit", "path": "src/app.py", "old": "return 1", "new": "return 42"})["ok"]
    assert sess.execute_tool_call({"tool": "write_file", "path": "tests/test_app.py", "content": "pass\n"})["ok"]

    # safe_lookup also enforces denied_paths and always emits valid JSON when truncated.
    src_lines = {k: v.splitlines() for k, v in snap.items()}
    assert json.loads(safe_lookup(src_lines, [{"file": "vault/secret.txt"}, {"search": "TOP_SECRET_VALUE"}], denied_paths=("vault/**",))) == {"TOP_SECRET_VALUE": []}
    truncated = safe_lookup({"a.py": ["x" * 5000]}, [{"file": "a.py", "line": 1}], max_chars=1000)
    assert isinstance(json.loads(truncated), dict)
    assert expand_guide_paths(("docs/[id].md",), {"docs/[id].md": "ok"}) == ["docs/[id].md"]


def test_separate_agent_sandbox_toggle_default_enabled(tmp_path: Path, monkeypatch):
    calls = {"container": 0}

    def fake_container(*a, **kw):
        calls["container"] += 1
        return {"harness": "py", "exit_code": 0, "stdout": "", "stderr": "", "isolation_tier": "container"}

    monkeypatch.setattr("prkit.agent_loop.find_docker_binary", lambda: "docker")
    monkeypatch.setattr("prkit.agent_loop.run_command_in_container", fake_container)

    repo = tmp_path / "repo"
    _init_repo(repo, {
        "app.py": "def f(): return 1\n",
        ".prkit/project.toml": (
            'schema = 1\nbase = "main"\n'
            '[audit]\nagents = ["a"]\n'
            '[agents.a]\nmode = "agentic_sandbox"\npaths = ["*.py"]\n'
        ),
    })
    profiles = parse_profiles({
        "effort": "high",
        "images": {"python": "python:3.12-slim@sha256:" + "a" * 64},
        "standard": [{"name": "m", "adapter": "mock", "model": "m1"}],
    })
    turn = {"n": 0}

    def mock_handler(route, role, messages):
        turn["n"] += 1
        if turn["n"] % 2 == 1:
            return {"tool_calls": [{"tool": "run_test", "command": ["python", "-V"]}]}
        return {"diagnosis": "ok", "findings": []}

    data_dir = tmp_path / "home"
    state = StateStore(data_dir / "prkit.sqlite")
    eng = AuditEngine(data_dir=data_dir, profiles=profiles, state=state, router=ProviderRouter(profiles, state=state, mock_handler=mock_handler))

    # Default agent_sandbox_enabled=True runs container even though post-patch sandbox_enabled=False.
    eng.run_audit(repo, sandbox_enabled=False, agent_sandbox_enabled=True, audit_date=dt.date(2026, 12, 26))
    assert calls["container"] == 1

    # Explicitly disabling agent_sandbox_enabled blocks container execution.
    eng.run_audit(repo, sandbox_enabled=False, agent_sandbox_enabled=False, audit_date=dt.date(2026, 12, 26))
    assert calls["container"] == 1

    # Same-day second audit must not overwrite the first report file.
    assert (repo / "audits" / "26-12-2026-codebase-audit.md").is_file()
    assert (repo / "audits" / "26-12-2026-codebase-audit-2.md").is_file()


def test_gitlink_submodule_does_not_drop_following_files(tmp_path: Path):
    repo = tmp_path / "sub_repo"
    c1 = _init_repo(repo, {"a.py": "print('a')\n", "z.py": "print('z')\n"})
    _git(repo, "update-index", "--add", "--cacheinfo", f"160000,{c1},m_sub")
    _git(repo, "commit", "-m", "add gitlink")
    _, snap, omitted = read_git_snapshot(repo, ref="HEAD")
    assert "a.py" in snap and "z.py" in snap
    assert "m_sub" in omitted


def test_check_budget_before_claim_and_followup_ids_do_not_collide(tmp_path: Path):
    dd = tmp_path / "home"
    st = StateStore(dd / "prkit.sqlite")
    sc = RepoScope("github.com", 1, 99)
    enr = RepoEnrollment(
        host="github.com", installation_id=1, repo_id=99, full_name="acme/app",
        enabled=True, max_usd_per_pr=1.0,
    )
    st.claim_round(sc, pr_number=1, request_id="initial", head_sha="a" * 40, base_sha="b" * 40)
    st.upsert_role_run(sc, 1, "initial", "security", state="complete", cost_usd=1.5)
    st.update_round(sc, 1, "initial", state="complete")

    class StubGH(GitHubClient):
        def get_pr(self, repo, num):
            return {
                "number": num, "state": "open", "draft": False, "changed_files": 1,
                "base": {"ref": "main", "sha": "b" * 40},
                "head": {"sha": "a" * 40, "repo": {"full_name": "acme/app"}},
            }

        def list_pr_files(self, repo, num):
            return [{"filename": "a.py", "patch": "@@ -1 +1 @@\n-x=1\n+x=2"}]

        def get_snapshot(self, repo, sha):
            return {"a.py": "x=2\n"}

    prof = parse_profiles({"effort": "high", "standard": [{"name": "m", "adapter": "mock", "model": "m1"}]})
    eng = ReviewEngine(data_dir=dd, profiles=prof, state=st, router=ProviderRouter(prof, state=st), github=StubGH())
    with pytest.raises(BudgetExceededError):
        eng.run_review(enr, 1, request_id="followup-1")
    # Must NOT leave a stuck 'reviewing' round lease!
    assert st.get_round(sc, 1, "followup-1") is None

    # Follow-up rounds with shared 6-char prefix get distinct finding IDs.
    enr2 = RepoEnrollment(
        host="github.com", installation_id=1, repo_id=100, full_name="acme/app",
        enabled=True, max_usd_per_pr=5.0,
    )
    def finder(route, role, msgs):
        return {"findings": [{"severity": "high", "path": "a.py", "line": 1, "evidence": "CACHE[k] when a < b via @auth"}]}
    eng2 = ReviewEngine(data_dir=dd, profiles=prof, state=st, router=ProviderRouter(prof, state=st, mock_handler=finder), github=StubGH())
    r1 = eng2.run_review(enr2, 1, request_id="req-followup-1", explicit_role="security")
    r2 = eng2.run_review(enr2, 1, request_id="req-followup-2", explicit_role="security")
    id1 = r1["findings"][0]["id"]
    id2 = r2["findings"][0]["id"]
    assert id1 != id2
    # Local finding preserves code syntax instead of scrub_markdown mangling!
    assert "CACHE[k] when a < b via @auth" in r1["findings"][0]["evidence"]
    assert "CACHEk" in scrub_markdown("CACHE[k] when a < b via @auth")


def test_registry_toml_windows_escaping_and_field_preservation():
    entry = RepoEnrollment(
        host="github.com", installation_id=1, repo_id=10, full_name="org/app",
        enabled=True, app_key_ref=r"file:C:\Users\alice\key.pem",
        publish_check_run=True, trusted_runners={"linux": ("r1",)}, state_dir="custom/state",
        agent_sandbox_enabled=False, max_auto_rounds=3, denied_paths=("secrets/**",),
    )
    reparsed = list(parse_registry(tomllib.loads(render_registry_toml([entry]))).values())[0]
    assert reparsed.app_key_ref == r"file:C:\Users\alice\key.pem"
    assert reparsed.publish_check_run is True
    assert reparsed.trusted_runners == {"linux": ("r1",)}
    assert reparsed.state_dir == "custom/state"
    assert reparsed.agent_sandbox_enabled is False
    assert reparsed.max_auto_rounds == 3
    assert reparsed.denied_paths == ("secrets/**",)


def test_compact_history_avoids_consecutive_user_roles():
    msgs = [{"role": "system", "content": "sys"}, {"role": "user", "content": "init"}]
    for _ in range(4):
        msgs.append({"role": "assistant", "content": json.dumps({"tool_calls": [{"tool": "read_file", "path": "a.py"}]})})
        msgs.append({"role": "user", "content": "result " + "x" * 500})
    sess = AgenticSandboxSession(snapshot={"a.py": "x"}, images={})
    seen_req_roles = []

    def fake_invoke(req):
        seen_req_roles.append([m["role"] for m in req])
        assert SUMMARY_REQUEST in req[-1]["content"]
        return ProviderResponse("r", "mock", "mock", "m", {
            "findings": [], "investigated_facts": ["f"], "files_inspected": [],
            "candidate_findings": [], "open_questions": [],
        })

    compact_history(msgs, 2, sess, fake_invoke)
    for roles in (seen_req_roles[0], [m["role"] for m in msgs]):
        for a, b in zip(roles, roles[1:]):
            assert not (a == b == "user"), f"consecutive user roles in {roles}"


def test_redaction_image_regex_and_1m_fallback(monkeypatch):
    assert "sk_live_" not in clean_line('stripe_key = "sk_live_1234567890abcdefghij"')
    assert clean_line("password = get_user_password") == "password = get_user_password"
    assert is_private_path("prod.env")
    assert FALLBACK_WINDOW == 1_000_000

    assert SAFE_IMAGE_RE.fullmatch("python:3.12-slim@sha256:" + "a" * 64)
    assert SAFE_IMAGE_RE.fullmatch("ghcr.io/acme/python-ci@sha256:" + "b" * 64)

    monkeypatch.setattr("prkit.sandbox.run_command_in_container", lambda *a, **kw: {
        "harness": "unittest", "exit_code": -1, "timeout": True, "stdout": "", "stderr": "timed out", "isolation_tier": "container",
    })
    res = validate_patch_in_sandbox(
        {"a.py": "x=1\n"},
        {"a.py": "x=2\n", "test_a.py": "pass\n"},
        {"python": "ghcr.io/acme/python-ci@sha256:" + "b" * 64},
        enabled=True,
        docker_bin="docker",
    )
    assert res["status"] == "unconfirmed" and res["reason"] == "test_timeout"
    assert res["isolation_tier"] == "container"


def test_audit_budget_enforced_and_invalid_report_format_rejected_early(tmp_path: Path):
    repo = tmp_path / "repo"
    _init_repo(repo, {
        "a.py": "x=1\n",
        ".prkit/project.toml": (
            'schema = 1\nbase = "main"\n'
            '[audit]\nreport_filename_format = "{unknown}.md"\nagents = ["a"]\n'
            '[agents.a]\npaths = ["*.py"]\n'
        ),
    })
    prof = parse_profiles({"effort": "high", "standard": [{"name": "m", "adapter": "mock", "model": "m1"}]})
    calls = {"n": 0}
    def handler(*a):
        calls["n"] += 1
        return {"findings": []}
    eng = AuditEngine(data_dir=tmp_path / "h", profiles=prof, state=StateStore(tmp_path / "h/prkit.sqlite"), router=ProviderRouter(prof, mock_handler=handler))
    with pytest.raises(ConfigError, match="unknown"):
        eng.run_audit(repo)
    assert calls["n"] == 0

    # Budget enforced across sequential agents.
    repo2 = tmp_path / "repo2"
    _init_repo(repo2, {
        "a.py": "x=1\n",
        ".prkit/project.toml": (
            'schema = 1\nbase = "main"\n'
            '[audit]\nmax_tokens_per_audit = 1\nagents = ["a", "b"]\n'
            '[agents.a]\npaths = ["*.py"]\n'
            '[agents.b]\npaths = ["*.py"]\n'
        ),
    })
    prof_seq = parse_profiles({"effort": "high", "workers": 1, "standard": [{"name": "m", "adapter": "mock", "model": "m1"}]})
    eng2 = AuditEngine(data_dir=tmp_path / "h2", profiles=prof_seq, state=StateStore(tmp_path / "h2/prkit.sqlite"), router=ProviderRouter(prof_seq, mock_handler=handler))
    with pytest.raises(BudgetExceededError):
        eng2.run_audit(repo2)


def test_max_auto_rounds_and_webhook_repo_id_verification(tmp_path: Path):
    data_dir = tmp_path / "home"
    pr = {
        "number": 5, "state": "open", "draft": False, "changed_files": 1,
        "created_at": "2026-12-26T10:00:00Z", "updated_at": "2026-12-26T10:05:00Z",
        "base": {"ref": "main", "sha": "1" * 40},
        "head": {"ref": "feat", "sha": "a" * 40, "repo": {"full_name": "acme/demo"}},
    }
    class GH(GitHubClient):
        def list_open_prs(self, repo, *, etag=""):
            return 200, [pr], '"e1"'
        def get_pr(self, repo, num):
            return pr
        def list_pr_files(self, repo, num):
            return [{"filename": "a.py", "patch": "@@ -1 +1 @@\n-x=0\n+x=1"}]
        def get_snapshot(self, repo, sha):
            return {"a.py": "x=1\n"}

    prof = parse_profiles(tomllib.loads(render_default_profiles_toml(include_mock=True)))
    st = StateStore(data_dir / "prkit.sqlite")
    enr = RepoEnrollment(
        host="github.com", installation_id=1, repo_id=50, full_name="acme/demo",
        enabled=True, max_auto_rounds=2,
    )
    svc = CoordinatorService(ReviewEngine(data_dir=data_dir, profiles=prof, state=st, router=ProviderRouter(prof, state=st), github=GH()))

    # Round 1 (initial)
    r1 = svc.reconcile_repo(enr)
    assert r1["processed"][0]["round"] == "initial"
    # Same SHA -> skipped
    r_same = svc.reconcile_repo(enr)
    assert r_same["processed"][0]["action"] == "existing_complete"
    # New SHA -> round 2 (auto-2)
    pr["head"]["sha"] = "b" * 40
    r2 = svc.reconcile_repo(enr)
    assert r2["processed"][0]["round"] == "auto-2"
    # Third SHA -> capped by max_auto_rounds=2
    pr["head"]["sha"] = "c" * 40
    r3 = svc.reconcile_repo(enr)
    assert r3["processed"][0]["action"] == "existing_complete"

    # Webhook repo ID mismatch rejected
    payload = json.dumps({"action": "opened", "repository": {"id": 999, "full_name": "evil/repo"}, "pull_request": {"number": 5}}).encode()
    sig = "sha256=" + hmac.new(b"sec", payload, hashlib.sha256).hexdigest()
    with pytest.raises(PolicyError, match="repository ID"):
        svc.handle_webhook(secret="sec", delivery_id="d1", event="pull_request", signature_header=sig, payload_bytes=payload, enrollment=enr)

    sched = plan_service_schedule(interval_minutes=10)
    assert "*/10 * * * *" in sched["posix_cron"]
    assert "Register-ScheduledTask" in sched["windows_powershell"]


def test_cli_crud_provider_agent_audit_config_and_exit_codes(tmp_path: Path):
    data_dir = tmp_path / "home"
    repo = tmp_path / "proj"
    _init_repo(repo, {"README.md": "hi\n", "src/main.py": "print(1)\n"})

    assert run_cli(["--data-dir", str(data_dir), "setup", "--demo-profile"])[0] == EXIT_OK
    assert run_cli([
        "--data-dir", str(data_dir), "provider", "add",
        "--profile", "audit_fast", "--name", "loc-1", "--adapter", "local",
        "--model", "qwen-coder", "--effort", "medium",
    ])[0] == EXIT_OK
    assert run_cli(["--data-dir", str(data_dir), "provider", "set-role", "--role", "security", "--profile", "audit_fast"])[0] == EXIT_OK
    assert run_cli([
        "--data-dir", str(data_dir), "provider", "set-image",
        "--runtime", "python", "--image", "python:3.12-slim@sha256:" + "1" * 64,
    ])[0] == EXIT_OK
    cfg = load_profiles(data_dir)
    assert "audit_fast" in cfg.profiles and cfg.roles["security"] == "audit_fast"
    assert cfg.images["python"].startswith("python:3.12-slim@sha256:")
    assert run_cli(["--data-dir", str(data_dir), "provider", "remove", "--profile", "audit_fast", "--name", "loc-1"])[0] == EXIT_OK

    # Agent CRUD + exit code 4 on missing guide in agent validate
    assert run_cli([
        "--repo-dir", str(repo), "agent", "add", "--name", "backend",
        "--role", "Backend Auditor", "--goal", "Check SQL",
        "--effort", "max", "--mode", "agentic_sandbox",
        "--paths", "src/**", "--denied-paths", "secrets/**",
        "--guides", "missing.md", "--pr-trigger", "paths",
    ])[0] == EXIT_OK
    code, val = run_cli(["--repo-dir", str(repo), "agent", "validate"])
    assert code == EXIT_POLICY_ERROR and val["valid"] is False

    assert run_cli([
        "--repo-dir", str(repo), "audit", "config",
        "--schedule-utc", "03:30", "--agents", "backend",
        "--max-usd", "5.0", "--max-tokens", "100000",
        "--denied-paths", "private/**,keys/**", "--no-agent-sandbox",
    ])[0] == EXIT_OK
    man = load_project_manifest(repo)
    assert man.audit.schedule_utc == "03:30"
    assert man.audit.max_usd_per_audit == 5.0
    assert man.denied_paths == ("private/**", "keys/**")
    assert man.agent_sandbox_enabled is False
    assert man.agents["backend"].denied_paths == ("secrets/**",)

    assert run_cli(["--repo-dir", str(repo), "agent", "remove", "--name", "backend"])[0] == EXIT_OK
    assert "backend" not in load_project_manifest(repo).agents

    # doctor returns exit code 4 when manifest is corrupted
    (repo / ".prkit" / "project.toml").write_text("not valid toml [[[", encoding="utf-8")
    code, doc = run_cli(["--data-dir", str(data_dir), "--repo-dir", str(repo), "doctor"])
    assert code == EXIT_POLICY_ERROR and doc["project_manifest"]["valid"] is False

    # audit schedule --no-approve-external omits flag
    code, sched = run_cli(["--repo-dir", str(repo), "audit", "schedule", "--time", "04:00", "--no-approve-external"])
    assert code == EXIT_OK and "--approve-external" not in sched["command"]
    assert run_cli(["--data-dir", str(data_dir), "service", "schedule", "--interval-minutes", "15"])[0] == EXIT_OK
