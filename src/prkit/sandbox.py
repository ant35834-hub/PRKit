"""Isolated sandbox for validating reviewer-proposed patches and running agentic tests.

Security properties:
- Container backend supports Docker and rootless Podman with pinned `@sha256:` image digests
  (`--pull=never`), `--network=none`, `--read-only`, `--cap-drop=ALL`,
  `--security-opt=no-new-privileges`, `--user=65534:65534`, zero host bind mounts,
  zero host env vars, unpacked via stdin tar into tmpfs.
- Captures redacted stdout/stderr diagnostics (never discarded to `/dev/null`) so both
  agents (in agentic mode) and reviewers can inspect real compiler/test output.
- Copies full repository context (not just a single parent directory) so cross-directory
  imports and project manifests (`package.json`, `pyproject.toml`, `conftest.py`) work.
- Reports `isolation_tier` explicitly (`container` | `none`).
"""
from __future__ import annotations

import io
import re
import shutil
import subprocess
import tarfile
import uuid
from pathlib import Path
from typing import Any

from prkit.config import SAFE_IMAGE_RE, TestProfileConfig
from prkit.patches import NEW_TEST_RE, is_safe_finding_path
from prkit.redact import redact_text
from prkit.roles import is_denied_path

MAX_TAR_BYTES_DEFAULT = 256 * 1024 * 1024

UNPACK_SCRIPT = """set -eu
tar -xf - -C /work
cd /work
exec "$@"
"""


def find_docker_binary() -> str | None:
    """Return path to docker or podman CLI if available."""
    return shutil.which("docker") or shutil.which("podman")


def _pack_tar(
    files: dict[str, str],
    *,
    max_bytes: int | None = MAX_TAR_BYTES_DEFAULT,
    denied_paths: tuple[str, ...] = (),
) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for rel, content in sorted(files.items()):
            if not is_safe_finding_path(rel) or is_denied_path(rel, denied_paths):
                continue
            raw = content.encode("utf-8")
            info = tarfile.TarInfo(rel)
            info.size = len(raw)
            info.mode = 0o755 if (rel.endswith(".sh") or raw.startswith(b"#!")) else 0o644
            tar.addfile(info, io.BytesIO(raw))
            if max_bytes is not None and buf.tell() > max_bytes:
                raise ValueError(f"Sandbox input exceeds {max_bytes} byte limit")
    return buf.getvalue()


def _format_output(raw_bytes: bytes, *, max_chars: int = 16_000) -> str:
    text = redact_text(raw_bytes.decode("utf-8", "replace"))
    if max_chars > 0 and len(text) > max_chars:
        half = max_chars // 2
        return text[:half] + "\n... [output truncated] ...\n" + text[-half:]
    return text


