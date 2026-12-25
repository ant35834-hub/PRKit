"""Optional distributed self-hosted testing module (P2 addon).

Independent of the AI reviewer: works with zero model credentials and no
reviewer service. Never disables VPNs, modifies system DNS, copies runner
credentials, or provisions physical hosts implicitly.
"""
from __future__ import annotations

import os
import platform
import shutil
import socket
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from prkit.config import ProjectManifest, SuiteConfig
from prkit.errors import ConfigError

# Pinned full commit SHA for actions/checkout@v4 (example reviewed pin; users may override).
DEFAULT_CHECKOUT_SHA = "11bd71901bbe5b1630ceea73d27597364c9af683"

DIAGNOSTIC_ENDPOINTS = (
    ("github_api", "api.github.com", "https://api.github.com/zen"),
    ("github_web", "github.com", "https://github.com"),
    ("pypi", "pypi.org", "https://pypi.org/simple/"),
    ("npm", "registry.npmjs.org", "https://registry.npmjs.org/"),
)


def discover_host() -> dict[str, Any]:
    """Read-only host capability inventory: OS, CPU, toolchains, Docker, WSL."""
    tools = {}
    for name in ("git", "python", "python3", "node", "npm", "cargo", "rustc", "docker", "pwsh", "wsl"):
        path = shutil.which(name)
        tools[name] = {"available": bool(path), "path": path or ""}

    wsl_distros: list[str] = []
    if sys.platform == "win32" and tools["wsl"]["available"]:
        try:
            proc = subprocess.run(
                ["wsl", "-l", "-q"],
                capture_output=True,
                timeout=10,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if proc.returncode == 0:
                raw = proc.stdout.decode("utf-16-le", "ignore") or proc.stdout.decode("utf-8", "ignore")
                wsl_distros = [line.strip().lstrip("\ufeff") for line in raw.splitlines() if line.strip()]
        except (OSError, subprocess.SubprocessError):
            pass

    return {
        "os": platform.system().lower(),
        "release": platform.release(),
        "arch": platform.machine().lower(),
        "cpu_count": os.cpu_count() or 1,
        "python_version": platform.python_version(),
        "tools": tools,
        "wsl_distros": wsl_distros,
        "default_capacity_slots": {"windows": 1, "linux": 1},
    }


def diagnose_network(*, timeout_s: int = 5) -> dict[str, Any]:
    """Read-only DNS and HTTPS reachability checks under the current user/service identity."""
    results: dict[str, Any] = {}
    for label, host, url in DIAGNOSTIC_ENDPOINTS:
        entry: dict[str, Any] = {"host": host, "dns_ok": False, "https_ok": False}
        try:
            socket.getaddrinfo(host, 443)
            entry["dns_ok"] = True
        except OSError as exc:
            entry["dns_error"] = type(exc).__name__
        if entry["dns_ok"]:
            try:
                req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": "PRKit-Doctor/0.1"})
                with urllib.request.urlopen(req, timeout=timeout_s) as resp:
                    entry["https_ok"] = 200 <= resp.status < 400
                    entry["status"] = resp.status
            except urllib.error.HTTPError as exc:
                entry["https_ok"] = exc.code in (200, 301, 302, 403, 405)
                entry["status"] = exc.code
            except OSError as exc:
                entry["https_error"] = type(exc).__name__
        results[label] = entry
    return results


def plan_host_registration(
    *,
    platforms: list[str],
    pool: str = "local",
    scope: str = "repo",
    dry_run: bool = True,
) -> dict[str, Any]:
    """Produce a safe, reversible, capability-specific host runner setup plan."""
    inventory = discover_host()
    valid_platforms = {"windows", "linux", "wsl", "macos"}
    bad = [p for p in platforms if p not in valid_platforms]
    if bad:
        raise ConfigError(f"Unsupported platform(s): {', '.join(bad)}")

    steps: list[dict[str, Any]] = []
    for plat in platforms:
        os_label = "linux" if plat == "wsl" else plat
        labels = ["self-hosted", inventory["arch"], pool, os_label]
        if inventory["tools"]["docker"]["available"] and os_label == "linux":
            labels.append("docker")
        steps.append({
            "platform": plat,
            "runner_labels": labels,
            "capacity_slot": 1,
            "work_dir_policy": f"Dedicated isolated _work directory per registration (never share .runner or .credentials)",
            "registration_scope": (
                "Organization runner group restricted to explicitly trusted repositories"
                if scope == "org"
                else "Repository-scoped registration (obtain a short-lived registration token from GitHub Settings -> Actions -> Runners)"
            ),
            "security_note": (
                "Persistent personal hosts are for trusted contributors only. "
                "Do not run untrusted public fork PRs on persistent hosts; keep coordinator credentials outside runner profiles."
            ),
        })

    return {
        "dry_run": dry_run,
        "pool": pool,
        "scope": scope,
        "host": inventory,
        "planned_registrations": steps,
        "smoke_job_required": True,
    }


def validate_suites(repo_root: Path, manifest: ProjectManifest) -> list[dict[str, Any]]:
    """Validate that every declared [[suite]] script exists on disk inside the repository."""
    if not manifest.suites:
        raise ConfigError("No [[suite]] entries declared in .prkit/project.toml")
    root_resolved = repo_root.resolve()
    validated: list[dict[str, Any]] = []
    for suite in manifest.suites:
        target = (repo_root / suite.entry).resolve()
        try:
            target.relative_to(root_resolved)
        except ValueError as exc:
            raise ConfigError(f"Suite {suite.id!r} entry escapes repository root: {suite.entry}") from exc
        if not target.is_file():
            raise ConfigError(f"Suite {suite.id!r} script does not exist: {suite.entry}")
        validated.append({
            "id": suite.id,
            "os": suite.os,
            "entry": suite.entry,
            "kind": suite.kind,
            "requires": list(suite.requires),
            "timeout_minutes": suite.timeout_minutes,
        })
    return validated


def _suite_run_command(suite: SuiteConfig) -> str:
    ext = Path(suite.entry).suffix.lower()
    if ext == ".sh":
        return f"bash ./{suite.entry}"
    if ext == ".ps1":
        return f"pwsh -NoProfile -NonInteractive -File ./{suite.entry}"
    if ext == ".py":
        return f"python -I ./{suite.entry}"
    raise ConfigError(f"Unsupported suite script extension: {suite.entry}")


def generate_ci_workflow(
    manifest: ProjectManifest,
    *,
    workflow_name: str = "PRKit Managed CI",
    checkout_sha: str = DEFAULT_CHECKOUT_SHA,
) -> str:
    """Generate a secure, parallel GitHub Actions workflow YAML from validated [[suite]] entries."""
    if not manifest.suites:
        raise ConfigError("Cannot generate managed CI workflow without [[suite]] entries")
    pool = manifest.pool or "local"
    lines = [
        f"name: {workflow_name}",
        "",
        "on:",
        "  pull_request:",
        f"    branches: [{manifest.base}]",
        "    types: [opened, synchronize, reopened, ready_for_review]",
        "  push:",
        f"    branches: [{manifest.base}]",
        "  workflow_dispatch:",
        "",
        "permissions:",
        "  contents: read",
        "",
        "concurrency:",
        "  group: prkit-ci-${{ github.workflow }}-${{ github.event.pull_request.number || github.ref }}",
        "  cancel-in-progress: ${{ github.event_name == 'pull_request' }}",
        "",
        "jobs:",
    ]

    for suite in manifest.suites:
        labels = ["self-hosted", pool, suite.os, *suite.requires]
        labels_yaml = ", ".join(labels)
        cmd = _suite_run_command(suite)
        lines.extend([
            f"  {suite.id}:",
            f"    name: {suite.id} ({suite.os})",
            f"    runs-on: [{labels_yaml}]",
            f"    timeout-minutes: {suite.timeout_minutes}",
            "    env:",
            f"      PRKIT_SUITE_ID: {suite.id}",
            "      PRKIT_CACHE_NAMESPACE: ${{ github.repository_id }}-${{ runner.os }}-" + suite.id,
            "      COMPOSE_PROJECT_NAME: prkit-${{ github.repository_id }}-${{ github.run_id }}-" + suite.id,
            "    steps:",
            f"      - uses: actions/checkout@{checkout_sha}",
            "        with:",
            "          persist-credentials: false",
            "      - name: Record tested commit",
            "        run: git log -1 --format=%H",
            f"      - name: Run {suite.id}",
            f"        run: {cmd}",
            "",
        ])

    return "\n".join(lines)
