"""PRKit command-line interface with stable JSON output and documented exit codes."""
from __future__ import annotations

import argparse
import difflib
import getpass
import json
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any

from prkit import SCHEMA_VERSION, __version__
from dataclasses import replace
from prkit.audit import AuditEngine, plan_audit_schedule
from prkit.benchmark import format_benchmark_markdown, run_benchmark
from prkit.config import (
    AgentConfig,
    AuditConfig,
    ProfilesConfig,
    ProjectManifest,
    RepoEnrollment,
    RouteConfig,
    find_enrollment,
    load_profiles,
    load_project_manifest,
    load_registry,
    parse_profiles,
    parse_project_manifest,
    parse_registry,
    render_default_profiles_toml,
    render_profiles_toml,
    render_project_manifest_from_obj,
    render_project_manifest_toml,
    render_registry_toml,
)
from prkit.demo import run_demo
from prkit.engine import ReviewEngine
from prkit.errors import (
    EXIT_ACTION_REQUIRED,
    EXIT_ERROR,
    EXIT_OK,
    EXIT_PENDING,
    EXIT_POLICY_ERROR,
    ConfigError,
    PRKitError,
    PolicyError,
)
from prkit.github import GitHubClient, mint_installation_token
from prkit.poller import CoordinatorService, plan_service_schedule
from prkit.providers import ProviderRouter
from prkit.runners import diagnose_network, discover_host, generate_ci_workflow, plan_host_registration, validate_suites
from prkit.sandbox import find_docker_binary
from prkit.secrets import SecretStore, default_data_dir
from prkit.state import StateStore, cache_stats

AGENTS_START = "<!-- prkit:agents:start -->"
AGENTS_END = "<!-- prkit:agents:end -->"
AGENTS_BLOCK = f"""{AGENTS_START}
## Independent AI Peer Review (PRKit)

Before merging a pull request, check PRKit review status and resolve every finding with evidence:

1. `prkit status --pr <N> --json`
2. `prkit review list --pr <N> --json`
3. `prkit review show --pr <N> --finding <ID> --json`
4. Apply verbatim (`prkit review accept --pr <N> --finding <ID> --apply`), adapt (`modify` then `resolve`), or disprove (`reject --reason ...`).
5. Run project tests and verify with `prkit review verify --pr <N> --json`.
{AGENTS_END}
"""


