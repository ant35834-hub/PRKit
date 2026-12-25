"""Optional isolated Docker sandbox for validating reviewer-proposed patches and tests.

Security properties:
- Never executes model-supplied shell commands; only runs approved harnesses
  (`python -B -m unittest` and `node --test`).
- Requires pinned `@sha256:` image digests (`--pull=never`).
- Zero host bind mounts, zero host env vars, `--network=none`, `--read-only`,
  `--cap-drop=ALL`, `--security-opt=no-new-privileges`, `--user=65534:65534`,
  bounded CPU/RAM/pids/timeout, unpacked via stdin tar into tmpfs.
- When Docker or an approved runtime image is absent or unsupported, returns
  `status = "unverified"` honestly without fabricating validation.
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

from prkit.patches import NEW_TEST_RE, is_safe_patch_path

UNPACK_SCRIPT = """set -eu
tar -xf - -C /work
cd /work
exec "$@" >/dev/null 2>&1
"""


def find_docker_binary() -> str | None:
    return shutil.which("docker")


def _pack_tar(files: dict[str, str], *, max_bytes: int = 24_000_000) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for rel, content in sorted(files.items()):
            if not is_safe_patch_path(rel):
                raise ValueError(f"Unsafe sandbox path: {rel!r}")
            raw = content.encode("utf-8")
            info = tarfile.TarInfo(rel)
            info.size = len(raw)
            tar.addfile(info, io.BytesIO(raw))
            if buf.tell() > max_bytes:
                raise ValueError("Sandbox input exceeds 24 MB limit")
    return buf.getvalue()


def run_harness_in_docker(
    docker_bin: str,
    files: dict[str, str],
    test_path: str,
    image_digest: str,
    *,
    timeout_s: int = 55,
) -> dict[str, Any]:
    """Run an approved unittest or node:test harness in an isolated disposable container."""
    is_python = test_path.endswith(".py")
    runtime = "python" if is_python else "node"
    if not re.fullmatch(rf"[a-z0-9._/-]*{runtime}@sha256:[a-f0-9]{{64}}", image_digest):
        raise ValueError(f"Sandbox image for {runtime} must be pinned by @sha256 digest")

    tar_bytes = _pack_tar(files)
    container_name = f"prkit-sandbox-{uuid.uuid4().hex[:16]}"
    if is_python:
        harness_cmd = [
            "python", "-B", "-m", "unittest", "discover",
            "-s", Path(test_path).parent.as_posix(),
            "-p", Path(test_path).name,
        ]
    else:
        harness_cmd = ["node", "--test", "./" + test_path]

    cmd = [
        docker_bin, "run", "--pull=never", "--rm", "-i",
        "--name", container_name,
        "--network=none",
        "--read-only",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--user=65534:65534",
        "--memory=384m",
        "--memory-swap=384m",
        "--cpus=1",
        "--pids-limit=48",
        "--log-driver=none",
        "--tmpfs=/work:rw,noexec,nosuid,nodev,size=64m,mode=1777",
        "--tmpfs=/tmp:rw,noexec,nosuid,nodev,size=16m,mode=1777",
        "--entrypoint=/bin/sh",
        image_digest,
        "-c", UNPACK_SCRIPT,
        "worker",
        *harness_cmd,
    ]
    try:
        proc = subprocess.run(
            cmd,
            input=tar_bytes,
            timeout=timeout_s,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return {"harness": " ".join(harness_cmd), "exit_code": proc.returncode}
    except subprocess.TimeoutExpired:
        subprocess.run(
            [docker_bin, "rm", "-f", container_name],
            capture_output=True,
            timeout=15,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return {"harness": " ".join(harness_cmd), "exit_code": -1, "timeout": True}


def validate_patch_in_sandbox(
    source: dict[str, str],
    changed: dict[str, str],
    images: dict[str, str],
    *,
    enabled: bool = False,
    docker_bin: str | None = None,
) -> dict[str, Any]:
    """Validate changed files + regression test in an isolated container if enabled.

    Returns a structured dict with `status` in:
      - `unverified`      : sandbox disabled, Docker unavailable, image not pinned, or unsupported runtime
      - `untested`        : patch includes no supported regression test
      - `regression-pass` : regression test failed before fix (exit != 0) and passed after fix (exit == 0)
      - `unconfirmed`     : test ran but did not demonstrate fail-before / pass-after
    """
    if not enabled:
        return {"status": "unverified", "reason": "sandbox_disabled"}

    tests = [p for p in changed if NEW_TEST_RE.search(p)]
    if not tests:
        return {"status": "untested", "reason": "no_regression_test_in_patch"}
    if len(tests) > 3:
        return {"status": "unverified", "reason": "too_many_test_files"}

    docker = docker_bin or find_docker_binary()
    if not docker:
        return {"status": "unverified", "reason": "docker_unavailable"}

    results: dict[str, Any] = {}
    all_confirmed = True
    for test_path in tests:
        if test_path.endswith(".py"):
            runtime = "python"
            exts = {".py"}
        elif test_path.endswith((".js", ".mjs", ".cjs")):
            runtime = "node"
            exts = {".js", ".mjs", ".cjs"}
        else:
            return {"status": "unverified", "reason": f"unsupported_runtime:{Path(test_path).suffix}"}

        image = images.get(runtime, "")
        if not image:
            return {"status": "unverified", "reason": f"unpinned_image:{runtime}"}

        before_files = {
            p: v
            for p, v in source.items()
            if is_safe_patch_path(p) and Path(p).suffix in exts and Path(p).parent == Path(test_path).parent
        }
        before_files.update({p: changed[p] for p in tests if Path(p).suffix in exts})
        before_files.update({p: source[p] for p in changed if p in source and Path(p).suffix in exts and p not in tests})
        after_files = {**before_files, **changed}

        try:
            before_res = run_harness_in_docker(docker, before_files, test_path, image)
            after_res = run_harness_in_docker(docker, after_files, test_path, image)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            return {"status": "unverified", "reason": f"sandbox_error:{type(exc).__name__}"}

        results[test_path] = {
            "harness": after_res["harness"],
            "before_exit": before_res["exit_code"],
            "after_exit": after_res["exit_code"],
        }
        if not (before_res["exit_code"] != 0 and after_res["exit_code"] == 0):
            all_confirmed = False

    return {
        "status": "regression-pass" if all_confirmed else "unconfirmed",
        "results": results,
    }