def run_command_in_container(
    container_bin: str,
    files: dict[str, str],
    harness_cmd: list[str],
    image_digest: str,
    *,
    timeout_s: int = 300,
    memory: str = "2g",
    cpus: str = "2",
    pids_limit: int = 256,
    tmpfs_work: str = "512m",
    tmpfs_tmp: str = "128m",
    output_max_chars: int = 16_000,
    denied_paths: tuple[str, ...] = (),
    max_tar_bytes: int | None = MAX_TAR_BYTES_DEFAULT,
) -> dict[str, Any]:
    """Run an approved test command inside a hardened disposable container and capture redacted logs."""
    if not SAFE_IMAGE_RE.fullmatch(image_digest):
        raise ValueError("Sandbox image must be pinned by @sha256 digest")

    tar_bytes = _pack_tar(files, max_bytes=max_tar_bytes, denied_paths=denied_paths)
    container_name = f"prkit-sandbox-{uuid.uuid4().hex[:16]}"
    cmd = [
        container_bin, "run", "--pull=never", "--rm", "-i",
        "--name", container_name,
        "--network=none",
        "--read-only",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--user=65534:65534",
        f"--memory={memory}",
        f"--memory-swap={memory}",
        f"--cpus={cpus}",
        f"--pids-limit={pids_limit}",
        "--log-driver=none",
        f"--tmpfs=/work:rw,nosuid,nodev,size={tmpfs_work},mode=1777",
        f"--tmpfs=/tmp:rw,nosuid,nodev,size={tmpfs_tmp},mode=1777",
        "--entrypoint=/bin/sh",
        image_digest,
        "-c", UNPACK_SCRIPT,
        "worker",
        *harness_cmd,
    ]
    def _force_rm() -> None:
        try:
            subprocess.run(
                [container_bin, "rm", "-f", container_name],
                capture_output=True,
                timeout=15,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except (OSError, subprocess.SubprocessError):
            pass

    completed = False
    try:
        proc = subprocess.run(
            cmd,
            input=tar_bytes,
            timeout=timeout_s,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        completed = True
        return {
            "harness": " ".join(harness_cmd),
            "exit_code": proc.returncode,
            "stdout": _format_output(proc.stdout, max_chars=output_max_chars),
            "stderr": _format_output(proc.stderr, max_chars=output_max_chars),
            "isolation_tier": "container",
        }
    except subprocess.TimeoutExpired as exc:
        completed = True
        _force_rm()
        return {
            "harness": " ".join(harness_cmd),
            "exit_code": -1,
            "timeout": True,
            "stdout": _format_output(exc.stdout or b"", max_chars=output_max_chars),
            "stderr": _format_output(exc.stderr or b"", max_chars=output_max_chars),
            "isolation_tier": "container",
        }
    finally:
        if not completed:
            _force_rm()


def run_harness_in_docker(
    docker_bin: str,
    files: dict[str, str],
    test_path: str,
    image_digest: str,
    *,
    timeout_s: int = 300,
    denied_paths: tuple[str, ...] = (),
) -> dict[str, Any]:
    """Run an approved unittest or node:test harness in an isolated disposable container."""
    is_python = test_path.endswith(".py")
    runtime = "python" if is_python else "node"
    if not SAFE_IMAGE_RE.fullmatch(image_digest):
        raise ValueError(f"Sandbox image for {runtime} must be pinned by @sha256 digest")

    if is_python:
        harness_cmd = [
            "python", "-B", "-m", "unittest", "discover",
            "-s", Path(test_path).parent.as_posix(),
            "-p", Path(test_path).name,
        ]
    else:
        harness_cmd = ["node", "--test", "./" + test_path]

    return run_command_in_container(
        docker_bin,
        files,
        harness_cmd,
        image_digest,
        timeout_s=timeout_s,
        denied_paths=denied_paths,
    )


def run_test_profile(
    files: dict[str, str],
    profile: TestProfileConfig,
    *,
    container_bin: str | None = None,
    denied_paths: tuple[str, ...] = (),
) -> dict[str, Any]:
    """Execute a trusted project-defined TestProfileConfig in a pinned container."""
    runtime_bin = container_bin or find_docker_binary()
    if runtime_bin and profile.image:
        return run_command_in_container(
            runtime_bin,
            files,
            list(profile.command),
            profile.image,
            timeout_s=profile.timeout_s,
            memory=profile.memory,
            cpus=profile.cpus,
            pids_limit=profile.pids_limit,
            tmpfs_work=profile.tmpfs_work,
            tmpfs_tmp=profile.tmpfs_tmp,
            denied_paths=denied_paths,
        )
    return {
        "harness": " ".join(profile.command),
        "exit_code": -1,
        "status": "unverified",
        "reason": "container_or_image_unavailable",
        "isolation_tier": "none",
    }


def validate_patch_in_sandbox(
    source: dict[str, str],
    changed: dict[str, str],
    images: dict[str, str],
    *,
    enabled: bool = False,
    docker_bin: str | None = None,
    test_profiles: dict[str, TestProfileConfig] | None = None,
    denied_paths: tuple[str, ...] = (),
) -> dict[str, Any]:
    """Validate changed files + regression test in an isolated sandbox if enabled.

    Copies full repository context (minus denied_paths) so cross-directory imports work.
    Returns structured status + captured redacted stdout/stderr + isolation_tier.
    """
    if not enabled:
        return {"status": "unverified", "reason": "sandbox_disabled", "isolation_tier": "none"}

    tests = [p for p in changed if NEW_TEST_RE.search(p)]
    if not tests and not test_profiles:
        return {"status": "untested", "reason": "no_regression_test_in_patch", "isolation_tier": "none"}

    docker = docker_bin or find_docker_binary()
    if not docker:
        return {"status": "unverified", "reason": "docker_unavailable", "isolation_tier": "none"}

    # Full repository context (excluding denied_paths) for before and after checks
    base_snapshot = {
        p: v for p, v in source.items()
        if is_safe_finding_path(p) and not is_denied_path(p, denied_paths)
    }
    before_files = {**base_snapshot, **{p: changed[p] for p in tests if p in changed and not is_denied_path(p, denied_paths)}}
    after_files = {**base_snapshot, **{p: v for p, v in changed.items() if not is_denied_path(p, denied_paths)}}

    results: dict[str, Any] = {}
    all_confirmed = True
    isolation_tier = "container"

    if tests:
        for test_path in tests:
            if test_path.endswith(".py"):
                runtime = "python"
            elif test_path.endswith((".js", ".mjs", ".cjs")):
                runtime = "node"
            else:
                return {
                    "status": "unverified",
                    "reason": f"unsupported_runtime:{Path(test_path).suffix}",
                    "isolation_tier": "none",
                }

            image = images.get(runtime, "")
            try:
                if docker and image:
                    before_res = run_harness_in_docker(docker, before_files, test_path, image, denied_paths=denied_paths)
                    after_res = run_harness_in_docker(docker, after_files, test_path, image, denied_paths=denied_paths)
                    isolation_tier = "container"
                else:
                    return {
                        "status": "unverified",
                        "reason": f"unpinned_image:{runtime}",
                        "isolation_tier": "none",
                    }
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                return {
                    "status": "unverified",
                    "reason": f"sandbox_error:{type(exc).__name__}",
                    "isolation_tier": "none",
                }

            if any(r["exit_code"] in (125, 126) for r in (before_res, after_res)):
                return {"status": "unverified", "reason": "container_or_harness_unavailable",
                        "isolation_tier": "none"}
            if any(r.get("timeout") for r in (before_res, after_res)):
                return {
                    "status": "unconfirmed",
                    "reason": "test_timeout",
                    "isolation_tier": isolation_tier,
                    "results": {
                        test_path: {
                            "harness": after_res["harness"],
                            "before_exit": before_res["exit_code"],
                            "after_exit": after_res["exit_code"],
                            "before_stderr": before_res.get("stderr", ""),
                            "after_stdout": after_res.get("stdout", ""),
                            "after_stderr": after_res.get("stderr", ""),
                            "isolation_tier": isolation_tier,
                        }
                    },
                }
            results[test_path] = {
                "harness": after_res["harness"],
                "before_exit": before_res["exit_code"],
                "after_exit": after_res["exit_code"],
                "before_stderr": before_res.get("stderr", ""),
                "after_stdout": after_res.get("stdout", ""),
                "after_stderr": after_res.get("stderr", ""),
                "isolation_tier": isolation_tier,
            }
            if not (before_res["exit_code"] != 0 and after_res["exit_code"] == 0):
                all_confirmed = False
    if test_profiles:
        # Run configured project test profiles (filtered by caller to agent's profiles when applicable).
        for tp_id, tp in test_profiles.items():
            after_res = run_test_profile(after_files, tp, container_bin=docker, denied_paths=denied_paths)
            if after_res.get("status") == "unverified":
                if not tests:
                    return after_res
                results[tp_id] = after_res
                continue
            isolation_tier = after_res.get("isolation_tier", isolation_tier)
            results[tp_id] = {
                "harness": after_res.get("harness", ""),
                "after_exit": after_res.get("exit_code", -1),
                "after_stdout": after_res.get("stdout", ""),
                "after_stderr": after_res.get("stderr", ""),
                "isolation_tier": isolation_tier,
            }
            if after_res.get("exit_code") != 0:
                all_confirmed = False

    return {
        "status": "regression-pass" if all_confirmed else "unconfirmed",
        "isolation_tier": isolation_tier,
        "results": results,
    }