def _detect_git_default_branch(repo_dir: Path) -> str:
    try:
        proc = subprocess.run(
            ["git", "symbolic-ref", "--short", "refs/remotes/origin/HEAD"],
            cwd=str(repo_dir),
            capture_output=True,
            text=True,
            timeout=10,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if proc.returncode == 0 and "/" in proc.stdout.strip():
            return proc.stdout.strip().split("/", 1)[1]
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        proc = subprocess.run(
            ["git", "branch", "--show-current"],
            cwd=str(repo_dir),
            capture_output=True,
            text=True,
            timeout=10,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        branch = proc.stdout.strip()
        if proc.returncode == 0 and branch:
            return branch
    except (OSError, subprocess.SubprocessError):
        pass
    return "main"


def _detect_repo_full_name(repo_dir: Path) -> str:
    try:
        proc = subprocess.run(
            ["git", "remote", "get-url", "origin"],
            cwd=str(repo_dir),
            capture_output=True,
            text=True,
            timeout=10,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if proc.returncode == 0:
            url = proc.stdout.strip()
            m = re.search(r"github\.com[:/]([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?$", url)
            if m:
                return m.group(1)
    except (OSError, subprocess.SubprocessError):
        pass
    return ""


def _discover_existing_docs(repo_dir: Path) -> dict[str, list[str]]:
    guides: dict[str, list[str]] = {}
    sec_candidates = ["SECURITY.md", "docs/security.md", "docs/data-policy.md"]
    int_candidates = ["README.md", "docs/architecture.md", "docs/features.md"]
    sec = [p for p in sec_candidates if (repo_dir / p).is_file()]
    integ = [p for p in int_candidates if (repo_dir / p).is_file()]
    if sec:
        guides["security"] = sec[:2]
    if integ:
        guides["integration"] = integ[:2]
    return guides


def _resolve_enrollment(data_dir: Path, repo_arg: str, repo_dir: Path) -> RepoEnrollment:
    registry = load_registry(data_dir)
    full_name = repo_arg or _detect_repo_full_name(repo_dir)
    if not full_name:
        raise ConfigError("Could not determine repository name; pass --repo OWNER/REPO")
    return find_enrollment(registry, full_name=full_name)


def _make_engine(data_dir: Path, enrollment: RepoEnrollment) -> ReviewEngine:
    profiles = load_profiles(data_dir)
    secrets = SecretStore(data_dir)
    state = StateStore(data_dir / "prkit.sqlite")
    token = ""
    if enrollment.app_id and enrollment.app_key_ref:
        pem = secrets.resolve(enrollment.app_key_ref)
        token = mint_installation_token(
            app_id=enrollment.app_id,
            installation_id=enrollment.installation_id,
            pem_private_key=pem,
            host=enrollment.host,
        )
    elif enrollment.token_ref:
        token = secrets.resolve(enrollment.token_ref)
    elif enrollment.allow_ambient_env_github_token and os.environ.get("GITHUB_TOKEN"):
        token = os.environ["GITHUB_TOKEN"]
    github = GitHubClient(host=enrollment.host, token=token)
    router = ProviderRouter(profiles, secrets=secrets, state=state)
    return ReviewEngine(data_dir=data_dir, profiles=profiles, state=state, router=router, github=github)


def _detect_env_provider() -> tuple[str, str, str, str]:
    """Detect available provider credentials from environment for setup wizard."""
    candidates = [
        ("OPENCODE_API_KEY", "opencode_go", "deepseek-v4.1-flash", "env:OPENCODE_API_KEY"),
        ("OPENROUTER_API_KEY", "openrouter", "deepseek/deepseek-v4.1-flash-1214", "env:OPENROUTER_API_KEY"),
        ("OPENAI_API_KEY", "openai", "gpt-5.4", "env:OPENAI_API_KEY"),
        ("ANTHROPIC_API_KEY", "anthropic", "claude-sonnet-4-5", "env:ANTHROPIC_API_KEY"),
        ("GEMINI_API_KEY", "gemini", "gemini-2.5-pro", "env:GEMINI_API_KEY"),
    ]
    for env_var, adapter, model, ref in candidates:
        if os.environ.get(env_var):
            return adapter, model, ref, env_var
    return "openai", "gpt-5.4", "env:OPENAI_API_KEY", ""


def _write_atomic(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.parent / f".{path.name}.{uuid.uuid4().hex[:8]}.tmp"
    tmp_path.write_text(content, encoding="utf-8", newline="\n")
    os.replace(tmp_path, path)


def _write_registry_atomic(data_dir: Path, content: str) -> None:
    """Validate registry TOML before atomically replacing registry.toml."""
    import tomllib
    parse_registry(tomllib.loads(content))
    _write_atomic(data_dir / "registry.toml", content)


def _write_profiles_atomic(data_dir: Path, cfg: ProfilesConfig) -> Path:
    """Serialize and validate ProfilesConfig before atomically replacing profiles.toml."""
    import tomllib
    content = render_profiles_toml(cfg)
    parse_profiles(tomllib.loads(content))
    path = data_dir / "profiles.toml"
    _write_atomic(path, content)
    return path


def _write_manifest_atomic(repo_dir: Path, manifest: ProjectManifest) -> Path:
    """Serialize and validate ProjectManifest before atomically replacing .prkit/project.toml."""
    import tomllib
    content = render_project_manifest_from_obj(manifest)
    parse_project_manifest(tomllib.loads(content), require_e2e_when_suites=False)
    path = repo_dir / ".prkit" / "project.toml"
    _write_atomic(path, content)
    return path


def _split_csv(raw: str) -> tuple[str, ...]:
    return tuple(item.strip() for item in raw.split(",") if item.strip())


def _render_registry_toml(entries: list[RepoEnrollment]) -> str:
    return render_registry_toml(entries)


def _run_interactive_setup(data_dir: Path, existing: ProfilesConfig | None) -> ProfilesConfig:
    """Prompt interactively for provider, model, secret ref, and effort (TTY only)."""
    detected_adapter, detected_model, detected_ref, detected_env = _detect_env_provider()
    print("PRKit interactive setup (press Enter to accept defaults).", file=sys.stderr)
    if detected_env:
        print(f"Detected environment key: {detected_env}", file=sys.stderr)
    adapter = (input(f"Provider adapter [{detected_adapter}]: ").strip() or detected_adapter).lower()
    model = input(f"Model [{detected_model}]: ").strip() or detected_model
    key_ref = input(f"API key reference (env:VAR / store:NAME / file:PATH) [{detected_ref}]: ").strip() or detected_ref
    effort = (input(f"Default effort (low/medium/high/max) [{existing.effort if existing else 'high'}]: ").strip() or (existing.effort if existing else "high")).lower()
    route_name = input(f"Route name [primary-{adapter}]: ").strip() or f"primary-{adapter}"
    profile_name = input("Profile name [standard]: ").strip() or "standard"
    route = RouteConfig(
        name=route_name,
        adapter=adapter,
        model=model,
        api_key_ref="" if adapter in ("mock", "local") and key_ref == "env:OPENAI_API_KEY" else key_ref,
        thinking=(adapter == "opencode_go"),
    )
    if existing is None:
        return parse_profiles({
            "effort": effort,
            "workers": 4,
            "timeout": 420,
            "cooldown": 300,
            "max_tokens": 16384,
            "default_profile": profile_name,
            "roles": {"security": profile_name, "integration": profile_name, "recovery": profile_name},
            profile_name: [{
                "name": route.name,
                "adapter": route.adapter,
                "model": route.model,
                "api_key_ref": route.api_key_ref,
                "thinking": route.thinking,
            }],
        })
    updated_profiles = dict(existing.profiles)
    routes = [r for r in updated_profiles.get(profile_name, ()) if r.name != route.name]
    routes.insert(0, route)
    updated_profiles[profile_name] = tuple(routes)
    return replace(existing, effort=effort, profiles=updated_profiles)


def _cmd_setup(args: argparse.Namespace, data_dir: Path) -> dict[str, Any]:
    data_dir.mkdir(parents=True, exist_ok=True)
    profiles_path = data_dir / "profiles.toml"
    registry_path = data_dir / "registry.toml"
    created: list[str] = []
    detected_env = ""
    interactive_used = False

    has_explicit_provider = bool(getattr(args, "provider", ""))
    wants_wizard = bool(getattr(args, "wizard", False))
    wants_force = bool(getattr(args, "force", False))
    should_write_profiles = not profiles_path.exists() or wants_wizard or has_explicit_provider

    if should_write_profiles:
        existing_cfg: ProfilesConfig | None = None
        if profiles_path.exists():
            try:
                existing_cfg = load_profiles(data_dir)
            except PRKitError:
                existing_cfg = None
        if args.demo_profile:
            content = render_default_profiles_toml(include_mock=True)
            _write_atomic(profiles_path, content)
        elif wants_wizard and not has_explicit_provider and sys.stdin.isatty():
            interactive_used = True
            new_cfg = _run_interactive_setup(data_dir, existing_cfg)
            _write_profiles_atomic(data_dir, new_cfg)
        elif has_explicit_provider or wants_wizard:
            adapter, model, key_ref, detected_env = _detect_env_provider()
            if has_explicit_provider:
                adapter = args.provider
            if getattr(args, "model", ""):
                model = args.model
            if getattr(args, "api_key_ref", ""):
                key_ref = args.api_key_ref
            effort = getattr(args, "effort", "") or (existing_cfg.effort if existing_cfg else "high")
            if existing_cfg is not None and not wants_force:
                # Preserve existing roles, images, and additional profiles/routes.
                route = RouteConfig(
                    name=f"primary-{adapter}",
                    adapter=adapter,
                    model=model,
                    api_key_ref=key_ref,
                    thinking=(adapter == "opencode_go"),
                )
                updated_profiles = dict(existing_cfg.profiles)
                std = [r for r in updated_profiles.get("standard", ()) if r.name != route.name]
                std.insert(0, route)
                updated_profiles["standard"] = tuple(std)
                _write_profiles_atomic(data_dir, replace(existing_cfg, effort=effort, profiles=updated_profiles))
            else:
                content = (
                    f'effort = "{effort}"\n'
                    "workers = 4\n"
                    "timeout = 420\n"
                    "cooldown = 300\n"
                    "max_tokens = 16384\n"
                    "strict_precision = false\n\n"
                    "[[standard]]\n"
                    f'name = "primary-{adapter}"\n'
                    f'adapter = "{adapter}"\n'
                    f'model = "{model}"\n'
                    f'api_key_ref = "{key_ref}"\n'
                )
                if adapter == "opencode_go":
                    content += "thinking = true\n"
                _write_atomic(profiles_path, content)
        else:
            content = render_default_profiles_toml(include_mock=False)
            _write_atomic(profiles_path, content)
        created.append(str(profiles_path))

    if not registry_path.exists():
        _write_atomic(
            registry_path,
            f"schema = {SCHEMA_VERSION}\n\n"
            "# Add enrolled repositories explicitly via `prkit repo enroll`; unknown repos default to disabled.\n",
        )
        created.append(str(registry_path))

    StateStore(data_dir / "prkit.sqlite")
    return {
        "schema": SCHEMA_VERSION,
        "data_dir": str(data_dir),
        "created": created,
        "interactive": interactive_used,
        "detected_env_key": detected_env,
        "container_runtime": find_docker_binary() or "",
        "next_steps": [
            f"Review {profiles_path} (or manage routes via `prkit provider add` / keys via `prkit secret set <name>`).",
            "Configure agents via `prkit agent add` and denied folders via `prkit audit config --denied-paths ...`.",
            "Initialize a repo with `prkit init --audit`, then run `prkit doctor`.",
            "Run a read-only audit with `prkit audit run --approve-external` or enroll for PRs with `prkit repo enroll`.",
        ],
    }


def _make_audit_engine(data_dir: Path) -> AuditEngine:
    profiles = load_profiles(data_dir)
    secrets = SecretStore(data_dir)
    state = StateStore(data_dir / "prkit.sqlite")
    router = ProviderRouter(profiles, secrets=secrets, state=state)
    return AuditEngine(data_dir=data_dir, profiles=profiles, state=state, router=router)


def _cmd_init(args: argparse.Namespace, repo_dir: Path) -> dict[str, Any]:
    enable_runners = bool(args.runners or args.all)
    enable_audit = bool(getattr(args, "audit", False) or args.all)
    enable_review = bool(args.review or args.all or not enable_runners)
    base = args.base or _detect_git_default_branch(repo_dir)
    guides = _discover_existing_docs(repo_dir) if (enable_review or enable_audit) else None

    suites = None
    pool = ""
    if enable_runners:
        pool = args.pool or "local"
        suites = [
            {"id": "unit", "os": "linux", "entry": "ci/unit.sh", "kind": "unit", "timeout_minutes": 15},
            {"id": "e2e", "os": "linux", "entry": "ci/e2e.sh", "kind": "e2e", "timeout_minutes": 25},
        ]

    manifest_path = repo_dir / ".prkit" / "project.toml"
    desired_manifest = render_project_manifest_toml(
        base=base,
        guides=guides,
        pool=pool,
        suites=suites,
        include_audit=enable_audit,
    )
    existing_manifest = manifest_path.read_text(encoding="utf-8") if manifest_path.is_file() else ""
    manifest_diff = "".join(
        difflib.unified_diff(
            existing_manifest.splitlines(True),
            desired_manifest.splitlines(True),
            fromfile=".prkit/project.toml (current)",
            tofile=".prkit/project.toml (proposed)",
        )
    )

    changes: list[dict[str, Any]] = []
    if manifest_diff:
        changes.append({"path": ".prkit/project.toml", "changed": True, "diff": manifest_diff})
        if not args.dry_run:
            manifest_path.parent.mkdir(parents=True, exist_ok=True)
            manifest_path.write_text(desired_manifest, encoding="utf-8", newline="\n")
    else:
        changes.append({"path": ".prkit/project.toml", "changed": False, "diff": ""})

    if args.agents_block:
        agents_path = repo_dir / "AGENTS.md"
        existing_agents = agents_path.read_text(encoding="utf-8") if agents_path.is_file() else ""
        if AGENTS_START in existing_agents and AGENTS_END in existing_agents:
            updated_agents = re.sub(
                re.escape(AGENTS_START) + r".*?" + re.escape(AGENTS_END) + r"\n?",
                AGENTS_BLOCK,
                existing_agents,
                flags=re.DOTALL,
            )
        else:
            sep = "\n\n" if existing_agents and not existing_agents.endswith("\n\n") else ""
            updated_agents = existing_agents + sep + AGENTS_BLOCK
        agents_diff = "".join(
            difflib.unified_diff(
                existing_agents.splitlines(True),
                updated_agents.splitlines(True),
                fromfile="AGENTS.md (current)",
                tofile="AGENTS.md (proposed)",
            )
        )
        changes.append({"path": "AGENTS.md", "changed": bool(agents_diff), "diff": agents_diff})
        if agents_diff and not args.dry_run:
            agents_path.write_text(updated_agents, encoding="utf-8", newline="\n")

    workflow_preview = None
    if enable_runners and args.generate_workflow:
        from prkit.config import parse_project_manifest
        import tomllib
        manifest_obj = parse_project_manifest(tomllib.loads(desired_manifest))
        workflow_preview = generate_ci_workflow(manifest_obj)

    return {
        "schema": SCHEMA_VERSION,
        "dry_run": bool(args.dry_run),
        "modules": {
            "review": enable_review,
            "sandbox": bool(args.sandbox or args.all),
            "runners": enable_runners,
        },
        "base": base,
        "workflows_modified": False,
        "changes": changes,
        "workflow_preview": workflow_preview,
    }


def _cmd_doctor(args: argparse.Namespace, data_dir: Path, repo_dir: Path) -> dict[str, Any]:
    profiles_path = data_dir / "profiles.toml"
    registry_path = data_dir / "registry.toml"
    profiles_ok = False
    profiles_err = ""
    routes_count = 0
    if profiles_path.is_file():
        try:
            cfg = load_profiles(data_dir)
            profiles_ok = True
            routes_count = sum(len(v) for v in cfg.profiles.values())
        except PRKitError as exc:
            profiles_err = str(exc)

    registry_count = 0
    registry_err = ""
    if registry_path.is_file():
        try:
            registry_count = len(load_registry(data_dir))
        except PRKitError as exc:
            registry_err = str(exc)

    manifest_ok = False
    manifest_err = ""
    if (repo_dir / ".prkit" / "project.toml").is_file():
        try:
            load_project_manifest(repo_dir)
            manifest_ok = True
        except PRKitError as exc:
            manifest_err = str(exc)

    out: dict[str, Any] = {
        "schema": SCHEMA_VERSION,
        "version": __version__,
        "paid_calls_made": 0,
        "endpoint_warnings": StateStore(data_dir / "prkit.sqlite").endpoint_warnings()
        if (data_dir / "prkit.sqlite").is_file() else [],
        "data_dir": str(data_dir),
        "git_available": bool(shutil.which("git")),
        "docker_available": bool(find_docker_binary()),
        "profiles": {"exists": profiles_path.is_file(), "valid": profiles_ok, "routes": routes_count, "error": profiles_err},
        "registry": {"exists": registry_path.is_file(), "enrolled_repos": registry_count, "error": registry_err},
        "project_manifest": {"exists": (repo_dir / ".prkit" / "project.toml").is_file(), "valid": manifest_ok, "error": manifest_err},
    }
    if args.host:
        out["host"] = discover_host()
        out["network"] = diagnose_network()
    return out


class PRKitParser(argparse.ArgumentParser):
    def __init__(self, *args, **kwargs):
        kwargs.setdefault("epilog", "Global flags before or after commands: --repo-dir PATH, --data-dir PATH, --json")
        super().__init__(*args, **kwargs)


def build_parser() -> argparse.ArgumentParser:
    parser = PRKitParser(
        prog="prkit",
        description="PRKit: Independent AI peer review for AI-assisted development.",
    )
    parser.add_argument("--version", action="version", version=f"prkit {__version__}")
    parser.add_argument("--data-dir", default="", help="Override PRKIT_HOME data directory")
    parser.add_argument("--repo-dir", default="", help="Override repository working directory")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit structured JSON output")

    sub = parser.add_subparsers(dest="command", required=True)
    from prkit import develop
    develop.register(sub)

    p_setup = sub.add_parser("setup", help="Initialize per-user PRKit configuration and SQLite state")
    p_setup.add_argument("--demo-profile", action="store_true", help="Write a mock demo profile")
    p_setup.add_argument("--wizard", action="store_true", help="Interactive setup on TTY, or auto-detect env keys non-interactively")
    p_setup.add_argument("--provider", default="", help="Provider adapter (openai, openrouter, anthropic, gemini, opencode_go, openai_compatible, local)")
    p_setup.add_argument("--model", default="", help="Model identifier")
    p_setup.add_argument("--api-key-ref", default="", help="Secret ref (env:VAR, store:NAME, file:PATH)")
    p_setup.add_argument("--effort", default="", help="Default effort (low, medium, high, max)")
    p_setup.add_argument("--force", action="store_true", help="Replace existing profiles.toml instead of merging")

    p_init = sub.add_parser("init", help="Initialize .prkit/project.toml in the current repository")
    p_init.add_argument("--dry-run", action="store_true", help="Preview diffs without writing files")
    p_init.add_argument("--review", action="store_true", help="Enable review module (default)")
    p_init.add_argument("--audit", action="store_true", help="Include [audit] and sample [agents.*] configuration")
    p_init.add_argument("--sandbox", action="store_true", help="Enable optional sandbox metadata")
    p_init.add_argument("--runners", action="store_true", help="Enable optional managed runners module")
    p_init.add_argument("--all", action="store_true", help="Enable review, audit, sandbox, and runners")
    p_init.add_argument("--base", default="", help="Override detected default branch")
    p_init.add_argument("--pool", default="", help="Runner pool label when --runners is used")
    p_init.add_argument("--agents-block", action="store_true", help="Add opt-in marked PRKit block to AGENTS.md")
    p_init.add_argument("--generate-workflow", action="store_true", help="Preview generated CI workflow YAML (runners mode)")

    p_doc = sub.add_parser("doctor", help="Check local installation and configuration without paid API calls")
    p_doc.add_argument("--host", action="store_true", help="Include read-only host toolchain and network diagnostics")

    p_status = sub.add_parser("status", help="Inspect PR review rounds, open findings, and token/cost usage")
    p_status.add_argument("--pr", type=int, required=True)
    p_status.add_argument("--repo", default="")

    p_rev = sub.add_parser("review", help="Run, inspect, decide, and verify PR reviews")
    rsub = p_rev.add_subparsers(dest="review_op", required=True)
    for op_name in ("start", "resume", "request", "list", "show", "accept", "modify", "reject", "resolve", "verify"):
        rp = rsub.add_parser(op_name)
        rp.add_argument("--pr", type=int, required=True)
        rp.add_argument("--repo", default="")
        if op_name in ("resume", "request"):
            rp.add_argument("--request", default="initial" if op_name == "resume" else "")
        if op_name == "request":
            rp.add_argument("--role", default="")
            rp.add_argument("--focus", default="")
        if op_name in ("show", "accept", "modify", "reject", "resolve"):
            rp.add_argument("--finding", required=True, help="Finding ID (comma-separated IDs for batch decisions)")
        if op_name in ("accept", "modify"):
            rp.add_argument("--apply", action="store_true", dest="apply_patch")
            rp.add_argument("--dry-run", action="store_true", help="Verify patch in isolated index without touching working tree")
        if op_name in ("accept", "modify", "reject", "resolve"):
            rp.add_argument("--reason", default="")
        if op_name == "resolve":
            rp.add_argument("--evidence", default="")

    p_audit = sub.add_parser("audit", help="Run read-only codebase audits, inspect reports, and approve/modify/reject findings")
    asub = p_audit.add_subparsers(dest="audit_op", required=True)

    a_run = asub.add_parser("run", help="Run a read-only multi-agent codebase audit against a Git commit")
    a_run.add_argument("--ref", default="HEAD", help="Git ref or commit SHA to audit (default: HEAD)")
    a_run.add_argument("--agents", default="", help="Comma-separated agent names to run (overrides project manifest)")
    a_run.add_argument("--paths", default="", help="Comma-separated folder/glob patterns to restrict audit scope")
    a_run.add_argument("--focus", default="", help="Optional audit focus question or instruction")
    a_run.add_argument("--date", default="", help="Override audit date (YYYY-MM-DD, defaults to UTC today)")
    a_run.add_argument("--out", default="", help="Override Markdown report output path")
    a_run.add_argument("--approve-external", action="store_true", help="Explicitly approve sending redacted excerpts to external models")
    a_run.add_argument("--sandbox", action="store_true", help="Validate proposed patches/tests in isolated Docker sandbox")
    a_run.add_argument("--no-agent-sandbox", action="store_true", help="Disable container command execution inside agentic_sandbox agents")
    a_run.add_argument("--denied-paths", default="", help="Comma-separated folder/glob patterns models may never access")

    a_list = asub.add_parser("list", help="List past audit runs or findings for a specific/latest audit")
    a_list.add_argument("--audit", default="", help="Audit ID (omit to list recent runs; pass 'latest' for latest findings)")

    a_report = asub.add_parser("report", help="Print or write the Markdown/JSON report for an audit")
    a_report.add_argument("--audit", default="", help="Audit ID (defaults to latest audit)")
    a_report.add_argument("--format", choices=("markdown", "json"), default="markdown")
    a_report.add_argument("--out", default="", help="Optional path to write report")

    for op_name in ("show", "accept", "modify", "reject", "resolve"):
        ap = asub.add_parser(op_name, help=f"{op_name.capitalize()} an audit finding")
        ap.add_argument("--audit", default="", help="Audit ID (defaults to latest audit)")
        ap.add_argument("--finding", required=True, help="Finding ID or comma-separated batch")
        if op_name in ("accept", "modify"):
            ap.add_argument("--apply", action="store_true", dest="apply_patch", help="Apply verified patch to working tree")
            ap.add_argument("--dry-run", action="store_true", help="Verify patch in isolated index without touching working tree")
            ap.add_argument("--allow-base-branch", action="store_true", help="Allow applying patch on base branch")
        if op_name in ("accept", "modify", "reject", "resolve"):
            ap.add_argument("--reason", default="")
        if op_name == "resolve":
            ap.add_argument("--evidence", default="")

    a_sched = asub.add_parser("schedule", help="Generate OS-native daily schedule (Windows Task Scheduler / cron)")
    a_sched.add_argument("--time", default="", help="Daily UTC time in HH:MM format (defaults to [audit].schedule_utc or 02:00)")
    a_sched.add_argument("--task-name", default="PRKit-Daily-Codebase-Audit")
    a_sched.add_argument("--sandbox", action="store_true")
    a_sched.add_argument("--no-approve-external", action="store_true", help="Omit --approve-external (for local/mock audits)")

    a_cfg = asub.add_parser("config", help="Configure [audit], denied_paths, and agent sandbox policy in .prkit/project.toml")
    a_cfg.add_argument("--schedule-utc", default="")
    a_cfg.add_argument("--report-dir", default="")
    a_cfg.add_argument("--report-filename-format", default="")
    a_cfg.add_argument("--agents", default="", help="Comma-separated audit agent names")
    a_cfg.add_argument("--max-usd", type=float, default=None)
    a_cfg.add_argument("--max-tokens", type=int, default=None)
    a_cfg.add_argument("--max-files-per-agent", type=int, default=None)
    a_cfg.add_argument("--max-chars-per-agent", type=int, default=None)
    a_cfg.add_argument("--lookup-rounds", type=int, default=None)
    a_cfg.add_argument("--guide-max-chars", type=int, default=None)
    a_cfg.add_argument("--denied-paths", default=None, help="Comma-separated repo-wide hard-deny folders/globs (empty string clears)")
    a_cfg.add_argument("--agent-sandbox", dest="agent_sandbox", action="store_true", default=None)
    a_cfg.add_argument("--no-agent-sandbox", dest="agent_sandbox", action="store_false", default=None)

    p_prov = sub.add_parser("provider", help="Manage configured model routes, roles, images, or run a synthetic probe")
    psub = p_prov.add_subparsers(dest="provider_op", required=True)
    psub.add_parser("list")
    p_padd = psub.add_parser("add", help="Add or replace a route in profiles.toml atomically")
    p_padd.add_argument("--profile", default="standard")
    p_padd.add_argument("--name", required=True)
    p_padd.add_argument("--adapter", required=True)
    p_padd.add_argument("--model", required=True)
    p_padd.add_argument("--api-key-ref", default="")
    p_padd.add_argument("--base-url", default="")
    p_padd.add_argument("--endpoint", default="")
    p_padd.add_argument("--reported", default="")
    p_padd.add_argument("--effort", default="")
    p_padd.add_argument("--thinking", action="store_true")
    p_padd.add_argument("--service-tier", default="")
    p_padd.add_argument("--allow-remote-private", action="store_true")
    p_padd.add_argument("--context-window", type=int, default=None)
    p_padd.add_argument("--compact-at", type=float, default=0.55)
    p_padd.add_argument("--input-cost", type=float, default=None)
    p_padd.add_argument("--output-cost", type=float, default=None)
    p_prem = psub.add_parser("remove", help="Remove a route from profiles.toml")
    p_prem.add_argument("--profile", required=True)
    p_prem.add_argument("--name", required=True)
    p_prole = psub.add_parser("set-role", help="Assign a role to a profile in profiles.toml")
    p_prole.add_argument("--role", required=True)
    p_prole.add_argument("--profile", required=True)
    p_pimg = psub.add_parser("set-image", help="Pin a sandbox runtime image by @sha256 digest in profiles.toml")
    p_pimg.add_argument("--runtime", required=True)
    p_pimg.add_argument("--image", required=True)
    p_pdef = psub.add_parser("set-defaults", help="Update top-level defaults in profiles.toml")
    p_pdef.add_argument("--effort", default="")
    p_pdef.add_argument("--workers", type=int, default=None)
    p_pdef.add_argument("--timeout", type=int, default=None)
    p_pdef.add_argument("--cooldown", type=int, default=None)
    p_pdef.add_argument("--max-tokens", type=int, default=None)
    p_pdef.add_argument("--lookup-rounds", type=int, default=None)
    p_pdef.add_argument("--diff-max-chars", type=int, default=None)
    p_pdef.add_argument("--lookup-max-chars", type=int, default=None)
    ptest = psub.add_parser("test")
    ptest.add_argument("--synthetic", action="store_true", required=True, help="Explicitly opt into a synthetic probe call")
    ptest.add_argument("--route", required=True, help="Route name from profiles.toml")
    ptest.add_argument("--role", default="security")
    ptest.add_argument("--approve-external", action="store_true", help="Confirm external paid model call")

    p_host = sub.add_parser("host", help="Optional distributed testing host registration and inspection")
    hsub = p_host.add_subparsers(dest="host_op", required=True)
    hadd = hsub.add_parser("add")
    hadd.add_argument("--platforms", required=True, help="Comma-separated platforms (e.g. windows,wsl or linux)")
    hadd.add_argument("--pool", default="local")
    hadd.add_argument("--scope", choices=("repo", "org"), default="repo")
    hadd.add_argument("--dry-run", action="store_true")
    hsub.add_parser("status")

    p_svc = sub.add_parser("service", help="Per-user background polling coordinator")
    ssub = p_svc.add_subparsers(dest="service_op", required=True)
    srun = ssub.add_parser("run-once")
    srun.add_argument("--dry-run", action="store_true", help="Preview eligible PRs without billing")
    sloop = ssub.add_parser("run", help="Continuously poll enrolled repositories")
    sloop.add_argument("--interval", type=int, default=45, help="Polling interval in seconds")
    sloop.add_argument("--max-cycles", type=int, default=0, help="Stop after N cycles (0 = run forever)")
    ssched = ssub.add_parser("schedule", help="Generate OS-native periodic polling schedule")
    ssched.add_argument("--interval-minutes", type=int, default=5)
    ssched.add_argument("--task-name", default="PRKit-PR-Poller")

    p_sec = sub.add_parser("secret", help="Manage OS-protected secrets (DPAPI on Windows, mode-0600 on POSIX)")
    secsub = p_sec.add_subparsers(dest="secret_op", required=True)
    secsub.add_parser("list", help="List stored secret names (never prints values)")
    sec_set = secsub.add_parser("set", help="Store a secret via masked prompt or stdin (never pass secrets as CLI args)")
    sec_set.add_argument("name", help="Secret name referenced as store:<name>")
    sec_set.add_argument("--from-file", default="", help="Read secret contents from a local file (e.g. GitHub App .pem)")
    sec_set.add_argument("--from-env", default="", help="Read secret contents from an environment variable")
    sec_del = secsub.add_parser("delete", help="Delete a stored secret")
    sec_del.add_argument("name")

    p_repo = sub.add_parser("repo", help="Enroll, list, disable, or remove repositories in operator registry.toml")
    reposub = p_repo.add_subparsers(dest="repo_op", required=True)
    reposub.add_parser("list", help="List all enrolled repositories")
    renroll = reposub.add_parser("enroll", help="Enroll a repository in registry.toml (atomic validated write)")
    renroll.add_argument("--repo", required=True, help="Repository full name (owner/name)")
    renroll.add_argument("--host", default="github.com")
    renroll.add_argument("--repo-id", type=int, default=0, help="Numeric GitHub repo ID (auto-fetched if 0)")
    renroll.add_argument("--installation-id", type=int, default=0)
    renroll.add_argument("--app-id", type=int, default=0)
    renroll.add_argument("--app-key-ref", default="")
    renroll.add_argument("--token-ref", default="")
    renroll.add_argument("--base", default="", help="Allowed base branch(es), comma-separated (auto-detected from GitHub when omitted)")
    renroll.add_argument("--approve-external", action="store_true", help="Approve sending redacted diffs to external models")
    renroll.add_argument("--allow-forks", action="store_true", help="Allow reviewing fork PRs")
    renroll.add_argument("--sandbox", action="store_true", help="Enable post-patch sandbox validation for this repository")
    renroll.add_argument("--no-agent-sandbox", action="store_true", help="Disable container command execution inside agentic_sandbox agents")
    renroll.add_argument("--max-auto-rounds", type=int, default=1, help="Max automatic review rounds per PR (1 = initial only)")
    renroll.add_argument("--denied-paths", default="", help="Comma-separated folder/glob patterns models may never access")
    renroll.add_argument("--publish-summary", action="store_true", help="Post redacted advisory review summaries on GitHub PRs")
    renroll.add_argument("--ci-workflow", default="")
    renroll.add_argument("--required-jobs", default="", help="Comma-separated required CI job names")
    renroll.add_argument("--max-usd", type=float, default=2.0)
    renroll.add_argument("--max-tokens", type=int, default=250_000)
    rdisable = reposub.add_parser("disable", help="Disable an enrolled repository without removing it")
    rdisable.add_argument("--repo", required=True)
    rremove = reposub.add_parser("remove", help="Remove an enrolled repository from registry.toml")
    rremove.add_argument("--repo", required=True)

    p_agent = sub.add_parser("agent", help="Manage and validate configured agents in .prkit/project.toml")
    agsub = p_agent.add_subparsers(dest="agent_op", required=True)
    agsub.add_parser("list", help="List configured agents, roles, efforts, guides, and path scopes")
    agsub.add_parser("validate", help="Validate .prkit/project.toml agents and guide paths")
    ag_add = agsub.add_parser("add", help="Create or update an [agents.<name>] entry in .prkit/project.toml")
    ag_add.add_argument("--name", required=True)
    ag_add.add_argument("--role", default="")
    ag_add.add_argument("--goal", default="")
    ag_add.add_argument("--instructions", default="")
    ag_add.add_argument("--effort", default="")
    ag_add.add_argument("--profile", default="")
    ag_add.add_argument("--mode", choices=("fast_diff", "agentic_sandbox"), default="fast_diff")
    ag_add.add_argument("--max-turns", type=int, default=8)
    ag_add.add_argument("--guides", default="", help="Comma-separated guide paths or globs")
    ag_add.add_argument("--paths", default="", help="Comma-separated writable/review paths or globs")
    ag_add.add_argument("--exclude-paths", default="", help="Comma-separated excluded paths or globs")
    ag_add.add_argument("--denied-paths", default="", help="Comma-separated hard-deny folders/globs")
    ag_add.add_argument("--test-profiles", default="", help="Comma-separated test profile IDs")
    ag_add.add_argument("--pr-trigger", choices=("always", "paths", "manual"), default="manual")
    ag_add.add_argument("--audit-enabled", dest="audit_enabled", action="store_true", default=True)
    ag_add.add_argument("--no-audit-enabled", dest="audit_enabled", action="store_false")
    ag_add.add_argument("--sandbox", dest="agent_sandbox", action="store_true", default=True)
    ag_add.add_argument("--no-sandbox", dest="agent_sandbox", action="store_false")
    ag_add.add_argument("--max-findings", type=int, default=0)
    ag_rem = agsub.add_parser("remove", help="Remove an [agents.<name>] entry from .prkit/project.toml")
    ag_rem.add_argument("--name", required=True)

    p_art = sub.add_parser("artifact", help="Manage local PRKit review/audit artifacts")
    artsub = p_art.add_subparsers(dest="artifact_op", required=True)
    apurge = artsub.add_parser("purge", help="Purge old artifact directories from PRKIT_HOME/artifacts")
    apurge.add_argument("--days", type=int, default=30, help="Remove artifact directories older than N days (0 = all)")
    apurge.add_argument("--dry-run", action="store_true")
    apurge.add_argument("--purge-db", action="store_true", help="Also delete matching SQLite audit run rows")

    sub.add_parser("demo", help="Run the no-key local golden-path demonstration")

    p_bench = sub.add_parser("benchmark", help="Run the public synthetic benchmark suite")
    p_bench.add_argument("--mode", choices=("offline", "live"), default="offline")
    p_bench.add_argument("--format", choices=("json", "markdown"), default="json")
    p_bench.add_argument("--approve-external", action="store_true")
    p_bench.add_argument("--out", default="")

    p_upg = sub.add_parser("upgrade", help="Preview or guide isolated wheel upgrade")
    p_upg.add_argument("--dry-run", action="store_true")
    sub.add_parser("rollback", help="Show rollback procedure preserving state and secrets")
    sub.add_parser("uninstall", help="Show clean removal instructions preserving unrelated files")

    return parser


def _hoist_global_flags(argv: list[str]) -> list[str]:
    """Allow global --data-dir, --repo-dir, and --json flags before or after subcommands."""
    leading: list[str] = []
    rest: list[str] = []
    i = 0
    while i < len(argv):
        tok = argv[i]
        if tok == "--":
            rest.extend(argv[i:])
            break
        if tok == "--json":
            leading.append(tok)
            i += 1
            continue
        if tok in ("--data-dir", "--repo-dir") and i + 1 < len(argv):
            leading.extend([tok, argv[i + 1]])
            i += 2
            continue
        if tok.startswith(("--data-dir=", "--repo-dir=")):
            leading.append(tok)
            i += 1
            continue
        rest.append(tok)
        i += 1
    return leading + rest


def run_cli(argv: list[str] | None = None) -> tuple[int, Any]:
    parser = build_parser()
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    args = parser.parse_args(_hoist_global_flags(raw_argv))
    data_dir = Path(args.data_dir).expanduser().resolve() if args.data_dir else default_data_dir()
    repo_dir = Path(args.repo_dir).expanduser().resolve() if args.repo_dir else Path.cwd()

    cmd = args.command
    if cmd == "develop":
        from prkit import develop
        return develop.command(args, data_dir)
    if cmd == "setup":
        return EXIT_OK, _cmd_setup(args, data_dir)
    if cmd == "init":
        return EXIT_OK, _cmd_init(args, repo_dir)
    if cmd == "doctor":
        out = _cmd_doctor(args, data_dir, repo_dir)
        has_error = (
            not out["git_available"]
            or (out["profiles"]["exists"] and not out["profiles"]["valid"])
            or bool(out["registry"]["error"])
            or (out["project_manifest"]["exists"] and not out["project_manifest"]["valid"])
        )
        return (EXIT_POLICY_ERROR if has_error else EXIT_OK), out
    if cmd == "demo":
        res = run_demo()
        return (EXIT_OK if res["local_unittest_passed"] else EXIT_ERROR), res
    if cmd == "benchmark":
        profiles = load_profiles(data_dir) if args.mode == "live" else None
        report = run_benchmark(mode=args.mode, profiles=profiles, external_approved=bool(args.approve_external))
        if args.format == "markdown":
            md = format_benchmark_markdown(report)
            if args.out:
                Path(args.out).write_text(md, encoding="utf-8")
            return EXIT_OK, md
        if args.out:
            Path(args.out).write_text(json.dumps(report, indent=2), encoding="utf-8")
        return EXIT_OK, report
    if cmd == "provider":
        cfg = load_profiles(data_dir)
        if args.provider_op == "list":
            return EXIT_OK, {
                "schema": SCHEMA_VERSION,
                "effort": cfg.effort,
                "default_profile": cfg.default_profile,
                "strict_precision": cfg.strict_precision,
                "roles": cfg.roles,
                "images": cfg.images,
                "profiles": {
                    k: [
                        {
                            "name": r.name,
                            "adapter": r.adapter,
                            "model": r.model,
                            "endpoint": r.endpoint,
                            "effort": r.effort,
                            "context_window": r.context_window,
                            "compact_at": r.compact_at,
                            "api_key_ref": r.api_key_ref,
                        }
                        for r in v
                    ]
                    for k, v in cfg.profiles.items()
                },
            }
        if args.provider_op == "add":
            route = RouteConfig(
                name=args.name,
                adapter=args.adapter,
                model=args.model,
                api_key_ref=args.api_key_ref,
                base_url=args.base_url,
                endpoint=args.endpoint,
                reported=args.reported,
                thinking=bool(args.thinking),
                service_tier=args.service_tier,
                effort=args.effort.lower() if args.effort else "",
                allow_remote_private=bool(args.allow_remote_private),
                input_cost_per_mtok=args.input_cost,
                output_cost_per_mtok=args.output_cost,
                context_window=args.context_window,
                compact_at=args.compact_at,
            )
            updated_profiles = dict(cfg.profiles)
            existing_routes = [r for r in updated_profiles.get(args.profile, ()) if r.name != route.name]
            existing_routes.append(route)
            updated_profiles[args.profile] = tuple(existing_routes)
            path = _write_profiles_atomic(data_dir, replace(cfg, profiles=updated_profiles))
            return EXIT_OK, {"schema": SCHEMA_VERSION, "profile": args.profile, "route": route.name, "path": str(path)}
        if args.provider_op == "remove":
            if args.profile not in cfg.profiles:
                raise ConfigError(f"Profile {args.profile!r} not found")
            remaining = tuple(r for r in cfg.profiles[args.profile] if r.name != args.name)
            if len(remaining) == len(cfg.profiles[args.profile]):
                raise ConfigError(f"Route {args.name!r} not found in profile {args.profile!r}")
            updated_profiles = dict(cfg.profiles)
            updated_roles = dict(cfg.roles)
            if remaining:
                updated_profiles[args.profile] = remaining
            else:
                updated_profiles.pop(args.profile)
                updated_roles = {k: v for k, v in updated_roles.items() if v != args.profile}
            path = _write_profiles_atomic(data_dir, replace(cfg, profiles=updated_profiles, roles=updated_roles))
            return EXIT_OK, {"schema": SCHEMA_VERSION, "removed": args.name, "profile": args.profile, "path": str(path)}
        if args.provider_op == "set-role":
            if args.profile not in cfg.profiles:
                raise ConfigError(f"Profile {args.profile!r} is not defined in profiles.toml")
            updated_roles = {**cfg.roles, args.role: args.profile}
            path = _write_profiles_atomic(data_dir, replace(cfg, roles=updated_roles))
            return EXIT_OK, {"schema": SCHEMA_VERSION, "role": args.role, "profile": args.profile, "path": str(path)}
        if args.provider_op == "set-image":
            updated_images = {**cfg.images, args.runtime: args.image}
            path = _write_profiles_atomic(data_dir, replace(cfg, images=updated_images))
            return EXIT_OK, {"schema": SCHEMA_VERSION, "runtime": args.runtime, "image": args.image, "path": str(path)}
        if args.provider_op == "set-defaults":
            updates: dict[str, Any] = {}
            for attr in ("effort", "workers", "timeout", "cooldown", "max_tokens", "lookup_rounds", "diff_max_chars", "lookup_max_chars"):
                val = getattr(args, attr)
                if val is not None and val != "":
                    updates[attr] = val.lower() if attr == "effort" else val
            path = _write_profiles_atomic(data_dir, replace(cfg, **updates))
            return EXIT_OK, {"schema": SCHEMA_VERSION, "updated": sorted(updates.keys()), "path": str(path)}
        router = ProviderRouter(cfg, secrets=SecretStore(data_dir), state=StateStore(data_dir / "prkit.sqlite"))
        resp = router.invoke(
            args.role,
            f"probe-{uuid.uuid4().hex[:12]}",
            [{"role": "user", "content": 'Reply strictly with JSON: {"findings": []}'}],
            external_approved=bool(args.approve_external),
            only_route=args.route,
            probe=True,
        )
        return EXIT_OK, {
            "schema": SCHEMA_VERSION,
            "route": resp.route_label,
            "provider": resp.provider,
            "model": resp.model,
            "valid": resp.parsed.get("findings") == [],
            "context_window": resp.context_window,
            "context_source": resp.context_source,
            "compact_after": resp.compact_after,
            "prompt_tokens": resp.prompt_tokens,
            "completion_tokens": resp.completion_tokens,
            "cost_usd": resp.cost_usd,
        }
    if cmd == "host":
        if args.host_op == "status":
            return EXIT_OK, {"schema": SCHEMA_VERSION, "host": discover_host()}
        plats = [p.strip().lower() for p in args.platforms.split(",") if p.strip()]
        return EXIT_OK, plan_host_registration(
            platforms=plats, pool=args.pool, scope=args.scope, dry_run=bool(args.dry_run)
        )
    if cmd == "service":
        if args.service_op == "schedule":
            return EXIT_OK, plan_service_schedule(
                interval_minutes=int(args.interval_minutes),
                data_dir=data_dir if args.data_dir else None,
                task_name=args.task_name,
            )
        registry = load_registry(data_dir)
        enabled = [e for e in registry.values() if e.enabled]
        if args.service_op == "run":
            interval = max(1, int(args.interval))
            max_cycles = int(args.max_cycles) if int(args.max_cycles) > 0 else None
            history: list[dict[str, Any]] = []
            cycles = 0
            while max_cycles is None or cycles < max_cycles:
                cycle_res = []
                for enrollment in enabled:
                    engine = _make_engine(data_dir, enrollment)
                    cycle_res.append(CoordinatorService(engine).reconcile_repo(enrollment, dry_run=False))
                history.append({"cycle": cycles + 1, "repos": cycle_res})
                cycles += 1
                if max_cycles is not None and cycles >= max_cycles:
                    break
                time.sleep(interval)
            return EXIT_OK, {"schema": SCHEMA_VERSION, "cycles": history}
        results = []
        for enrollment in enabled:
            engine = _make_engine(data_dir, enrollment)
            svc = CoordinatorService(engine)
            results.append(svc.reconcile_repo(enrollment, dry_run=bool(args.dry_run)))
        return EXIT_OK, {"schema": SCHEMA_VERSION, "dry_run": bool(args.dry_run), "repos": results}
    if cmd == "secret":
        store = SecretStore(data_dir)
        if args.secret_op == "list":
            return EXIT_OK, {"schema": SCHEMA_VERSION, "secrets": store.list_names()}
        if args.secret_op == "delete":
            removed = store.delete(args.name)
            return EXIT_OK, {"schema": SCHEMA_VERSION, "name": args.name, "deleted": removed}
        # Validate secret name BEFORE launching any interactive shell prompt (prevents command injection).
        store.validate_name(args.name)
        if args.from_file:
            p = Path(args.from_file).expanduser()
            if not p.is_file():
                raise ConfigError(f"File not found: {p}")
            val = p.read_text(encoding="utf-8-sig")
        elif args.from_env:
            val = os.environ.get(args.from_env, "")
            if not val:
                raise ConfigError(f"Environment variable {args.from_env!r} is empty or unset")
        elif not sys.stdin.isatty():
            val = sys.stdin.read()
        elif sys.platform == "win32":
            # PowerShell Read-Host -AsSecureString supports Ctrl+V paste natively on Windows.
            proc = subprocess.run(
                [
                    "powershell.exe",
                    "-NoProfile",
                    "-Command",
                    f"$s = Read-Host -AsSecureString 'Enter secret value for store:{args.name}'; "
                    "[Net.NetworkCredential]::new('', $s).Password",
                ],
                capture_output=True,
                text=True,
                timeout=300,
            )
            if proc.returncode != 0:
                raise ConfigError("Secret prompt cancelled or failed")
            val = proc.stdout.strip()
        else:
            val = getpass.getpass(f"Enter secret value for store:{args.name}: ")
        saved_path = store.set(args.name, val)
        return EXIT_OK, {"schema": SCHEMA_VERSION, "name": args.name, "ref": f"store:{args.name}", "stored": str(saved_path)}
    if cmd == "repo":
        if args.repo_op == "list":
            reg = load_registry(data_dir)
            return EXIT_OK, {
                "schema": SCHEMA_VERSION,
                "repos": [
                    {
                        "host": e.host,
                        "repo_id": e.repo_id,
                        "full_name": e.full_name,
                        "enabled": e.enabled,
                        "allowed_bases": list(e.allowed_bases),
                        "external_processing_approved": e.external_processing_approved,
                        "sandbox_enabled": e.sandbox_enabled,
                        "agent_sandbox_enabled": e.agent_sandbox_enabled,
                        "max_auto_rounds": e.max_auto_rounds,
                        "denied_paths": list(e.denied_paths),
                    }
                    for e in reg.values()
                ],
            }
        if args.repo_op in ("disable", "remove"):
            reg = load_registry(data_dir)
            kept: list[RepoEnrollment] = []
            matched = False
            for e in reg.values():
                if e.full_name.casefold() == args.repo.casefold():
                    matched = True
                    if args.repo_op == "disable":
                        kept.append(replace(e, enabled=False))
                else:
                    kept.append(e)
            if not matched:
                raise ConfigError(f"Repository {args.repo!r} not found in registry.toml")
            _write_registry_atomic(data_dir, _render_registry_toml(kept))
            return EXIT_OK, {"schema": SCHEMA_VERSION, "action": args.repo_op, "repo": args.repo}
        if args.repo_op == "enroll":
            secrets = SecretStore(data_dir)
            repo_id = int(args.repo_id)
            base_branch = args.base
            used_ambient_token = False
            if repo_id <= 0:
                token = ""
                if args.app_id and args.app_key_ref:
                    token = mint_installation_token(
                        app_id=args.app_id,
                        installation_id=args.installation_id,
                        pem_private_key=secrets.resolve(args.app_key_ref),
                        host=args.host,
                    )
                elif args.token_ref:
                    token = secrets.resolve(args.token_ref)
                elif os.environ.get("GITHUB_TOKEN"):
                    token = os.environ["GITHUB_TOKEN"]
                    used_ambient_token = True
                gh = GitHubClient(host=args.host, token=token)
                info = gh.get_repo(args.repo)
                repo_id = int(info["id"])
                if not args.base and info.get("default_branch"):
                    base_branch = str(info["default_branch"])
            if not base_branch:
                base_branch = "main"
            existing = list(load_registry(data_dir).values())
            req_jobs = _split_csv(args.required_jobs)
            new_entry = RepoEnrollment(
                host=args.host.lower(),
                installation_id=int(args.installation_id),
                repo_id=repo_id,
                full_name=args.repo,
                enabled=True,
                allowed_bases=_split_csv(base_branch) or ("main",),
                external_processing_approved=bool(args.approve_external),
                allow_forks=bool(args.allow_forks),
                publish_github_summary=bool(args.publish_summary),
                sandbox_enabled=bool(args.sandbox),
                agent_sandbox_enabled=not bool(args.no_agent_sandbox),
                max_auto_rounds=int(args.max_auto_rounds),
                denied_paths=_split_csv(args.denied_paths),
                max_usd_per_pr=float(args.max_usd),
                max_tokens_per_pr=int(args.max_tokens),
                enrolled_at=float(int(time.time())),
                app_id=int(args.app_id),
                app_key_ref=args.app_key_ref,
                token_ref=args.token_ref,
                ci_workflow=args.ci_workflow,
                required_jobs=req_jobs,
            )
            existing.append(new_entry)
            _write_registry_atomic(data_dir, _render_registry_toml(existing))
            out_enroll: dict[str, Any] = {
                "schema": SCHEMA_VERSION,
                "enrolled": args.repo,
                "repo_id": repo_id,
                "allowed_bases": list(new_entry.allowed_bases),
                "registry": str(data_dir / "registry.toml"),
            }
            if used_ambient_token:
                out_enroll["warning"] = (
                    "Enrolled using ambient GITHUB_TOKEN, but reviews require --token-ref env:GITHUB_TOKEN "
                    "(or allow_ambient_env_github_token = true in registry.toml)."
                )
            return EXIT_OK, out_enroll
    if cmd == "agent":
        manifest_path = repo_dir / ".prkit" / "project.toml"
        if args.agent_op in ("add", "remove"):
            if manifest_path.is_file():
                manifest = load_project_manifest(repo_dir)
            else:
                manifest = ProjectManifest(schema=SCHEMA_VERSION, base=_detect_git_default_branch(repo_dir))
            agents = dict(manifest.agents)
            if args.agent_op == "remove":
                if args.name not in agents:
                    raise ConfigError(f"Agent {args.name!r} not found in .prkit/project.toml")
                agents.pop(args.name)
                audit_agents = tuple(a for a in manifest.audit.agents if a != args.name)
                updated_manifest = replace(manifest, agents=agents, audit=replace(manifest.audit, agents=audit_agents))
                saved = _write_manifest_atomic(repo_dir, updated_manifest)
                return EXIT_OK, {"schema": SCHEMA_VERSION, "removed": args.name, "manifest": str(saved)}
            new_agent = AgentConfig(
                name=args.name,
                role=args.role,
                goal=args.goal,
                instructions=args.instructions,
                effort=args.effort.lower() if args.effort else "",
                profile=args.profile,
                mode=args.mode,
                max_turns=int(args.max_turns),
                test_profiles=_split_csv(args.test_profiles),
                guides=_split_csv(args.guides),
                paths=_split_csv(args.paths),
                exclude_paths=_split_csv(args.exclude_paths),
                denied_paths=_split_csv(args.denied_paths),
                sandbox_enabled=bool(args.agent_sandbox),
                pr_trigger=args.pr_trigger,
                audit_enabled=bool(args.audit_enabled),
                max_findings=int(args.max_findings),
            )
            agents[args.name] = new_agent
            saved = _write_manifest_atomic(repo_dir, replace(manifest, agents=agents))
            return EXIT_OK, {"schema": SCHEMA_VERSION, "agent": args.name, "manifest": str(saved)}
        manifest = load_project_manifest(repo_dir)
        if args.agent_op == "list":
            return EXIT_OK, {
                "schema": SCHEMA_VERSION,
                "automatic_roles": list(manifest.automatic_roles),
                "audit_agents": list(manifest.audit.agents),
                "denied_paths": list(manifest.denied_paths),
                "agent_sandbox_enabled": manifest.agent_sandbox_enabled,
                "agents": {
                    name: {
                        "role": a.role,
                        "goal": a.goal,
                        "effort": a.effort or "(inherit)",
                        "mode": a.mode,
                        "max_turns": a.max_turns,
                        "sandbox_enabled": a.sandbox_enabled,
                        "profile": a.profile or manifest.review_profile,
                        "guides": list(manifest.effective_guides(name)),
                        "paths": list(a.paths),
                        "exclude_paths": list(a.exclude_paths),
                        "denied_paths": list(a.denied_paths),
                        "test_profiles": list(a.test_profiles),
                        "pr_trigger": a.pr_trigger,
                        "audit_enabled": a.audit_enabled,
                        "max_findings": a.max_findings,
                    }
                    for name, a in manifest.agents.items()
                },
            }
        # validate
        missing_guides: dict[str, list[str]] = {}
        for name in manifest.agents:
            missing = [
                g for g in manifest.effective_guides(name)
                if not any(ch in g for ch in ("*", "?", "[")) and not (repo_dir / g).is_file()
            ]
            if missing:
                missing_guides[name] = missing
        is_valid = not missing_guides
        return (EXIT_OK if is_valid else EXIT_POLICY_ERROR), {
            "schema": SCHEMA_VERSION,
            "valid": is_valid,
            "agents_count": len(manifest.agents),
            "test_profiles": sorted(manifest.test_profiles.keys()),
            "missing_guides": missing_guides,
        }
    if cmd == "artifact":
        if args.artifact_op == "purge":
            art_root = data_dir / "artifacts"
            cutoff = time.time() - (max(0, int(args.days)) * 86400)
            removed: list[str] = []
            db_purged = 0
            state = StateStore(data_dir / "prkit.sqlite") if (args.purge_db and not args.dry_run) else None
            if art_root.is_dir():
                for child in sorted(art_root.rglob("*")):
                    if child.is_dir() and (child.parent.name == "audits" or child.parent.name.startswith("pr-")):
                        if args.days == 0 or child.stat().st_mtime < cutoff:
                            removed.append(str(child))
                            if not args.dry_run:
                                shutil.rmtree(child, ignore_errors=True)
                                if state is not None and child.parent.name == "audits":
                                    state.delete_audit_run(child.name)
                                    db_purged += 1
            return EXIT_OK, {
                "schema": SCHEMA_VERSION,
                "dry_run": bool(args.dry_run),
                "purged": removed,
                "db_rows_purged": db_purged,
                "db_records_retained": not bool(args.purge_db),
            }
    if cmd == "status":
        enrollment = _resolve_enrollment(data_dir, args.repo, repo_dir)
        engine = _make_engine(data_dir, enrollment)
        st = engine.status(enrollment, args.pr)
        if not st["rounds"] or any(r["state"] != "complete" for r in st["rounds"]):
            return EXIT_PENDING, st
        if st["findings_open"] > 0:
            return EXIT_ACTION_REQUIRED, st
        return EXIT_OK, st
    if cmd == "review":
        enrollment = _resolve_enrollment(data_dir, args.repo, repo_dir)
        engine = _make_engine(data_dir, enrollment)
        op = args.review_op
        if op == "start":
            return EXIT_OK, engine.run_review(enrollment, args.pr, request_id="initial", retry=False)
        if op == "resume":
            return EXIT_OK, engine.run_review(enrollment, args.pr, request_id=args.request, retry=True)
        if op == "request":
            req_id = args.request or uuid.uuid4().hex[:16]
            return EXIT_OK, engine.run_review(
                enrollment, args.pr, request_id=req_id, explicit_role=args.role or None, focus=args.focus
            )
        if op == "list":
            from prkit.state import RepoScope
            scope = RepoScope(enrollment.host, enrollment.installation_id, enrollment.repo_id)
            return EXIT_OK, {"schema": SCHEMA_VERSION, "pr": args.pr, "findings": engine.state.list_findings(scope, args.pr)}
        if op == "show":
            return EXIT_OK, engine.show_finding(enrollment, args.pr, args.finding)
        if op in ("accept", "modify", "reject", "resolve"):
            return EXIT_OK, engine.decide_finding(
                enrollment,
                args.pr,
                args.finding,
                action=op,
                reason=getattr(args, "reason", ""),
                evidence=getattr(args, "evidence", ""),
                apply_patch=bool(getattr(args, "apply_patch", False) or getattr(args, "dry_run", False)),
                dry_run=bool(getattr(args, "dry_run", False)),
                repo_dir=repo_dir,
            )
        if op == "verify":
            return EXIT_OK, engine.verify(enrollment, args.pr)
    if cmd == "audit":
        import datetime as _dt
        op = args.audit_op
        if op == "config":
            manifest_path = repo_dir / ".prkit" / "project.toml"
            manifest = (
                load_project_manifest(repo_dir)
                if manifest_path.is_file()
                else ProjectManifest(schema=SCHEMA_VERSION, base=_detect_git_default_branch(repo_dir))
            )
            audit_updates: dict[str, Any] = {}
            if args.schedule_utc:
                audit_updates["schedule_utc"] = args.schedule_utc
            if args.report_dir:
                audit_updates["report_dir"] = args.report_dir
            if args.report_filename_format:
                audit_updates["report_filename_format"] = args.report_filename_format
            if args.agents:
                audit_updates["agents"] = _split_csv(args.agents)
            if args.max_usd is not None:
                audit_updates["max_usd_per_audit"] = float(args.max_usd)
            if args.max_tokens is not None:
                audit_updates["max_tokens_per_audit"] = int(args.max_tokens)
            if args.max_files_per_agent is not None:
                audit_updates["max_files_per_agent"] = int(args.max_files_per_agent)
            if args.max_chars_per_agent is not None:
                audit_updates["max_chars_per_agent"] = int(args.max_chars_per_agent)
            if args.lookup_rounds is not None:
                audit_updates["lookup_rounds"] = int(args.lookup_rounds)
            if args.guide_max_chars is not None:
                audit_updates["guide_max_chars"] = int(args.guide_max_chars)
            manifest_updates: dict[str, Any] = {"audit": replace(manifest.audit, **audit_updates)}
            if args.denied_paths is not None:
                manifest_updates["denied_paths"] = _split_csv(args.denied_paths)
            if args.agent_sandbox is not None:
                manifest_updates["agent_sandbox_enabled"] = bool(args.agent_sandbox)
            saved = _write_manifest_atomic(repo_dir, replace(manifest, **manifest_updates))
            return EXIT_OK, {
                "schema": SCHEMA_VERSION,
                "manifest": str(saved),
                "denied_paths": list(replace(manifest, **manifest_updates).denied_paths),
                "agent_sandbox_enabled": replace(manifest, **manifest_updates).agent_sandbox_enabled,
                "audit_updated": sorted(audit_updates.keys()),
            }
        if op == "schedule":
            sched_time = args.time
            if not sched_time and (repo_dir / ".prkit" / "project.toml").is_file():
                sched_time = load_project_manifest(repo_dir).audit.schedule_utc
            return EXIT_OK, plan_audit_schedule(
                repo_dir=repo_dir,
                schedule_utc=sched_time or "02:00",
                data_dir=data_dir if args.data_dir else None,
                approve_external=not bool(args.no_approve_external),
                sandbox=bool(args.sandbox),
                task_name=args.task_name,
            )

        engine = _make_audit_engine(data_dir)
        detected_repo = _detect_repo_full_name(repo_dir) or repo_dir.name
        if op == "run":
            external_ok = bool(args.approve_external)
            sandbox_ok = bool(args.sandbox)
            agent_sb_ok = not bool(args.no_agent_sandbox)
            denied_paths = _split_csv(args.denied_paths)
            registry = load_registry(data_dir)
            if detected_repo:
                try:
                    enr = find_enrollment(registry, full_name=detected_repo)
                    external_ok = external_ok or enr.external_processing_approved
                    sandbox_ok = sandbox_ok or enr.sandbox_enabled
                    agent_sb_ok = agent_sb_ok and enr.agent_sandbox_enabled
                    denied_paths = tuple(dict.fromkeys((*enr.denied_paths, *denied_paths)))
                except PRKitError:
                    pass
            explicit_agents = [a.strip() for a in args.agents.split(",") if a.strip()] or None
            cli_paths = _split_csv(args.paths)
            audit_date = _dt.date.fromisoformat(args.date) if args.date else None
            out_path = Path(args.out).expanduser() if args.out else None
            return EXIT_OK, engine.run_audit(
                repo_dir,
                repo_key=detected_repo,
                ref=args.ref,
                explicit_agents=explicit_agents,
                cli_paths=cli_paths,
                focus=args.focus,
                audit_date=audit_date,
                out_path=out_path,
                external_approved=external_ok,
                sandbox_enabled=sandbox_ok,
                agent_sandbox_enabled=agent_sb_ok,
                denied_paths=denied_paths,
            )
        if op == "list":
            if not args.audit:
                runs = engine.state.list_audit_runs()
                for run in runs:
                    run["agents"] = {
                        r["agent"]: {"state": r["state"], "error_category": r["error_category"],
                                     "error_detail": r["error_detail"], **cache_stats(r)}
                        for r in engine.state.list_audit_agent_runs(run["audit_id"])
                    }
                    run["usage"] = engine.state.audit_usage_totals(run["audit_id"])
                return EXIT_OK, {"schema": SCHEMA_VERSION, "audits": runs}
            repo_filter = detected_repo if args.repo_dir else None
            repo_path_filter = str(repo_dir.resolve()) if args.repo_dir else None
            aid = engine.resolve_audit_id(
                "" if args.audit == "latest" else args.audit,
                repo_key=repo_filter,
                repo_path=repo_path_filter,
            )
            return EXIT_OK, engine.get_audit_view(aid)
        repo_filter = detected_repo if args.repo_dir else None
        repo_path_filter = str(repo_dir.resolve()) if args.repo_dir else None
        if op == "report":
            aid = engine.resolve_audit_id(
                "" if args.audit in ("", "latest") else args.audit,
                repo_key=repo_filter,
                repo_path=repo_path_filter,
            )
            if args.format == "json" or args.as_json:
                view = engine.get_audit_view(aid)
                if args.out:
                    Path(args.out).write_text(json.dumps(view, indent=2), encoding="utf-8")
                return EXIT_OK, view
            md = engine.render_report(aid)
            if args.out:
                Path(args.out).write_text(md, encoding="utf-8", newline="\n")
            return EXIT_OK, md
        aid = engine.resolve_audit_id(
            "" if args.audit in ("", "latest") else args.audit,
            repo_key=repo_filter,
            repo_path=repo_path_filter,
        )
        if op == "show":
            return EXIT_OK, engine.show_finding(aid, args.finding)
        if op in ("accept", "modify", "reject", "resolve"):
            return EXIT_OK, engine.decide_finding(
                aid,
                args.finding,
                action=op,
                reason=getattr(args, "reason", ""),
                evidence=getattr(args, "evidence", ""),
                apply_patch=bool(getattr(args, "apply_patch", False) or getattr(args, "dry_run", False)),
                dry_run=bool(getattr(args, "dry_run", False)),
                repo_dir=repo_dir,
                allow_base_branch=bool(getattr(args, "allow_base_branch", False)),
            )
    if cmd == "upgrade":
        return EXIT_OK, {
            "schema": SCHEMA_VERSION,
            "current_version": __version__,
            "dry_run": bool(args.dry_run),
            "command": "pip install --upgrade --no-deps ./dist/prkit-<version>-py3-none-any.whl",
            "note": "Upgrading the wheel preserves your PRKIT_HOME SQLite state, registry, profiles, and secrets.",
        }
    if cmd == "rollback":
        return EXIT_OK, {
            "schema": SCHEMA_VERSION,
            "command": "pip install --force-reinstall --no-deps ./dist/prkit-<previous-version>-py3-none-any.whl",
            "note": "Reinstall the previous verified wheel. Existing PRKIT_HOME state and secrets remain untouched.",
        }
    if cmd == "uninstall":
        return EXIT_OK, {
            "schema": SCHEMA_VERSION,
            "commands": [
                "pip uninstall -y prkit",
                f"Optional: remove per-user state directory {data_dir} after backing up any needed records.",
            ],
            "note": "Uninstalling does not modify repository files or existing CI workflows.",
        }
    raise ConfigError(f"Unknown command: {cmd!r}")


def entrypoint(argv: list[str] | None = None) -> int:
    try:
        code, payload = run_cli(argv)
        if isinstance(payload, str):
            print(payload, end="" if payload.endswith("\n") else "\n")
        else:
            print(json.dumps(payload, indent=2))
        return code
    except PRKitError as exc:
        print(json.dumps(exc.to_dict(), indent=2))
        return exc.exit_code
    except Exception as exc:
        print(json.dumps({"error": "operational_error", "detail": type(exc).__name__, "exit_code": EXIT_ERROR}, indent=2))
        return EXIT_ERROR
