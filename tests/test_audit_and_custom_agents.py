"""Behavioral tests for general agents, efforts, providers, PR scoping, and codebase audits."""
from __future__ import annotations

import datetime as dt
import json
import subprocess
import tomllib
from pathlib import Path

import pytest

from prkit.audit import AuditEngine, plan_audit_schedule
from prkit.cli import run_cli
from prkit.config import parse_profiles, parse_project_manifest
from prkit.errors import ConfigError, PolicyError
from prkit.providers import ProviderRouter, build_request
from prkit.roles import matches_path_scope, select_roles
from prkit.state import StateStore


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def test_general_efforts_and_openai_compatible_adapter():
    cfg = parse_profiles(tomllib.loads("""
        effort = "max"
        workers = 2
        timeout = 60
        cooldown = 30
        max_tokens = 8192

        [[standard]]
        name = "go-max"
        adapter = "opencode_go"
        model = "deepseek-v4.1-flash"
        thinking = true
        api_key_ref = "env:GO_KEY"

        [[standard]]
        name = "or-fallback"
        adapter = "openrouter"
        model = "deepseek/deepseek-v4.1-flash-1214"
        endpoint = "relace/prime"
        reported = "Relace"
        api_key_ref = "env:OR_KEY"

        [[custom]]
        name = "compat-route"
        adapter = "openai_compatible"
        model = "qwen-2.5-coder"
        base_url = "https://api.example.com/v1/chat/completions"
        thinking = true
        effort = "medium"
        api_key_ref = "env:COMPAT_KEY"
    """))
    assert cfg.effort == "max"
    assert cfg.default_profile == "standard"
    assert "custom" in cfg.profiles

    msgs = [{"role": "user", "content": "hi"}]
    # OpenCode Go passes "max" directly, or per-call override "medium"
    _, go_max, _ = build_request(cfg.profiles["standard"][0], cfg, "s1", msgs, "k1")
    assert go_max["reasoning_effort"] == "max"
    _, go_med, _ = build_request(cfg.profiles["standard"][0], cfg, "s1", msgs, "k1", effort="medium")
    assert go_med["reasoning_effort"] == "medium"

    # OpenRouter maps "max" -> "high" when route.effort is not explicitly pinned
    _, or_pay, _ = build_request(cfg.profiles["standard"][1], cfg, "s1", msgs, "k2", effort="max")
    assert or_pay["reasoning"]["effort"] == "high"

    # Generic openai_compatible route uses its configured base_url and route effort
    url, compat_pay, hdrs = build_request(cfg.profiles["custom"][0], cfg, "s1", msgs, "k3", effort="low")
    assert url == "https://api.example.com/v1/chat/completions"
    assert compat_pay["reasoning_effort"] == "medium"
    assert hdrs["Authorization"] == "Bearer k3"

    # Invalid effort rejected
    with pytest.raises(ConfigError, match="effort"):
        parse_profiles({
            "effort": "ultra",
            "standard": [{"name": "m", "adapter": "mock", "model": "m1"}],
        })

    # Insecure http:// remote openai_compatible rejected
    bad_cfg = parse_profiles({
        "effort": "high",
        "standard": [{
            "name": "bad",
            "adapter": "openai_compatible",
            "model": "m1",
            "base_url": "http://remote.example.com/v1/chat/completions",
        }],
    })
    with pytest.raises(PolicyError, match="https:// or loopback"):
        build_request(bad_cfg.profiles["standard"][0], bad_cfg, "s1", msgs, "k")


