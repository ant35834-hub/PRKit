from __future__ import annotations

from pathlib import Path
import sqlite3

import pytest

from prkit.migrations import (
    BASE_MIGRATIONS,
    Migration,
    MigrationError,
    apply_migrations,
    current_schema_version,
    open_database,
)
from prkit.projects import ProjectNotFoundError, Projects


def test_unambiguous_identities_for_sentence_same_name_folders_and_renamed_repo(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "prkit.db"
    projects = Projects(db_path)

    # 1. A sentence with no files, roots or repositories.
    sentence_id = projects.create(
        "Build a lightweight offline ledger for household expenses.",
        features=("CSV export", "Category budgets"),
        constraints=("Python 3.11 stdlib only",),
        suggestions=("Use SQLite WAL mode",),
        examples=("groceries: 42.50",),
        exclusions=("No cloud sync",),
        source="cli-prompt",
        stopping_point="plan",
    )
    sentence_proj = projects.get(sentence_id)
    assert sentence_proj.roots == ()
    assert sentence_proj.repositories == ()
    assert sentence_proj.latest.original_wording == (
        "Build a lightweight offline ledger for household expenses."
    )
    assert sentence_proj.latest.features == ("CSV export", "Category budgets")
    assert sentence_proj.latest.constraints == ("Python 3.11 stdlib only",)
    assert sentence_proj.latest.suggestions == ("Use SQLite WAL mode",)
    assert sentence_proj.latest.examples == ("groceries: 42.50",)
    assert sentence_proj.latest.exclusions == ("No cloud sync",)
    assert sentence_proj.latest.source == "cli-prompt"
    assert sentence_proj.latest.stopping_point == "plan"

    # 2. Two unrelated local folders with the exact same basename ("service").
    folder_a = tmp_path / "team_alpha" / "service"
    folder_b = tmp_path / "team_beta" / "service"
    folder_a.mkdir(parents=True)
    folder_b.mkdir(parents=True)

    proj_a = projects.create("Alpha billing service", roots=(folder_a,))
    proj_b = projects.create("Beta notification service", roots=(folder_b,))

    assert len({sentence_id, proj_a, proj_b}) == 3
    assert [p.project_id for p in projects.find_by_root(folder_a)] == [proj_a]
    assert [p.project_id for p in projects.find_by_root(folder_b)] == [proj_b]

    # 3. A repository that gets renamed preserves durable project identity.
    repo_proj = projects.create(
        "Maintain checkout API",
        repositories=(
            {
                "repo_id": "gh:repo-987654",
                "display_name": "acme/checkout-legacy",
                "remote_url": "https://example.invalid/acme/checkout-legacy.git",
            },
        ),
    )
    renamed = projects.rename_repository(
        repo_proj,
        "gh:repo-987654",
        display_name="acme/payments-core",
        remote_url="https://example.invalid/acme/payments-core.git",
    )
    assert renamed.project_id == repo_proj
    assert renamed.repo_id == "gh:repo-987654"
    assert renamed.display_name == "acme/payments-core"
    found = projects.find_by_repository("gh:repo-987654")
    assert len(found) == 1
    assert found[0].project_id == repo_proj
    assert found[0].repositories[0].display_name == "acme/payments-core"


def test_revise_goal_reopen_database_and_retrieve_both_revisions(tmp_path: Path) -> None:
    db_path = tmp_path / "durable.db"
    projects = Projects(db_path)

    pid = projects.create(
        "Create a CLI markdown linter.",
        features=("Heading checks",),
        constraints=("Zero external dependencies",),
        stopping_point="spec",
    )
    rev2 = projects.revise(
        pid,
        "Create a CLI markdown linter with autofix support.",
        features=("Heading checks", "Trailing whitespace autofix"),
        stopping_point="implement",
        summary="Expanded scope to include autofix",
    )
    assert rev2.revision == 2

    # Reopen from disk via a brand-new Projects instance.
    reopened = Projects(db_path)
    hist = reopened.history(pid)
    assert len(hist) == 2
    assert hist[0].revision == 1
    assert hist[0].original_wording == "Create a CLI markdown linter."
    assert hist[0].features == ("Heading checks",)
    assert hist[0].constraints == ("Zero external dependencies",)
    assert hist[0].stopping_point == "spec"

    assert hist[1].revision == 2
    assert hist[1].original_wording == "Create a CLI markdown linter with autofix support."
    assert hist[1].features == ("Heading checks", "Trailing whitespace autofix")
    assert hist[1].constraints == ("Zero external dependencies",)
    assert hist[1].stopping_point == "implement"
    assert hist[1].summary == "Expanded scope to include autofix"

    with pytest.raises(ProjectNotFoundError):
        reopened.history("prj_does_not_exist")


def test_failed_migration_rolls_back_atomically(tmp_path: Path) -> None:
    db_path = tmp_path / "rollback.db"
    projects = Projects(db_path)
    pid = projects.create("Keep this project intact across failed migration")
    version_before = current_schema_version(db_path)
    assert version_before == 3

    broken_migration = Migration(
        version=99,
        name="099_broken_migration",
        statements=(
            "CREATE TABLE should_be_rolled_back (id INTEGER PRIMARY KEY, val TEXT NOT NULL)",
            "INSERT INTO should_be_rolled_back (id, val) VALUES (1, 'partial')",
            "THIS IS INVALID SQL SYNTAX",
        ),
    )

    with pytest.raises(MigrationError):
        apply_migrations(db_path, migrations=(*BASE_MIGRATIONS, broken_migration))

    assert current_schema_version(db_path) == version_before

    conn = open_database(db_path)
    try:
        table_row = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='should_be_rolled_back'"
        ).fetchone()
        assert table_row is None
    finally:
        conn.close()

    reopened = Projects(db_path)
    assert reopened.get(pid).latest.original_wording == (
        "Keep this project intact across failed migration"
    )


def test_existing_review_and_audit_records_work_without_enabling_develop(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "shared_state.db"

    # Simulate an existing Review + Audit store running without Develop/Projects enabled.
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            "CREATE TABLE reviews (review_id TEXT PRIMARY KEY, pr_number INTEGER NOT NULL, verdict TEXT NOT NULL)"
        )
        conn.execute(
            "CREATE TABLE audit_log (audit_id INTEGER PRIMARY KEY AUTOINCREMENT, action TEXT NOT NULL, actor TEXT NOT NULL)"
        )
        conn.execute(
            "INSERT INTO reviews (review_id, pr_number, verdict) VALUES ('rev-101', 42, 'approve')"
        )
        conn.execute(
            "INSERT INTO audit_log (action, actor) VALUES ('review.completed', 'reviewer-bot')"
        )
        conn.commit()
    finally:
        conn.close()

    # Verify Review tables work before Develop tables even exist.
    conn = sqlite3.connect(str(db_path))
    try:
        tables_before = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        assert "reviews" in tables_before
        assert "audit_log" in tables_before
        assert "projects" not in tables_before
    finally:
        conn.close()

    # Now enable Develop migrations on the same database and verify old records are preserved.
    projects = Projects(db_path)
    pid = projects.create("Coexist with legacy review records")
    assert projects.get(pid).project_id == pid

    conn = sqlite3.connect(str(db_path))
    try:
        reviews = conn.execute("SELECT review_id, pr_number, verdict FROM reviews").fetchall()
        audits = conn.execute("SELECT action, actor FROM audit_log").fetchall()
        assert reviews == [("rev-101", 42, "approve")]
        assert audits == [("review.completed", "reviewer-bot")]
    finally:
        conn.close()
