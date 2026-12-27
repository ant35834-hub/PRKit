import json
from pathlib import Path

import pytest

from prkit.cli import run_cli

FIXTURE = Path(__file__).parent / "fixtures/develop/csv"


def check_export(mean, export):
    assert mean == json.loads((FIXTURE / "intent.json").read_text())["mean"], "incorrect mean"
    assert export.splitlines() == (FIXTURE / "expected.csv").read_text().splitlines(), "lost day or reading"


def test_independent_oracle():
    data = (FIXTURE / "input.csv").read_text()
    check_export(6, data)
    with pytest.raises(AssertionError, match="incorrect mean"):
        check_export(4, data)
    with pytest.raises(AssertionError, match="lost day"):
        check_export(6, data.replace("2026-01-02,\n", ""))


def test_standalone_review(tmp_path, monkeypatch):
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    code, report = run_cli(["--data-dir", str(tmp_path), "demo"])
    assert code == 0 and report["local_unittest_passed"]
    result = report["verify"]
    assert result["schema"] == 1 and result["verified"] is True
    assert result["ci_status"] == "unavailable"
