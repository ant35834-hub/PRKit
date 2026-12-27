from __future__ import annotations

from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import subprocess
import sys

import pytest

import prkit
from prkit.artifacts import (
    ArtifactAccessError,
    ArtifactIntegrityError,
    ArtifactStore,
    REDACTED_TOKEN,
)
from prkit.journal import (
    AttemptExpiredError,
    IdempotentConsumer,
    VersionConflictError,
    WorkJournal,
)
from prkit.projects import Projects


def test_kill_between_commit_and_delivery_emits_once_logically_on_duplicate_delivery(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "crash_recovery.db"
    projects = Projects(db_path)
    project_id = projects.create("Crash-safe outbox project")

    src_root = str(Path(prkit.__file__).resolve().parent.parent)
    child_script = (
        "import os, sys\n"
        "from pathlib import Path\n"
        "from prkit.journal import WorkJournal\n"
        "journal = WorkJournal(Path(sys.argv[1]))\n"
        "journal.create_action(sys.argv[2], 'build', payload={'step': 'compile'})\n"
        "os._exit(137)\n"
    )
    env = dict(os.environ)
    existing_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = src_root if not existing_pp else f"{src_root}{os.pathsep}{existing_pp}"

    proc = subprocess.run(
        [sys.executable, "-c", child_script, str(db_path), project_id],
        env=env,
        capture_output=True,
        check=False,
    )
    assert proc.returncode == 137

    # Restarted process discovers committed action and its pending notification.
    consumer = IdempotentConsumer()
    restarted_1 = WorkJournal(db_path)
    pending_before = restarted_1.pending_notifications(project_id=project_id)
    assert len(pending_before) == 1
    assert pending_before[0].status == "pending"

    # First delivery delivers to consumer, then crashes before ack (auto_ack=False).
    first_pass = restarted_1.deliver_pending(consumer.handle, project_id=project_id, auto_ack=False)
    assert len(first_pass) == 1
    assert first_pass[0].delivery_attempts == 1
    assert len(consumer.emitted) == 1

    # Second restart re-delivers the unacknowledged notification and acks it.
    restarted_2 = WorkJournal(db_path)
    second_pass = restarted_2.deliver_pending(consumer.handle, project_id=project_id, auto_ack=True)
    assert len(second_pass) == 1
    assert second_pass[0].delivery_attempts == 2
    assert second_pass[0].status == "acknowledged"

    # Logical event was emitted exactly once despite duplicate physical delivery.
    assert len(consumer.emitted) == 1
    assert consumer.duplicate_skips == 1
    assert restarted_2.pending_notifications(project_id=project_id) == []


def test_timeline_rebuild_versioning_expiring_attempts_and_client_cursors(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "work.db"
    projects = Projects(db_path)
    project_id = projects.create("Timeline and cursor project")

    journal = WorkJournal(db_path)
    action = journal.create_action(project_id, "implement", payload={"target": "parser"})
    assert action.version == 1

    updated = journal.transition_action(
        project_id,
        action.action_id,
        "running",
        expected_version=1,
    )
    assert updated.version == 2

    with pytest.raises(VersionConflictError):
        journal.transition_action(
            project_id,
            action.action_id,
            "done",
            expected_version=1,
        )

    task = journal.create_task(project_id, action.action_id, "Write unit tests")
    t0 = datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)
    attempt = journal.start_attempt(project_id, task.task_id, "worker-1", ttl_seconds=30.0, now=t0)
    assert attempt.status == "running"

    # Lease expires after 30s.
    t_late = t0 + timedelta(seconds=45)
    expired = journal.expire_stale_attempts(project_id=project_id, now=t_late)
    assert [a.attempt_id for a in expired] == [attempt.attempt_id]
    assert expired[0].status == "expired"
    assert expired[0].version == 2

    with pytest.raises(AttemptExpiredError):
        journal.complete_attempt(project_id, attempt.attempt_id, now=t_late)

    # Fresh attempt completes cleanly and records candidate, decision, checkpoint.
    attempt2 = journal.start_attempt(
        project_id, task.task_id, "worker-2", ttl_seconds=60.0, now=t_late
    )
    done = journal.complete_attempt(
        project_id, attempt2.attempt_id, result={"exit_code": 0}, now=t_late + timedelta(seconds=10)
    )
    assert done.status == "completed"

    cand = journal.record_candidate(
        project_id,
        action_id=action.action_id,
        task_id=task.task_id,
        attempt_id=attempt2.attempt_id,
        summary="Parser patch v1",
    )
    journal.record_decision(
        project_id,
        "approved",
        action_id=action.action_id,
        candidate_id=cand.candidate_id,
        rationale="All tests pass",
    )
    journal.create_checkpoint(
        project_id,
        "post-approval",
        {"candidate_id": cand.candidate_id, "approved": True},
        action_id=action.action_id,
    )

    timeline_a = journal.rebuild_timeline(project_id)
    # Reopen from disk and rebuild exact same timeline.
    reopened = WorkJournal(db_path)
    timeline_b = reopened.rebuild_timeline(project_id)
    assert timeline_a == timeline_b
    assert [e.event_type for e in timeline_b] == [
        "action.created",
        "action.transitioned",
        "task.created",
        "attempt.started",
        "attempt.expired",
        "attempt.started",
        "attempt.completed",
        "candidate.recorded",
        "decision.recorded",
        "checkpoint.created",
    ]

    # Independent cursors per client.
    batch_ui = reopened.read_since_cursor("client-ui", project_id=project_id, limit=4)
    assert len(batch_ui) == 4
    reopened.advance_cursor(
        "client-ui",
        batch_ui[-1].seq,
        project_id=project_id,
        last_event_id=batch_ui[-1].event_id,
    )
    remaining_ui = reopened.read_since_cursor("client-ui", project_id=project_id, limit=50)
    assert len(remaining_ui) == 6
    assert remaining_ui[0].seq == batch_ui[-1].seq + 1

    # Second client still sees all 10 events from seq 0.
    batch_cli = reopened.read_since_cursor("client-cli", project_id=project_id, limit=50)
    assert len(batch_cli) == 10


def test_redacted_artifacts_project_isolation_and_missing_or_corrupted_evidence(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "artifacts.db"
    projects = Projects(db_path)
    proj_a = projects.create("Project A")
    proj_b = projects.create("Project B")

    store = ArtifactStore(db_path, blob_dir=tmp_path / "blobs")
    journal = WorkJournal(db_path, artifact_store=store)

    secret_payload = (
        "Run log line 1\n"
        "Authorization: Bearer super_secret_token_999\n"
        "api_key=sk-live-1234567890abcdef1234\n"
        + ("log-data " * 20000)
    )
    art_a = store.put(proj_a, secret_payload, content_type="text/plain", kind="build_log")
    assert art_a.redacted is True
    assert art_a.redaction_count >= 2

    _, retrieved = store.get(proj_a, art_a.artifact_id)
    decoded = retrieved.decode("utf-8")
    assert "super_secret_token_999" not in decoded
    assert "sk-live-1234567890abcdef1234" not in decoded
    assert REDACTED_TOKEN in decoded

    # Project B cannot retrieve Project A's attachment by ID or digest, nor attach it.
    with pytest.raises(ArtifactAccessError):
        store.get(proj_b, art_a.artifact_id)
    with pytest.raises(ArtifactAccessError):
        store.get_by_digest(proj_b, art_a.digest)
    with pytest.raises(ArtifactAccessError):
        journal.record_evidence(proj_b, "stolen", artifact_id=art_a.artifact_id)

    # Record two evidence entries for Project A (one will be corrupted, one deleted).
    art_corrupt = store.put(proj_a, b"evidence-content-corrupt", kind="test_report")
    art_missing = store.put(proj_a, b"evidence-content-missing", kind="coverage")
    ev_corrupt = journal.record_evidence(proj_a, "test_report", artifact_id=art_corrupt.artifact_id)
    ev_missing = journal.record_evidence(proj_a, "coverage", artifact_id=art_missing.artifact_id)

    # Both verify clean initially.
    initial_checks = {r.evidence_id: r for r in journal.verify_evidence(proj_a)}
    assert initial_checks[ev_corrupt.evidence_id].ok is True
    assert initial_checks[ev_missing.evidence_id].ok is True

    # Tamper with one blob and delete the other on disk.
    store.blob_path(art_corrupt.digest).write_bytes(b"TAMPERED BYTES")
    store.blob_path(art_missing.digest).unlink()

    checks = {r.evidence_id: r for r in journal.verify_evidence(proj_a)}
    assert checks[ev_corrupt.evidence_id].ok is False
    assert checks[ev_corrupt.evidence_id].status == "corrupted"
    assert checks[ev_missing.evidence_id].ok is False
    assert checks[ev_missing.evidence_id].status == "missing"

    with pytest.raises(ArtifactIntegrityError):
        store.get(proj_a, art_corrupt.artifact_id)
    with pytest.raises(ArtifactIntegrityError):
        store.get(proj_a, art_missing.artifact_id)


def test_export_retention_and_restore_preserve_financial_history(tmp_path: Path) -> None:
    db_path = tmp_path / "primary" / "prkit.db"
    blob_dir = tmp_path / "primary" / "blobs"
    projects = Projects(db_path)
    pid = projects.create("Billable engineering project")
    projects.revise(pid, "Billable engineering project v2")

    store = ArtifactStore(db_path, blob_dir=blob_dir)
    journal = WorkJournal(db_path, artifact_store=store)

    action = journal.create_action(pid, "verify", payload={"suite": "unit"})
    art = store.put(pid, b"junit xml report payload", kind="test_log")
    ev = journal.record_evidence(pid, "test_log", action_id=action.action_id, artifact_id=art.artifact_id)
    journal.record_financial_entry(
        pid,
        category="llm_tokens",
        amount_micros=125_000,
        currency="USD",
        action_id=action.action_id,
        description="Initial planning pass",
    )
    journal.record_financial_entry(
        pid,
        category="compute",
        amount_micros=50_000,
        currency="USD",
        action_id=action.action_id,
        description="Test runner execution",
    )

    # Acknowledge existing notifications so retention can prune them.
    consumer = IdempotentConsumer()
    journal.deliver_pending(consumer.handle, project_id=pid, auto_ack=True)

    # Export before retention pruning.
    export_dir = tmp_path / "export_bundle"
    exp = journal.export_project(pid, export_dir)
    assert exp.financial_entries == 2
    assert art.digest in exp.exported_blobs

    # Apply aggressive retention with a future cutoff; operational data prunes, financial stays.
    future_cutoff = datetime.now(timezone.utc) + timedelta(days=1)
    retention = journal.apply_retention(pid, older_than=future_cutoff)
    assert art.artifact_id in retention.pruned_artifacts
    assert retention.pruned_notifications >= 1
    assert retention.preserved_financial_entries == 2
    assert not store.blob_path(art.digest).exists()

    fin_after_retention = journal.list_financial_entries(pid)
    assert len(fin_after_retention) == 2
    assert sum(entry.amount_micros for entry in fin_after_retention) == 175_000

    # Restore export into a completely fresh database and blob directory.
    restored_db = tmp_path / "restored" / "prkit.db"
    restored_blobs = tmp_path / "restored" / "blobs"
    report = WorkJournal.restore_project(export_dir, restored_db, target_blob_dir=restored_blobs)
    assert report.project_id == pid
    assert report.restored_financial_entries == 2
    assert art.digest in report.restored_blobs

    restored_projects = Projects(restored_db)
    assert len(restored_projects.history(pid)) == 2

    restored_store = ArtifactStore(restored_db, blob_dir=restored_blobs)
    restored_journal = WorkJournal(restored_db, artifact_store=restored_store)
    _, restored_bytes = restored_store.get(pid, art.artifact_id)
    assert restored_bytes == b"junit xml report payload"

    ev_checks = restored_journal.verify_evidence(pid, ev.evidence_id)
    assert len(ev_checks) == 1
    assert ev_checks[0].ok is True

    restored_fin = restored_journal.list_financial_entries(pid)
    assert len(restored_fin) == 2
    assert sum(entry.amount_micros for entry in restored_fin) == 175_000