def test_custom_agents_path_scoping_and_pr_trigger():
    manifest = parse_project_manifest(tomllib.loads("""
        schema = 1
        base = "main"
        review_profile = "standard"
        automatic_roles = ["security"]

        [audit]
        schedule_utc = "02:00"
        report_dir = "audits"
        agents = ["backend_api", "frontend_ui"]

        [agents.backend_api]
        role = "Backend API Auditor"
        goal = "Check auth and SQL queries."
        effort = "max"
        guides = ["docs/api.md"]
        paths = ["server/**"]
        exclude_paths = ["server/tests/**"]
        pr_trigger = "paths"
        audit_enabled = true

        [agents.frontend_ui]
        role = "Frontend UI Auditor"
        goal = "Check React state and XSS."
        effort = "high"
        guides = ["docs/ui.md"]
        paths = ["web/**"]
        pr_trigger = "paths"
        audit_enabled = true
    """))

    assert manifest.audit.schedule_utc == "02:00"
    assert manifest.effective_guides("backend_api") == ("docs/api.md",)
    assert matches_path_scope("server/auth.py", ("server/**",), ("server/tests/**",))
    assert not matches_path_scope("server/tests/test_auth.py", ("server/**",), ("server/tests/**",))
    assert not matches_path_scope("web/index.tsx", ("server/**",), ())

    # Only backend_api triggers when only server/ files changed
    roles_backend = select_roles(manifest, {"server/auth.py"})
    assert "security" in roles_backend
    assert "backend_api" in roles_backend
    assert "frontend_ui" not in roles_backend


