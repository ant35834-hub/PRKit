"""Tests for golden-path demo, offline synthetic benchmark, runners addon, and CLI."""
from __future__ import annotations

import subprocess
from pathlib import Path

from prkit.benchmark import format_benchmark_markdown, run_benchmark
from prkit.cli import run_cli
from prkit.config import load_project_manifest
from prkit.demo import run_demo
from prkit.errors import EXIT_OK
from prkit.runners import generate_ci_workflow, plan_host_registration, validate_suites


def test_golden_path_demo_end_to_end():
    result = run_demo()
    assert result["round_state"] == "complete"
    assert result["findings_count"] == 3
    assert result["dispositions"]["F-sec-1"]["applied"] is True
    assert result["dispositions"]["F-int-1"]["modified_first"] is True
    assert result["dispositions"]["F-int-1"]["resolution"] == "resolved"
    assert result["dispositions"]["F-sec-2"]["resolution"] == "dismissed"
    assert result["local_unittest_passed"] is True
    assert result["verify"]["verified"] is True
    assert result["verify"]["ci_status"] == "unavailable"


def test_offline_synthetic_benchmark_and_markdown_report():
    report = run_benchmark(mode="offline")
    assert report["sample_size"] == 9
    assert report["failed_calls"] == 0
    m = report["metrics"]
    assert m["recall"]["numerator"] == 7 and m["recall"]["denominator"] == 7
    assert m["false_positives_on_clean"]["numerator"] == 0
    assert m["patch_application"]["numerator"] == 5 and m["patch_application"]["denominator"] == 5
    assert m["oracle_fix_pass"]["numerator"] == 5 and m["oracle_fix_pass"]["denominator"] == 5
    assert m["regression_fail_before_pass_after"]["numerator"] >= 4
    md = format_benchmark_markdown(report)
    assert "PRKit Synthetic Benchmark Report" in md
    assert "B01-missing-auth" in md
    assert "B09-clean-control-auth" in md


def test_cli_setup_init_idempotency_doctor_and_runners(tmp_path: Path):
    data_dir = tmp_path / "prkit-home"
    repo_dir = tmp_path / "sample-repo"
    repo_dir.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=str(repo_dir), check=True, capture_output=True)
    (repo_dir / "README.md").write_text("# Sample\n", encoding="utf-8")
    (repo_dir / "AGENTS.md").write_text("# Existing Agent Rules\nKeep this untouched.\n", encoding="utf-8")

    # setup
    code, res = run_cli(["--data-dir", str(data_dir), "setup", "--demo-profile"])
    assert code == EXIT_OK
    assert (data_dir / "profiles.toml").is_file()
    assert (data_dir / "registry.toml").is_file()

    # init --dry-run does not create files or touch .github/workflows
    code, dry = run_cli(["--repo-dir", str(repo_dir), "init", "--dry-run", "--agents-block"])
    assert code == EXIT_OK
    assert dry["dry_run"] is True
    assert dry["workflows_modified"] is False
    assert not (repo_dir / ".prkit" / "project.toml").exists()

    # init writes .prkit/project.toml and preserves existing AGENTS.md content
    code, applied = run_cli(["--repo-dir", str(repo_dir), "init", "--agents-block"])
    assert code == EXIT_OK
    assert (repo_dir / ".prkit" / "project.toml").is_file()
    assert not (repo_dir / ".github" / "workflows").exists()
    agents_text = (repo_dir / "AGENTS.md").read_text(encoding="utf-8")
    assert "Keep this untouched." in agents_text
    assert "prkit:agents:start" in agents_text

    # Re-running init produces zero diff
    code, second = run_cli(["--repo-dir", str(repo_dir), "init", "--agents-block"])
    assert code == EXIT_OK
    assert all(not c["changed"] for c in second["changes"])

    # doctor makes zero paid calls
    code, doc = run_cli(["--data-dir", str(data_dir), "--repo-dir", str(repo_dir), "doctor"])
    assert code == EXIT_OK
    assert doc["paid_calls_made"] == 0
    assert doc["profiles"]["valid"] is True
    assert doc["project_manifest"]["valid"] is True

    # Optional runners module: host plan, suite validation, and workflow generation
    plan = plan_host_registration(platforms=["windows", "wsl"], pool="local", dry_run=True)
    assert len(plan["planned_registrations"]) == 2
    assert "windows" in plan["planned_registrations"][0]["runner_labels"]
    assert "linux" in plan["planned_registrations"][1]["runner_labels"]

    (repo_dir / "ci").mkdir()
    (repo_dir / "ci" / "unit.sh").write_text("#!/usr/bin/env bash\necho ok\n", encoding="utf-8")
    (repo_dir / "ci" / "e2e.sh").write_text("#!/usr/bin/env bash\necho ok\n", encoding="utf-8")
    code, _ = run_cli(["--repo-dir", str(repo_dir), "init", "--runners", "--pool", "local"])
    assert code == EXIT_OK
    manifest = load_project_manifest(repo_dir)
    validated = validate_suites(repo_dir, manifest)
    assert len(validated) == 2
    wf = generate_ci_workflow(manifest)
    assert "permissions:\n  contents: read" in wf
    assert "persist-credentials: false" in wf
    assert "runs-on: [self-hosted, local, linux]" in wf


def test_global_flags_accepted_after_subcommands(tmp_path: Path):
    data_dir = tmp_path / "post-flags-home"
    repo_dir = tmp_path / "post-flags-repo"
    repo_dir.mkdir()
    code, _ = run_cli(["setup", "--demo-profile", "--data-dir", str(data_dir)])
    assert code == EXIT_OK
    code, listed = run_cli(["repo", "list", "--data-dir", str(data_dir), "--json"])
    assert code == EXIT_OK and listed["repos"] == []
    code, doc = run_cli(["doctor", "--data-dir", str(data_dir), "--repo-dir", str(repo_dir)])
    assert code == EXIT_OK and doc["paid_calls_made"] == 0

