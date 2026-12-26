"""Live sandbox checks use the local pinned image and never pull one."""
import os

import pytest

from prkit.sandbox import find_docker_binary, run_command_in_container


@pytest.mark.skipif(not os.getenv("PRKIT_TEST_PYTHON_IMAGE"), reason="requires a pinned local Python image")
def test_live_container_isolation(monkeypatch):
    monkeypatch.setenv("PRKIT_HOST_ONLY_CANARY", "host-only")
    check = """
import os, socket
from pathlib import Path

assert os.getuid() == os.getgid() == 65534
assert "PRKIT_HOST_ONLY_CANARY" not in os.environ
assert Path.cwd() == Path("/work")
assert Path("input.txt").read_text() == "snapshot"
assert os.statvfs("/").f_flag & os.ST_RDONLY
assert {name for _, name in socket.if_nameindex()} == {"lo"}
status = dict(line.split(":", 1) for line in Path("/proc/self/status").read_text().splitlines() if ":" in line)
assert int(status["CapEff"], 16) == 0
assert int(status["NoNewPrivs"]) == 1
Path("input.txt").write_text("temporary change")
Path("/tmp/check.txt").write_text("ok")
print("isolation checks passed")
"""
    runtime = find_docker_binary()
    assert runtime
    image = os.environ["PRKIT_TEST_PYTHON_IMAGE"]
    files = {"check.py": check, "input.txt": "snapshot"}
    for _ in range(2):
        result = run_command_in_container(runtime, files, ["python", "check.py"], image, timeout_s=30)
        assert result["exit_code"] == 0, result
        assert "isolation checks passed" in result["stdout"]
        assert result["isolation_tier"] == "container"