def test_end_to_end_codebase_audit_report_and_explicit_approval(tmp_path: Path):
    repo = tmp_path / "sample_repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "dev@example.invalid")
    _git(repo, "config", "user.name", "Dev")

    (repo / "docs").mkdir()
    (repo / "docs" / "rules.md").write_text("Rule 1: Always check tenant_id before returning records.\n", encoding="utf-8")
    (repo / "backend").mkdir()
    (repo / "backend" / "store.py").write_text(
        "def get_item(items, tenant_id, item_id):\n"
        "    item = items.get(item_id)\n"
        "    return item\n",
        encoding="utf-8",
    )
    (repo / "frontend").mkdir()
    (repo / "frontend" / "view.js").write_text("export function render(x) { return String(x); }\n", encoding="utf-8")
    (repo / ".prkit").mkdir()
    (repo / ".prkit" / "project.toml").write_text(
        'schema = 1\n'
        'base = "main"\n'
        'review_profile = "standard"\n'
        'automatic_roles = ["backend_auditor"]\n\n'
        '[audit]\n'
        'schedule_utc = "02:00"\n'
        'report_dir = "audits"\n'
        'agents = ["backend_auditor", "frontend_auditor"]\n'
        'lookup_rounds = 1\n\n'
        '[agents.backend_auditor]\n'
        'role = "Backend Security & Bug Auditor"\n'
        'goal = "Catch missing tenant checks."\n'
        'effort = "max"\n'
        'guides = ["docs/rules.md"]\n'
        'paths = ["backend/**"]\n'
        'audit_enabled = true\n\n'
        '[agents.frontend_auditor]\n'
        'role = "Frontend Auditor"\n'
        'goal = "Catch UI bugs."\n'
        'effort = "high"\n'
        'paths = ["frontend/**"]\n'
        'audit_enabled = true\n',
        encoding="utf-8",
    )
    (repo / ".gitignore").write_text("audits/\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial commit")
    _git(repo, "checkout", "-b", "audit-fixes")

    data_dir = tmp_path / "prkit_home"
    profiles = parse_profiles({
        "effort": "high",
        "workers": 2,
        "standard": [{"name": "mock-1", "adapter": "mock", "model": "deepseek-mock"}],
    })
    state = StateStore(data_dir / "prkit.sqlite")

    observed_calls: dict[str, list[dict[str, str]]] = {}

    def mock_handler(route, role, messages):
        observed_calls[role] = messages
        if role == "backend_auditor":
            # Verify backend_auditor received docs/rules.md and backend/store.py, NOT frontend/view.js
            user_msg = messages[1]["content"]
            assert "Always check tenant_id" in user_msg
            assert "backend/store.py" in user_msg
            assert "frontend/view.js" not in user_msg
            if len(messages) == 2:
                return {"lookups": [{"file": "backend/store.py", "line": 1}]}
            return {
                "diagnosis": "Missing tenant_id check in get_item",
                "findings": [
                    {
                        "category": "security",
                        "severity": "high",
                        "path": "backend/store.py",
                        "line": 3,
                        "evidence": "get_item returns record without verifying tenant_id matches",
                        "reproduction": "get_item({'1': {'tenant_id': 'a'}}, 'b', '1')",
                        "consequence": "Cross-tenant data leak",
                        "proposed_fix": "Verify item['tenant_id'] == tenant_id before returning",
                        "edits": [
                            {
                                "path": "backend/store.py",
                                "old": "    item = items.get(item_id)\n    return item",
                                "new": "    item = items.get(item_id)\n    if not item or item.get('tenant_id') != tenant_id:\n        return None\n    return item",
                            },
                            {
                                "path": "backend/test_store.py",
                                "old": "",
                                "new": (
                                    "import unittest\n"
                                    "from backend.store import get_item\n\n"
                                    "class TestStore(unittest.TestCase):\n"
                                    "    def test_tenant_isolation(self):\n"
                                    "        items = {'1': {'tenant_id': 'a', 'v': 42}}\n"
                                    "        self.assertIsNone(get_item(items, 'b', '1'))\n"
                                    "        self.assertEqual(get_item(items, 'a', '1')['v'], 42)\n"
                                ),
                            },
                        ],
                    }
                ],
            }
        # frontend_auditor
        user_msg = messages[1]["content"]
        assert "frontend/view.js" in user_msg
        assert "backend/store.py" not in user_msg
        return {"diagnosis": "Clean frontend", "findings": []}

    router = ProviderRouter(profiles, state=state, mock_handler=mock_handler)
    engine = AuditEngine(data_dir=data_dir, profiles=profiles, state=state, router=router)

    result = engine.run_audit(
        repo,
        repo_key="acme/sample",
        audit_date=dt.date(2026, 12, 25),
        external_approved=False,
    )
    assert result["state"] == "complete"
    assert result["findings_total"] == 1
    assert result["findings_open"] == 1
    assert result["agents"]["backend_auditor"]["effort"] == "max"
    assert result["agents"]["frontend_auditor"]["effort"] == "high"
    assert result["agents"]["backend_auditor"]["attempts"] == 2  # lookup + final

    # Report file created at audits/25-12-2026-codebase-audit.md and working tree stays clean
    report_path = repo / "audits" / "25-12-2026-codebase-audit.md"
    assert report_path.is_file()
    report_text = report_path.read_text(encoding="utf-8")
    assert "# 25/12/2026 Codebase Audit" in report_text
    assert "A-backend_auditor-1" in report_text
    assert _git(repo, "status", "--porcelain") == ""  # audits/ is gitignored; no code touched!

    # Show finding + explicit accept --apply
    shown = engine.show_finding(result["audit_id"], "A-backend_auditor-1")
    assert shown["patch"] and "tenant_id" in shown["patch"]

    run_cli(["setup", "--data-dir", str(data_dir), "--demo-profile"])
    code, preview = run_cli(["audit", "accept", "--finding", "A-backend_auditor-1",
                             "--dry-run", "--repo-dir", str(repo), "--data-dir", str(data_dir)])
    assert code == 0 and preview["apply"]["dry_run"]
    assert engine.get_audit_view(result["audit_id"])["findings_open"] == 1
    assert _git(repo, "status", "--porcelain") == ""

    decided = engine.decide_finding(
        result["audit_id"],
        "A-backend_auditor-1",
        action="accept",
        apply_patch=True,
        repo_dir=repo,
    )
    assert decided["finding"]["resolution"] == "resolved"
    assert decided["apply"]["applied"] is True
    assert (repo / "backend" / "test_store.py").is_file()

    # Run the reviewer-proposed regression test locally to prove it passes!
    proc = subprocess.run(
        ["python", "-m", "unittest", "discover", "-s", "backend", "-p", "test_store.py"],
        cwd=str(repo),
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr

    # Schedule command output check
    sched = plan_audit_schedule(repo_dir=repo, schedule_utc="02:00")
    assert sched["schedule_utc"] == "02:00"
    assert "0 2 * * *" in sched["posix_cron"]
    assert "Register-ScheduledTask" in sched["windows_powershell"]


def test_cli_audit_flow_and_init_audit(tmp_path: Path):
    data_dir = tmp_path / "home"
    repo = tmp_path / "cli_repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "dev@example.invalid")
    _git(repo, "config", "user.name", "Dev")
    (repo / "src").mkdir()
    (repo / "src" / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")

    code, _ = run_cli(["--data-dir", str(data_dir), "setup", "--demo-profile"])
    assert code == 0

    code, init_out = run_cli(["--repo-dir", str(repo), "init", "--audit"])
    assert code == 0
    assert (repo / ".prkit" / "project.toml").is_file()
    assert "[audit]" in (repo / ".prkit" / "project.toml").read_text(encoding="utf-8")
    _git(repo, "add", ".prkit/project.toml")
    _git(repo, "commit", "-m", "add prkit manifest")

    code, run_out = run_cli([
        "--data-dir", str(data_dir),
        "--repo-dir", str(repo),
        "audit", "run",
        "--date", "2026-12-25",
        "--json",
    ])
    assert code == 0
    assert run_out["state"] == "complete"
    assert Path(run_out["report_path"]).name == "25-12-2026-codebase-audit.md"

    code, list_out = run_cli(["--data-dir", str(data_dir), "audit", "list", "--json"])
    assert code == 0
    assert len(list_out["audits"]) == 1

    code, sched_out = run_cli(["--repo-dir", str(repo), "audit", "schedule", "--json"])
    assert code == 0
    assert sched_out["schedule_utc"] == "02:00"


def test_span_redaction_no_false_positives_and_decoupled_paths():
    from prkit.patches import is_safe_finding_path, is_safe_patch_path
    from prkit.redact import clean_line, contains_pem_private_key, is_private_path

    # Real source code files like credentials.rs are NOT private secret files
    assert not is_private_path("sample-app/desktop/src-tauri/src/commands/credentials.rs")
    assert is_private_path("config/credentials.json")
    assert is_private_path(".aws/credentials")
    assert is_private_path(".ssh/id_rsa")
    assert is_private_path("infra/prod.tfvars")

    # Mentioning -----BEGIN in source code does NOT trigger PEM block drop
    assert not contains_pem_private_key('const marker = "-----BEGIN PRIVATE KEY-----";')
    assert contains_pem_private_key("-----BEGIN PRIVATE KEY-----\n" + ("A" * 64) + "\n-----END PRIVATE KEY-----")

    # Span-level redaction preserves surrounding code & long lines (> 600 chars)
    long_line = "x = " + ("a" * 800) + " # ok"
    assert len(clean_line(long_line)) == len(long_line)
    masked = clean_line('const jwt = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.abc123def456"; return ok;')
    assert "[redacted]" in masked
    assert "return ok;" in masked

    # Finding paths allow CI workflows & Next.js dynamic routes; patch auto-apply still protects workflows
    assert is_safe_finding_path(".github/workflows/ci.yml")
    assert not is_safe_patch_path(".github/workflows/ci.yml")
    assert is_safe_finding_path("app/[id]/page.tsx")
    assert is_safe_patch_path("app/[id]/page.tsx")


def test_gemini_adapter_local_private_and_5xx_cooldown(monkeypatch, tmp_path: Path):
    from prkit.errors import ProviderError
    from prkit.providers import parse_provider_payload

    cfg = parse_profiles(tomllib.loads("""
        effort = "max"
        workers = 2
        timeout = 60
        cooldown = 120
        max_tokens = 8192

        [[standard]]
        name = "gem-1"
        adapter = "gemini"
        model = "gemini-2.5-pro"
        thinking = true
        api_key_ref = "env:GEM_KEY"

        [[standard]]
        name = "lan-local"
        adapter = "local"
        model = "qwen-coder"
        base_url = "http://100.64.0.10:11434/v1/chat/completions"
        allow_remote_private = true
    """))
    msgs = [{"role": "system", "content": "sys"}, {"role": "user", "content": "check"}]
    url, pay, hdrs = build_request(cfg.profiles["standard"][0], cfg, "s1", msgs, "gk")
    assert "gemini-2.5-pro:generateContent" in url
    assert hdrs["x-goog-api-key"] == "gk"
    assert pay["generationConfig"]["thinkingConfig"]["thinkingBudget"] == 24576

    parsed = parse_provider_payload(
        cfg.profiles["standard"][0],
        {
            "responseId": "r1",
            "modelVersion": "gemini-2.5-pro",
            "candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": '{"findings":[]}'}]}}],
            "usageMetadata": {"promptTokenCount": 50, "candidatesTokenCount": 10},
        },
        0.2,
    )
    assert parsed.provider == "gemini"
    assert parsed.prompt_tokens == 50

    # Local with allow_remote_private=true succeeds for non-loopback LAN/Tailscale URL
    l_url, _, _ = build_request(cfg.profiles["standard"][1], cfg, "s1", msgs, "")
    assert "100.64.0.10" in l_url

    # 5xx triggers cooldown on gem-1 so subsequent calls fail over immediately
    monkeypatch.setenv("GEM_KEY", "dummy")
    state = StateStore(tmp_path / "cd.sqlite")
    seen: list[str] = []

    def fake_post(u, p, h, t):
        seen.append(u)
        if "gemini" in u:
            raise ProviderError("503 down")
        return {"model": "qwen-coder", "choices": [{"finish_reason": "stop", "message": {"content": '{"findings":[]}'}}]}

    router = ProviderRouter(cfg, state=state, http_post=fake_post)
    r1 = router.invoke("security", "s1", msgs, external_approved=True)
    assert r1.adapter == "local"
    r2 = router.invoke("security", "s2", msgs, external_approved=True)
    assert r2.adapter == "local"
    assert len([u for u in seen if "gemini" in u]) == 1  # skipped on 2nd call due to cooldown


def test_multi_turn_agentic_sandbox_write_test_and_verify(tmp_path: Path, monkeypatch):
    import os

    image = os.environ.get("PRKIT_TEST_PYTHON_IMAGE")
    if not image:
        # Offline contract test. Set PRKIT_TEST_PYTHON_IMAGE to exercise the real container.
        image = "python@sha256:" + "0" * 64

        def container(runtime, files, cmd, digest, **kw):
            assert digest == image and "test_calc.py" in files
            fixed = "if b == 0" in files["calc.py"]
            return {"harness": " ".join(cmd), "exit_code": 0 if fixed else 1,
                    "stderr": "" if fixed else "ZeroDivisionError", "isolation_tier": "container"}

        for module in ("prkit.agent_loop", "prkit.sandbox"):
            monkeypatch.setattr(module + ".find_docker_binary", lambda: "docker")
            monkeypatch.setattr(module + ".run_command_in_container", container)

    repo = tmp_path / "agentic_repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "dev@example.invalid")
    _git(repo, "config", "user.name", "Dev")
    (repo / "calc.py").write_text("def divide(a, b):\n    return a / b\n", encoding="utf-8")
    (repo / ".prkit").mkdir()
    (repo / ".prkit" / "project.toml").write_text(
        'schema = 1\n'
        'base = "main"\n'
        '[audit]\n'
        'agents = ["bug_hunter"]\n\n'
        '[agents.bug_hunter]\n'
        'role = "Agentic Bug Hunter"\n'
        'goal = "Find bugs, write new tests, and verify fixes in sandbox."\n'
        'mode = "agentic_sandbox"\n'
        'max_turns = 6\n'
        'effort = "max"\n'
        'paths = ["**/*.py"]\n',
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")

    data_dir = tmp_path / "home"
    profiles = parse_profiles({"effort": "max", "images": {"python": image}, "standard": [{"name": "m", "adapter": "mock", "model": "mock-ag"}]})
    state = StateStore(data_dir / "prkit.sqlite")
    turn = {"n": 0}

    def agentic_mock(route, role, messages):
        turn["n"] += 1
        if turn["n"] == 1:
            # Turn 1: agent writes a brand-new test file and runs it -> should FAIL against buggy calc.py
            return {
                "tool_calls": [
                    {
                        "tool": "write_file",
                        "path": "test_calc.py",
                        "content": (
                            "import unittest\n"
                            "from calc import divide\n"
                            "class T(unittest.TestCase):\n"
                            "    def test_zero(self):\n"
                            "        self.assertIsNone(divide(10, 0))\n"
                        ),
                    },
                    {"tool": "run_test", "test_path": "test_calc.py"},
                ]
            }
        if turn["n"] == 2:
            # Verify failure output (ZeroDivisionError) was returned to the agent!
            assert "ZeroDivisionError" in messages[-1]["content"]
            # Turn 2: agent fixes calc.py in the ephemeral sandbox and re-runs test -> should PASS
            return {
                "tool_calls": [
                    {
                        "tool": "apply_edit",
                        "path": "calc.py",
                        "old": "    return a / b",
                        "new": "    if b == 0:\n        return None\n    return a / b",
                    },
                    {"tool": "run_test", "test_path": "test_calc.py"},
                ]
            }
        # Turn 3: verify test passed in sandbox, then emit verified finding
        assert '"exit_code": 0' in messages[-1]["content"]
        return {
            "diagnosis": "Zero division bug verified with new test",
            "findings": [
                {
                    "category": "bug",
                    "severity": "high",
                    "path": "calc.py",
                    "line": 2,
                    "evidence": "divide(a, 0) raises unhandled ZeroDivisionError",
                    "proposed_fix": "Return None when b == 0",
                    "edits": [
                        {
                            "path": "calc.py",
                            "old": "    return a / b",
                            "new": "    if b == 0:\n        return None\n    return a / b",
                        },
                        {
                            "path": "test_calc.py",
                            "old": "",
                            "new": (
                                "import unittest\n"
                                "from calc import divide\n"
                                "class T(unittest.TestCase):\n"
                                "    def test_zero(self):\n"
                                "        self.assertIsNone(divide(10, 0))\n"
                            ),
                        },
                    ],
                }
            ],
        }

    router = ProviderRouter(profiles, state=state, mock_handler=agentic_mock)
    engine = AuditEngine(data_dir=data_dir, profiles=profiles, state=state, router=router)
    res = engine.run_audit(repo, repo_key="acme/calc", audit_date=dt.date(2026, 12, 25), sandbox_enabled=True)
    assert res["state"] == "complete"
    assert res["findings_total"] == 1
    assert res["findings"][0]["validation"] == "regression-pass"
    assert len(res["findings"][0]["validation_detail"]["agent_test_runs"]) == 2
    # Real repository on disk must remain 100% untouched!
    assert not (repo / "test_calc.py").exists()
    assert "if b == 0" not in (repo / "calc.py").read_text(encoding="utf-8")


def test_cli_crud_atomic_enroll_and_ctypes_dpapi(tmp_path: Path):
    data_dir = tmp_path / "crud_home"
    code, _ = run_cli(["--data-dir", str(data_dir), "setup", "--wizard", "--provider", "gemini", "--model", "gemini-2.5-pro"])
    assert code == 0
    assert "gemini-2.5-pro" in (data_dir / "profiles.toml").read_text(encoding="utf-8")

    # Secret store round-trip (uses native Win32 ctypes DPAPI on Windows, mode-0600 on POSIX)
    from prkit.secrets import SecretStore
    ss = SecretStore(data_dir)
    ss.set("my_key", "super-secret-value-123")
    assert ss.get("my_key") == "super-secret-value-123"
    code, sec_list = run_cli(["--data-dir", str(data_dir), "secret", "list"])
    assert code == 0 and sec_list["secrets"] == ["my_key"]

    # Atomic repo enroll, duplicate rejection without corrupting registry, list, disable, remove
    code, _ = run_cli(["--data-dir", str(data_dir), "repo", "enroll", "--repo", "acme/one", "--repo-id", "101", "--approve-external"])
    assert code == 0
    with pytest.raises(ConfigError, match="Duplicate"):
        run_cli(["--data-dir", str(data_dir), "repo", "enroll", "--repo", "acme/one", "--repo-id", "101"])
    code, listed = run_cli(["--data-dir", str(data_dir), "repo", "list"])
    assert code == 0 and len(listed["repos"]) == 1 and listed["repos"][0]["enabled"] is True

    code, _ = run_cli(["--data-dir", str(data_dir), "repo", "disable", "--repo", "acme/one"])
    assert code == 0
    code, listed = run_cli(["--data-dir", str(data_dir), "repo", "list"])
    assert listed["repos"][0]["enabled"] is False

    code, _ = run_cli(["--data-dir", str(data_dir), "repo", "remove", "--repo", "acme/one"])
    assert code == 0
    code, listed = run_cli(["--data-dir", str(data_dir), "repo", "list"])
    assert listed["repos"] == []


def test_agentic_audit_bounds_inline_chars_and_skips_binary_assets(tmp_path: Path):
    from prkit.audit import AGENTIC_DEFAULT_INLINE_CHARS, build_audit_messages, read_git_snapshot

    repo = tmp_path / "big-repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "Test")
    (repo / "app.py").write_text("x = 1\n" * 4000, encoding="utf-8")
    (repo / "big.py").write_text("y = 2\n" * 25000, encoding="utf-8")
    (repo / "icon.icns").write_text("fake-text-icns-asset", encoding="utf-8")
    (repo / "font.woff2").write_text("fake-text-woff2-asset", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")

    _, snap, omitted = read_git_snapshot(repo, ref="HEAD")
    assert "app.py" in snap and "big.py" in snap
    assert "icon.icns" not in snap and "icon.icns" in omitted
    assert "font.woff2" not in snap and "font.woff2" in omitted

    msgs = build_audit_messages(
        agent_name="core",
        agent=None,
        assigned_files=["app.py", "big.py"],
        snapshot=snap,
        guide_paths=(),
        max_chars=0,
        agentic_mode=True,
    )
    user_payload = msgs[1]["content"]
    assert '"assigned_file_count": 2' in user_payload
    assert '"assigned_files": ["app.py", "big.py"]' in user_payload
    assert len(user_payload) < AGENTIC_DEFAULT_INLINE_CHARS + 10_000


def test_agentic_loop_warns_final_turn_and_forces_synthesis(tmp_path: Path):
    from prkit.agent_loop import AgenticSandboxSession, run_agentic_loop

    profiles = parse_profiles({
        "effort": "high",
        "standard": [{"name": "mock", "adapter": "mock", "model": "m1"}],
    })
    seen_last_messages: list[str] = []

    def stubborn_mock(route, role, messages):
        last_user = messages[-1]["content"]
        seen_last_messages.append(last_user)
        if "Tool budget exhausted" in last_user:
            return {"diagnosis": "synthesized", "findings": []}
        return {"tool_calls": [{"tool": "list_dir", "path": "."}]}

    router = ProviderRouter(profiles, state=StateStore(tmp_path / "loop.sqlite"), mock_handler=stubborn_mock)
    session = AgenticSandboxSession(snapshot={"a.py": "x = 1\n"}, images={}, test_profiles={})
    final_resp, attempts, *_ = run_agentic_loop(
        router=router,
        role="core",
        session_id="s-wrap",
        messages=[{"role": "user", "content": "audit"}],
        session=session,
        max_turns=2,
    )
    assert final_resp is not None
    assert final_resp.parsed == {"diagnosis": "synthesized", "findings": []}
    assert attempts == 4  # t0, t1, t2 (still tool_calls), final forced synthesis
    assert "Remaining tool-call turns: 1" in seen_last_messages[1]
    assert "FINAL turn (0 tool-call turns remaining)" in seen_last_messages[2]
    assert "Tool budget exhausted" in seen_last_messages[3]



