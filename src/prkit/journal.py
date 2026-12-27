from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
import hashlib
import json
from pathlib import Path
import sqlite3
from typing import Any, Callable, Iterator, Mapping
import uuid

from prkit.artifacts import (
    ArtifactAccessError,
    ArtifactStore,
    redact_bytes,
)
from prkit.migrations import (
    BASE_MIGRATIONS,
    apply_migrations,
    format_ts,
    open_database,
    parse_ts,
    resolve_db_path,
    utc_now,
)


class JournalError(Exception):
    """Base error for work journal operations."""


class VersionConflictError(JournalError):
    """Raised when optimistic concurrency version check fails."""


class AttemptExpiredError(JournalError):
    """Raised when mutating or completing an expired attempt."""


class RestoreError(JournalError):
    """Raised when an export bundle fails integrity checks during restore."""


@dataclass(frozen=True)
class ActionRecord:
    action_id: str
    project_id: str
    kind: str
    status: str
    version: int
    payload: dict[str, Any]
    created_at: str
    updated_at: str


@dataclass(frozen=True)
class TaskRecord:
    task_id: str
    action_id: str
    project_id: str
    title: str
    status: str
    version: int
    payload: dict[str, Any]
    created_at: str
    updated_at: str


@dataclass(frozen=True)
class AttemptRecord:
    attempt_id: str
    task_id: str
    project_id: str
    worker_id: str
    status: str
    version: int
    lease_expires_at: str
    started_at: str
    finished_at: str | None
    result: dict[str, Any]


@dataclass(frozen=True)
class CandidateRecord:
    candidate_id: str
    project_id: str
    action_id: str | None
    task_id: str | None
    attempt_id: str | None
    status: str
    version: int
    summary: str
    artifact_id: str | None
    payload: dict[str, Any]
    created_at: str
    updated_at: str


@dataclass(frozen=True)
class EvidenceRecord:
    evidence_id: str
    project_id: str
    action_id: str | None
    task_id: str | None
    candidate_id: str | None
    kind: str
    artifact_id: str | None
    expected_digest: str
    version: int
    metadata: dict[str, Any]
    created_at: str


@dataclass(frozen=True)
class EvidenceVerification:
    evidence_id: str
    project_id: str
    ok: bool
    status: str
    expected_digest: str
    actual_digest: str | None
    detail: str


@dataclass(frozen=True)
class DecisionRecord:
    decision_id: str
    project_id: str
    action_id: str | None
    candidate_id: str | None
    outcome: str
    rationale: str
    actor: str
    version: int
    metadata: dict[str, Any]
    created_at: str


@dataclass(frozen=True)
class CheckpointRecord:
    checkpoint_id: str
    project_id: str
    action_id: str | None
    label: str
    state: dict[str, Any]
    version: int
    created_at: str


@dataclass(frozen=True)
class TimelineEvent:
    seq: int
    event_id: str
    project_id: str
    entity_type: str
    entity_id: str
    entity_version: int
    event_type: str
    payload: dict[str, Any]
    created_at: str


@dataclass(frozen=True)
class NotificationRecord:
    notification_id: str
    event_seq: int
    event_id: str
    project_id: str
    channel: str
    payload: dict[str, Any]
    status: str
    delivery_attempts: int
    created_at: str
    delivered_at: str | None
    acknowledged_at: str | None


@dataclass(frozen=True)
class ClientCursor:
    client_id: str
    project_id: str
    last_seq: int
    last_event_id: str | None
    updated_at: str


@dataclass(frozen=True)
class FinancialEntry:
    entry_id: str
    project_id: str
    action_id: str | None
    attempt_id: str | None
    category: str
    amount_micros: int
    currency: str
    description: str
    metadata: dict[str, Any]
    created_at: str


@dataclass(frozen=True)
class RetentionReport:
    project_id: str
    pruned_notifications: int
    pruned_artifacts: tuple[str, ...]
    preserved_financial_entries: int


@dataclass(frozen=True)
class ExportReport:
    project_id: str
    export_dir: Path
    bundle_digest: str
    exported_blobs: tuple[str, ...]
    financial_entries: int


@dataclass(frozen=True)
class RestoreReport:
    project_id: str
    restored_events: int
    restored_blobs: tuple[str, ...]
    restored_financial_entries: int


class IdempotentConsumer:
    """Deduplicates at-least-once notification deliveries by logical event_id."""

    def __init__(self) -> None:
        self._seen_event_ids: set[str] = set()
        self.emitted: list[NotificationRecord] = []
        self.duplicate_skips: int = 0

    def handle(self, notification: NotificationRecord) -> bool:
        if notification.event_id in self._seen_event_ids:
            self.duplicate_skips += 1
            return False
        self._seen_event_ids.add(notification.event_id)
        self.emitted.append(notification)
        return True


def _row_to_action(row: sqlite3.Row) -> ActionRecord:
    return ActionRecord(
        action_id=str(row["action_id"]),
        project_id=str(row["project_id"]),
        kind=str(row["kind"]),
        status=str(row["status"]),
        version=int(row["version"]),
        payload=dict(json.loads(row["payload_json"])),
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
    )


def _row_to_task(row: sqlite3.Row) -> TaskRecord:
    return TaskRecord(
        task_id=str(row["task_id"]),
        action_id=str(row["action_id"]),
        project_id=str(row["project_id"]),
        title=str(row["title"]),
        status=str(row["status"]),
        version=int(row["version"]),
        payload=dict(json.loads(row["payload_json"])),
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
    )


def _row_to_attempt(row: sqlite3.Row) -> AttemptRecord:
    return AttemptRecord(
        attempt_id=str(row["attempt_id"]),
        task_id=str(row["task_id"]),
        project_id=str(row["project_id"]),
        worker_id=str(row["worker_id"]),
        status=str(row["status"]),
        version=int(row["version"]),
        lease_expires_at=str(row["lease_expires_at"]),
        started_at=str(row["started_at"]),
        finished_at=None if row["finished_at"] is None else str(row["finished_at"]),
        result=dict(json.loads(row["result_json"])),
    )


def _row_to_candidate(row: sqlite3.Row) -> CandidateRecord:
    return CandidateRecord(
        candidate_id=str(row["candidate_id"]),
        project_id=str(row["project_id"]),
        action_id=None if row["action_id"] is None else str(row["action_id"]),
        task_id=None if row["task_id"] is None else str(row["task_id"]),
        attempt_id=None if row["attempt_id"] is None else str(row["attempt_id"]),
        status=str(row["status"]),
        version=int(row["version"]),
        summary=str(row["summary"]),
        artifact_id=None if row["artifact_id"] is None else str(row["artifact_id"]),
        payload=dict(json.loads(row["payload_json"])),
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
    )


def _row_to_evidence(row: sqlite3.Row) -> EvidenceRecord:
    return EvidenceRecord(
        evidence_id=str(row["evidence_id"]),
        project_id=str(row["project_id"]),
        action_id=None if row["action_id"] is None else str(row["action_id"]),
        task_id=None if row["task_id"] is None else str(row["task_id"]),
        candidate_id=None if row["candidate_id"] is None else str(row["candidate_id"]),
        kind=str(row["kind"]),
        artifact_id=None if row["artifact_id"] is None else str(row["artifact_id"]),
        expected_digest=str(row["expected_digest"]),
        version=int(row["version"]),
        metadata=dict(json.loads(row["metadata_json"])),
        created_at=str(row["created_at"]),
    )


def _row_to_decision(row: sqlite3.Row) -> DecisionRecord:
    return DecisionRecord(
        decision_id=str(row["decision_id"]),
        project_id=str(row["project_id"]),
        action_id=None if row["action_id"] is None else str(row["action_id"]),
        candidate_id=None if row["candidate_id"] is None else str(row["candidate_id"]),
        outcome=str(row["outcome"]),
        rationale=str(row["rationale"]),
        actor=str(row["actor"]),
        version=int(row["version"]),
        metadata=dict(json.loads(row["metadata_json"])),
        created_at=str(row["created_at"]),
    )


def _row_to_checkpoint(row: sqlite3.Row) -> CheckpointRecord:
    return CheckpointRecord(
        checkpoint_id=str(row["checkpoint_id"]),
        project_id=str(row["project_id"]),
        action_id=None if row["action_id"] is None else str(row["action_id"]),
        label=str(row["label"]),
        state=dict(json.loads(row["state_json"])),
        version=int(row["version"]),
        created_at=str(row["created_at"]),
    )


def _row_to_event(row: sqlite3.Row) -> TimelineEvent:
    return TimelineEvent(
        seq=int(row["seq"]),
        event_id=str(row["event_id"]),
        project_id=str(row["project_id"]),
        entity_type=str(row["entity_type"]),
        entity_id=str(row["entity_id"]),
        entity_version=int(row["entity_version"]),
        event_type=str(row["event_type"]),
        payload=dict(json.loads(row["payload_json"])),
        created_at=str(row["created_at"]),
    )


def _row_to_notification(row: sqlite3.Row) -> NotificationRecord:
    return NotificationRecord(
        notification_id=str(row["notification_id"]),
        event_seq=int(row["event_seq"]),
        event_id=str(row["event_id"]),
        project_id=str(row["project_id"]),
        channel=str(row["channel"]),
        payload=dict(json.loads(row["payload_json"])),
        status=str(row["status"]),
        delivery_attempts=int(row["delivery_attempts"]),
        created_at=str(row["created_at"]),
        delivered_at=None if row["delivered_at"] is None else str(row["delivered_at"]),
        acknowledged_at=None if row["acknowledged_at"] is None else str(row["acknowledged_at"]),
    )


def _row_to_financial(row: sqlite3.Row) -> FinancialEntry:
    return FinancialEntry(
        entry_id=str(row["entry_id"]),
        project_id=str(row["project_id"]),
        action_id=None if row["action_id"] is None else str(row["action_id"]),
        attempt_id=None if row["attempt_id"] is None else str(row["attempt_id"]),
        category=str(row["category"]),
        amount_micros=int(row["amount_micros"]),
        currency=str(row["currency"]),
        description=str(row["description"]),
        metadata=dict(json.loads(row["metadata_json"])),
        created_at=str(row["created_at"]),
    )


class WorkJournal:
    """Durable work ledger with transactional outbox notifications, cursors and evidence."""

    def __init__(
        self,
        path: Path | str,
        *,
        artifact_store: ArtifactStore | None = None,
    ) -> None:
        self.db_path = resolve_db_path(path)
        apply_migrations(self.db_path, migrations=BASE_MIGRATIONS)
        self.artifacts = (
            artifact_store if artifact_store is not None else ArtifactStore(self.db_path)
        )

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        conn = open_database(self.db_path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    @contextmanager
    def _readonly(self) -> Iterator[sqlite3.Connection]:
        conn = open_database(self.db_path)
        try:
            yield conn
        finally:
            conn.close()

    def _emit_event_and_notification(
        self,
        conn: sqlite3.Connection,
        *,
        project_id: str,
        entity_type: str,
        entity_id: str,
        entity_version: int,
        event_type: str,
        payload: Mapping[str, Any],
        now: str,
        channel: str = "default",
    ) -> tuple[int, str]:
        event_id = f"evt_{uuid.uuid4().hex}"
        payload_json = json.dumps(dict(payload), sort_keys=True)
        cur = conn.execute(
            """
            INSERT INTO timeline_events (
                event_id, project_id, entity_type, entity_id,
                entity_version, event_type, payload_json, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                event_id,
                project_id,
                entity_type,
                entity_id,
                entity_version,
                event_type,
                payload_json,
                now,
            ),
        )
        event_seq = int(cur.lastrowid)
        notif_payload = {
            "event_id": event_id,
            "event_seq": event_seq,
            "project_id": project_id,
            "entity_type": entity_type,
            "entity_id": entity_id,
            "entity_version": entity_version,
            "event_type": event_type,
            "payload": dict(payload),
        }
        conn.execute(
            """
            INSERT INTO notifications (
                notification_id, event_seq, event_id, project_id,
                channel, payload_json, status, delivery_attempts,
                created_at, delivered_at, acknowledged_at
            )
            VALUES (?, ?, ?, ?, ?, ?, 'pending', 0, ?, NULL, NULL)
            """,
            (
                f"ntf_{uuid.uuid4().hex}",
                event_seq,
                event_id,
                project_id,
                channel,
                json.dumps(notif_payload, sort_keys=True),
                now,
            ),
        )
        return event_seq, event_id

    def _check_artifact_owner(
        self,
        conn: sqlite3.Connection,
        project_id: str,
        artifact_id: str,
    ) -> sqlite3.Row:
        row = conn.execute(
            "SELECT * FROM artifacts WHERE artifact_id = ?",
            (artifact_id,),
        ).fetchone()
        if row is None:
            raise KeyError(f"Unknown artifact: {artifact_id}")
        if str(row["project_id"]) != project_id:
            raise ArtifactAccessError(
                f"Project {project_id!r} cannot attach artifact {artifact_id!r}"
            )
        return row

    def create_action(
        self,
        project_id: str,
        kind: str,
        *,
        status: str = "queued",
        payload: Mapping[str, Any] | None = None,
        channel: str = "default",
    ) -> ActionRecord:
        action_id = f"act_{uuid.uuid4().hex}"
        now = format_ts()
        data = dict(payload) if payload is not None else {}
        with self._transaction() as conn:
            conn.execute(
                """
                INSERT INTO actions (
                    action_id, project_id, kind, status, version,
                    payload_json, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, 1, ?, ?, ?)
                """,
                (action_id, project_id, kind, status, json.dumps(data, sort_keys=True), now, now),
            )
            self._emit_event_and_notification(
                conn,
                project_id=project_id,
                entity_type="action",
                entity_id=action_id,
                entity_version=1,
                event_type="action.created",
                payload={"kind": kind, "status": status, "payload": data},
                now=now,
                channel=channel,
            )
        return ActionRecord(action_id, project_id, kind, status, 1, data, now, now)

    def transition_action(
        self,
        project_id: str,
        action_id: str,
        status: str,
        *,
        payload: Mapping[str, Any] | None = None,
        expected_version: int | None = None,
        channel: str = "default",
    ) -> ActionRecord:
        now = format_ts()
        with self._transaction() as conn:
            row = conn.execute(
                "SELECT * FROM actions WHERE action_id = ? AND project_id = ?",
                (action_id, project_id),
            ).fetchone()
            if row is None:
                raise KeyError(f"Action {action_id!r} not found in project {project_id!r}")
            current_ver = int(row["version"])
            if expected_version is not None and current_ver != expected_version:
                raise VersionConflictError(
                    f"Action {action_id} version mismatch: expected {expected_version}, got {current_ver}"
                )
            next_ver = current_ver + 1
            merged = dict(json.loads(row["payload_json"]))
            if payload is not None:
                merged.update(payload)
            conn.execute(
                """
                UPDATE actions
                SET status = ?, version = ?, payload_json = ?, updated_at = ?
                WHERE action_id = ? AND project_id = ?
                """,
                (status, next_ver, json.dumps(merged, sort_keys=True), now, action_id, project_id),
            )
            self._emit_event_and_notification(
                conn,
                project_id=project_id,
                entity_type="action",
                entity_id=action_id,
                entity_version=next_ver,
                event_type="action.transitioned",
                payload={"status": status, "payload": merged},
                now=now,
                channel=channel,
            )
            return ActionRecord(
                action_id=action_id,
                project_id=project_id,
                kind=str(row["kind"]),
                status=status,
                version=next_ver,
                payload=merged,
                created_at=str(row["created_at"]),
                updated_at=now,
            )

    def get_action(self, project_id: str, action_id: str) -> ActionRecord:
        with self._readonly() as conn:
            row = conn.execute(
                "SELECT * FROM actions WHERE action_id = ? AND project_id = ?",
                (action_id, project_id),
            ).fetchone()
            if row is None:
                raise KeyError(f"Action {action_id!r} not found in project {project_id!r}")
            return _row_to_action(row)

    def create_task(
        self,
        project_id: str,
        action_id: str,
        title: str,
        *,
        status: str = "pending",
        payload: Mapping[str, Any] | None = None,
    ) -> TaskRecord:
        task_id = f"tsk_{uuid.uuid4().hex}"
        now = format_ts()
        data = dict(payload) if payload is not None else {}
        with self._transaction() as conn:
            conn.execute(
                """
                INSERT INTO tasks (
                    task_id, action_id, project_id, title, status,
                    version, payload_json, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, 1, ?, ?, ?)
                """,
                (
                    task_id,
                    action_id,
                    project_id,
                    title,
                    status,
                    json.dumps(data, sort_keys=True),
                    now,
                    now,
                ),
            )
            self._emit_event_and_notification(
                conn,
                project_id=project_id,
                entity_type="task",
                entity_id=task_id,
                entity_version=1,
                event_type="task.created",
                payload={"action_id": action_id, "title": title, "status": status},
                now=now,
            )
        return TaskRecord(task_id, action_id, project_id, title, status, 1, data, now, now)

    def start_attempt(
        self,
        project_id: str,
        task_id: str,
        worker_id: str,
        *,
        ttl_seconds: float = 60.0,
        now: datetime | None = None,
    ) -> AttemptRecord:
        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be positive")
        attempt_id = f"att_{uuid.uuid4().hex}"
        ts = utc_now() if now is None else now
        started_at = format_ts(ts)
        lease_expires_at = format_ts(ts + timedelta(seconds=ttl_seconds))
        with self._transaction() as conn:
            conn.execute(
                """
                INSERT INTO attempts (
                    attempt_id, task_id, project_id, worker_id, status,
                    version, lease_expires_at, started_at, finished_at, result_json
                )
                VALUES (?, ?, ?, ?, 'running', 1, ?, ?, NULL, '{}')
                """,
                (attempt_id, task_id, project_id, worker_id, lease_expires_at, started_at),
            )
            self._emit_event_and_notification(
                conn,
                project_id=project_id,
                entity_type="attempt",
                entity_id=attempt_id,
                entity_version=1,
                event_type="attempt.started",
                payload={
                    "task_id": task_id,
                    "worker_id": worker_id,
                    "lease_expires_at": lease_expires_at,
                },
                now=started_at,
            )
        return AttemptRecord(
            attempt_id=attempt_id,
            task_id=task_id,
            project_id=project_id,
            worker_id=worker_id,
            status="running",
            version=1,
            lease_expires_at=lease_expires_at,
            started_at=started_at,
            finished_at=None,
            result={},
        )

    def expire_stale_attempts(
        self,
        *,
        project_id: str | None = None,
        now: datetime | None = None,
    ) -> list[AttemptRecord]:
        ts = utc_now() if now is None else now
        now_str = format_ts(ts)
        expired: list[AttemptRecord] = []
        with self._transaction() as conn:
            if project_id is None:
                rows = conn.execute(
                    """
                    SELECT * FROM attempts
                    WHERE status = 'running' AND lease_expires_at <= ?
                    ORDER BY started_at ASC
                    """,
                    (now_str,),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM attempts
                    WHERE project_id = ? AND status = 'running' AND lease_expires_at <= ?
                    ORDER BY started_at ASC
                    """,
                    (project_id, now_str),
                ).fetchall()
            for row in rows:
                next_ver = int(row["version"]) + 1
                att_id = str(row["attempt_id"])
                pid = str(row["project_id"])
                conn.execute(
                    """
                    UPDATE attempts
                    SET status = 'expired', version = ?, finished_at = ?
                    WHERE attempt_id = ?
                    """,
                    (next_ver, now_str, att_id),
                )
                self._emit_event_and_notification(
                    conn,
                    project_id=pid,
                    entity_type="attempt",
                    entity_id=att_id,
                    entity_version=next_ver,
                    event_type="attempt.expired",
                    payload={"task_id": str(row["task_id"]), "worker_id": str(row["worker_id"])},
                    now=now_str,
                )
                expired.append(
                    AttemptRecord(
                        attempt_id=att_id,
                        task_id=str(row["task_id"]),
                        project_id=pid,
                        worker_id=str(row["worker_id"]),
                        status="expired",
                        version=next_ver,
                        lease_expires_at=str(row["lease_expires_at"]),
                        started_at=str(row["started_at"]),
                        finished_at=now_str,
                        result=dict(json.loads(row["result_json"])),
                    )
                )
        return expired

    def complete_attempt(
        self,
        project_id: str,
        attempt_id: str,
        *,
        status: str = "completed",
        result: Mapping[str, Any] | None = None,
        now: datetime | None = None,
    ) -> AttemptRecord:
        if status not in ("completed", "failed"):
            raise ValueError("Attempt completion status must be 'completed' or 'failed'")
        ts = utc_now() if now is None else now
        now_str = format_ts(ts)
        result_dict = dict(result) if result is not None else {}
        with self._transaction() as conn:
            row = conn.execute(
                "SELECT * FROM attempts WHERE attempt_id = ? AND project_id = ?",
                (attempt_id, project_id),
            ).fetchone()
            if row is None:
                raise KeyError(f"Attempt {attempt_id!r} not found in project {project_id!r}")
            if str(row["status"]) == "expired" or parse_ts(str(row["lease_expires_at"])) <= ts:
                raise AttemptExpiredError(f"Attempt {attempt_id} lease has expired")
            next_ver = int(row["version"]) + 1
            conn.execute(
                """
                UPDATE attempts
                SET status = ?, version = ?, finished_at = ?, result_json = ?
                WHERE attempt_id = ?
                """,
                (status, next_ver, now_str, json.dumps(result_dict, sort_keys=True), attempt_id),
            )
            self._emit_event_and_notification(
                conn,
                project_id=project_id,
                entity_type="attempt",
                entity_id=attempt_id,
                entity_version=next_ver,
                event_type=f"attempt.{status}",
                payload={"task_id": str(row["task_id"]), "result": result_dict},
                now=now_str,
            )
            return AttemptRecord(
                attempt_id=attempt_id,
                task_id=str(row["task_id"]),
                project_id=project_id,
                worker_id=str(row["worker_id"]),
                status=status,
                version=next_ver,
                lease_expires_at=str(row["lease_expires_at"]),
                started_at=str(row["started_at"]),
                finished_at=now_str,
                result=result_dict,
            )

    def record_candidate(
        self,
        project_id: str,
        *,
        action_id: str | None = None,
        task_id: str | None = None,
        attempt_id: str | None = None,
        status: str = "proposed",
        summary: str = "",
        artifact_id: str | None = None,
        payload: Mapping[str, Any] | None = None,
    ) -> CandidateRecord:
        candidate_id = f"cnd_{uuid.uuid4().hex}"
        now = format_ts()
        data = dict(payload) if payload is not None else {}
        with self._transaction() as conn:
            if artifact_id is not None:
                self._check_artifact_owner(conn, project_id, artifact_id)
            conn.execute(
                """
                INSERT INTO candidates (
                    candidate_id, project_id, action_id, task_id, attempt_id,
                    status, version, summary, artifact_id, payload_json,
                    created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?)
                """,
                (
                    candidate_id,
                    project_id,
                    action_id,
                    task_id,
                    attempt_id,
                    status,
                    summary,
                    artifact_id,
                    json.dumps(data, sort_keys=True),
                    now,
                    now,
                ),
            )
            self._emit_event_and_notification(
                conn,
                project_id=project_id,
                entity_type="candidate",
                entity_id=candidate_id,
                entity_version=1,
                event_type="candidate.recorded",
                payload={"status": status, "summary": summary, "artifact_id": artifact_id},
                now=now,
            )
        return CandidateRecord(
            candidate_id,
            project_id,
            action_id,
            task_id,
            attempt_id,
            status,
            1,
            summary,
            artifact_id,
            data,
            now,
            now,
        )

    def record_evidence(
        self,
        project_id: str,
        kind: str,
        *,
        action_id: str | None = None,
        task_id: str | None = None,
        candidate_id: str | None = None,
        artifact_id: str | None = None,
        inline_data: bytes | str | None = None,
        redact: bool = True,
        metadata: Mapping[str, Any] | None = None,
    ) -> EvidenceRecord:
        if (artifact_id is None) == (inline_data is None):
            raise ValueError("Provide exactly one of artifact_id or inline_data")
        evidence_id = f"evd_{uuid.uuid4().hex}"
        now = format_ts()
        meta_dict = dict(metadata) if metadata is not None else {}
        inline_bytes: bytes | None = None

        with self._transaction() as conn:
            if artifact_id is not None:
                art_row = self._check_artifact_owner(conn, project_id, artifact_id)
                expected_digest = str(art_row["digest"])
            else:
                raw = (
                    inline_data.encode("utf-8")
                    if isinstance(inline_data, str)
                    else bytes(inline_data or b"")
                )
                inline_bytes = redact_bytes(raw)[0] if redact else raw
                expected_digest = hashlib.sha256(inline_bytes).hexdigest()

            conn.execute(
                """
                INSERT INTO evidence (
                    evidence_id, project_id, action_id, task_id, candidate_id,
                    kind, artifact_id, expected_digest, inline_payload,
                    version, metadata_json, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
                """,
                (
                    evidence_id,
                    project_id,
                    action_id,
                    task_id,
                    candidate_id,
                    kind,
                    artifact_id,
                    expected_digest,
                    inline_bytes,
                    json.dumps(meta_dict, sort_keys=True),
                    now,
                ),
            )
            self._emit_event_and_notification(
                conn,
                project_id=project_id,
                entity_type="evidence",
                entity_id=evidence_id,
                entity_version=1,
                event_type="evidence.recorded",
                payload={
                    "kind": kind,
                    "artifact_id": artifact_id,
                    "expected_digest": expected_digest,
                },
                now=now,
            )
        return EvidenceRecord(
            evidence_id,
            project_id,
            action_id,
            task_id,
            candidate_id,
            kind,
            artifact_id,
            expected_digest,
            1,
            meta_dict,
            now,
        )

    def verify_evidence(
        self,
        project_id: str,
        evidence_id: str | None = None,
    ) -> list[EvidenceVerification]:
        with self._readonly() as conn:
            if evidence_id is not None:
                rows = conn.execute(
                    "SELECT * FROM evidence WHERE project_id = ? AND evidence_id = ?",
                    (project_id, evidence_id),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM evidence
                    WHERE project_id = ?
                    ORDER BY created_at ASC, evidence_id ASC
                    """,
                    (project_id,),
                ).fetchall()

        results: list[EvidenceVerification] = []
        for row in rows:
            ev_id = str(row["evidence_id"])
            expected = str(row["expected_digest"])
            art_id = None if row["artifact_id"] is None else str(row["artifact_id"])
            if art_id is not None:
                art_check = self.artifacts.verify(project_id, art_id)
                if not art_check.ok:
                    results.append(
                        EvidenceVerification(
                            evidence_id=ev_id,
                            project_id=project_id,
                            ok=False,
                            status=art_check.status,
                            expected_digest=expected,
                            actual_digest=art_check.actual_digest,
                            detail=art_check.detail,
                        )
                    )
                elif art_check.actual_digest != expected:
                    results.append(
                        EvidenceVerification(
                            evidence_id=ev_id,
                            project_id=project_id,
                            ok=False,
                            status="corrupted",
                            expected_digest=expected,
                            actual_digest=art_check.actual_digest,
                            detail="Artifact digest does not match evidence expected_digest",
                        )
                    )
                else:
                    results.append(
                        EvidenceVerification(
                            evidence_id=ev_id,
                            project_id=project_id,
                            ok=True,
                            status="ok",
                            expected_digest=expected,
                            actual_digest=art_check.actual_digest,
                            detail="ok",
                        )
                    )
            else:
                inline_blob = row["inline_payload"]
                if inline_blob is None:
                    results.append(
                        EvidenceVerification(
                            evidence_id=ev_id,
                            project_id=project_id,
                            ok=False,
                            status="missing",
                            expected_digest=expected,
                            actual_digest=None,
                            detail="Inline evidence payload is missing",
                        )
                    )
                else:
                    actual = hashlib.sha256(bytes(inline_blob)).hexdigest()
                    ok = actual == expected
                    results.append(
                        EvidenceVerification(
                            evidence_id=ev_id,
                            project_id=project_id,
                            ok=ok,
                            status="ok" if ok else "corrupted",
                            expected_digest=expected,
                            actual_digest=actual,
                            detail="ok" if ok else "Inline evidence digest mismatch",
                        )
                    )
        return results

    def record_decision(
        self,
        project_id: str,
        outcome: str,
        *,
        action_id: str | None = None,
        candidate_id: str | None = None,
        rationale: str = "",
        actor: str = "owner",
        metadata: Mapping[str, Any] | None = None,
    ) -> DecisionRecord:
        decision_id = f"dec_{uuid.uuid4().hex}"
        now = format_ts()
        meta_dict = dict(metadata) if metadata is not None else {}
        with self._transaction() as conn:
            conn.execute(
                """
                INSERT INTO decisions (
                    decision_id, project_id, action_id, candidate_id,
                    outcome, rationale, actor, version, metadata_json, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
                """,
                (
                    decision_id,
                    project_id,
                    action_id,
                    candidate_id,
                    outcome,
                    rationale,
                    actor,
                    json.dumps(meta_dict, sort_keys=True),
                    now,
                ),
            )
            self._emit_event_and_notification(
                conn,
                project_id=project_id,
                entity_type="decision",
                entity_id=decision_id,
                entity_version=1,
                event_type="decision.recorded",
                payload={"outcome": outcome, "actor": actor, "candidate_id": candidate_id},
                now=now,
            )
        return DecisionRecord(
            decision_id,
            project_id,
            action_id,
            candidate_id,
            outcome,
            rationale,
            actor,
            1,
            meta_dict,
            now,
        )

    def create_checkpoint(
        self,
        project_id: str,
        label: str,
        state: Mapping[str, Any],
        *,
        action_id: str | None = None,
    ) -> CheckpointRecord:
        checkpoint_id = f"chk_{uuid.uuid4().hex}"
        now = format_ts()
        state_dict = dict(state)
        with self._transaction() as conn:
            conn.execute(
                """
                INSERT INTO checkpoints (
                    checkpoint_id, project_id, action_id, label,
                    state_json, version, created_at
                )
                VALUES (?, ?, ?, ?, ?, 1, ?)
                """,
                (
                    checkpoint_id,
                    project_id,
                    action_id,
                    label,
                    json.dumps(state_dict, sort_keys=True),
                    now,
                ),
            )
            self._emit_event_and_notification(
                conn,
                project_id=project_id,
                entity_type="checkpoint",
                entity_id=checkpoint_id,
                entity_version=1,
                event_type="checkpoint.created",
                payload={"label": label, "action_id": action_id},
                now=now,
            )
        return CheckpointRecord(checkpoint_id, project_id, action_id, label, state_dict, 1, now)

    def pending_notifications(
        self,
        *,
        project_id: str | None = None,
        channel: str | None = None,
    ) -> list[NotificationRecord]:
        clauses = ["status IN ('pending', 'delivered')"]
        params: list[Any] = []
        if project_id is not None:
            clauses.append("project_id = ?")
            params.append(project_id)
        if channel is not None:
            clauses.append("channel = ?")
            params.append(channel)
        where_sql = " AND ".join(clauses)
        with self._readonly() as conn:
            rows = conn.execute(
                f"SELECT * FROM notifications WHERE {where_sql} ORDER BY event_seq ASC",
                params,
            ).fetchall()
            return [_row_to_notification(r) for r in rows]

    def deliver_pending(
        self,
        handler: Callable[[NotificationRecord], Any],
        *,
        project_id: str | None = None,
        channel: str | None = None,
        auto_ack: bool = True,
    ) -> list[NotificationRecord]:
        pending = self.pending_notifications(project_id=project_id, channel=channel)
        delivered: list[NotificationRecord] = []
        for item in pending:
            now = format_ts()
            with self._transaction() as conn:
                conn.execute(
                    """
                    UPDATE notifications
                    SET delivery_attempts = delivery_attempts + 1,
                        status = 'delivered',
                        delivered_at = ?
                    WHERE notification_id = ? AND status != 'acknowledged'
                    """,
                    (now, item.notification_id),
                )
                updated_row = conn.execute(
                    "SELECT * FROM notifications WHERE notification_id = ?",
                    (item.notification_id,),
                ).fetchone()
                updated = _row_to_notification(updated_row)
            handler(updated)
            if auto_ack:
                updated = self.ack_notification(updated.notification_id)
            delivered.append(updated)
        return delivered

    def ack_notification(self, notification_id: str) -> NotificationRecord:
        now = format_ts()
        with self._transaction() as conn:
            conn.execute(
                """
                UPDATE notifications
                SET status = 'acknowledged', acknowledged_at = ?
                WHERE notification_id = ?
                """,
                (now, notification_id),
            )
            row = conn.execute(
                "SELECT * FROM notifications WHERE notification_id = ?",
                (notification_id,),
            ).fetchone()
            if row is None:
                raise KeyError(f"Unknown notification: {notification_id}")
            return _row_to_notification(row)

    def get_cursor(self, client_id: str, *, project_id: str = "*") -> ClientCursor:
        with self._readonly() as conn:
            row = conn.execute(
                """
                SELECT * FROM client_cursors
                WHERE client_id = ? AND project_id = ?
                """,
                (client_id, project_id),
            ).fetchone()
            if row is None:
                return ClientCursor(
                    client_id=client_id,
                    project_id=project_id,
                    last_seq=0,
                    last_event_id=None,
                    updated_at="",
                )
            return ClientCursor(
                client_id=str(row["client_id"]),
                project_id=str(row["project_id"]),
                last_seq=int(row["last_seq"]),
                last_event_id=None if row["last_event_id"] is None else str(row["last_event_id"]),
                updated_at=str(row["updated_at"]),
            )

    def advance_cursor(
        self,
        client_id: str,
        last_seq: int,
        *,
        project_id: str = "*",
        last_event_id: str | None = None,
    ) -> ClientCursor:
        now = format_ts()
        with self._transaction() as conn:
            conn.execute(
                """
                INSERT INTO client_cursors (
                    client_id, project_id, last_seq, last_event_id, updated_at
                )
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(client_id, project_id) DO UPDATE SET
                    last_seq = MAX(client_cursors.last_seq, excluded.last_seq),
                    last_event_id = CASE
                        WHEN excluded.last_seq >= client_cursors.last_seq
                        THEN excluded.last_event_id
                        ELSE client_cursors.last_event_id
                    END,
                    updated_at = excluded.updated_at
                """,
                (client_id, project_id, last_seq, last_event_id, now),
            )
            row = conn.execute(
                "SELECT * FROM client_cursors WHERE client_id = ? AND project_id = ?",
                (client_id, project_id),
            ).fetchone()
            return ClientCursor(
                client_id=str(row["client_id"]),
                project_id=str(row["project_id"]),
                last_seq=int(row["last_seq"]),
                last_event_id=None if row["last_event_id"] is None else str(row["last_event_id"]),
                updated_at=str(row["updated_at"]),
            )

    def read_since_cursor(
        self,
        client_id: str,
        *,
        project_id: str = "*",
        limit: int = 100,
    ) -> list[TimelineEvent]:
        cursor = self.get_cursor(client_id, project_id=project_id)
        with self._readonly() as conn:
            if project_id == "*":
                rows = conn.execute(
                    """
                    SELECT * FROM timeline_events
                    WHERE seq > ?
                    ORDER BY seq ASC
                    LIMIT ?
                    """,
                    (cursor.last_seq, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM timeline_events
                    WHERE project_id = ? AND seq > ?
                    ORDER BY seq ASC
                    LIMIT ?
                    """,
                    (project_id, cursor.last_seq, limit),
                ).fetchall()
            return [_row_to_event(r) for r in rows]

    def rebuild_timeline(self, project_id: str | None = None) -> list[TimelineEvent]:
        with self._readonly() as conn:
            if project_id is None:
                rows = conn.execute(
                    "SELECT * FROM timeline_events ORDER BY seq ASC"
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM timeline_events
                    WHERE project_id = ?
                    ORDER BY seq ASC
                    """,
                    (project_id,),
                ).fetchall()
            return [_row_to_event(r) for r in rows]

    def record_financial_entry(
        self,
        project_id: str,
        *,
        category: str,
        amount_micros: int,
        currency: str = "USD",
        action_id: str | None = None,
        attempt_id: str | None = None,
        description: str = "",
        metadata: Mapping[str, Any] | None = None,
    ) -> FinancialEntry:
        entry_id = f"fin_{uuid.uuid4().hex}"
        now = format_ts()
        meta_dict = dict(metadata) if metadata is not None else {}
        with self._transaction() as conn:
            conn.execute(
                """
                INSERT INTO financial_ledger (
                    entry_id, project_id, action_id, attempt_id, category,
                    amount_micros, currency, description, metadata_json, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    entry_id,
                    project_id,
                    action_id,
                    attempt_id,
                    category,
                    int(amount_micros),
                    currency,
                    description,
                    json.dumps(meta_dict, sort_keys=True),
                    now,
                ),
            )
            self._emit_event_and_notification(
                conn,
                project_id=project_id,
                entity_type="financial",
                entity_id=entry_id,
                entity_version=1,
                event_type="financial.recorded",
                payload={
                    "category": category,
                    "amount_micros": int(amount_micros),
                    "currency": currency,
                },
                now=now,
            )
        return FinancialEntry(
            entry_id,
            project_id,
            action_id,
            attempt_id,
            category,
            int(amount_micros),
            currency,
            description,
            meta_dict,
            now,
        )

    def list_financial_entries(self, project_id: str | None = None) -> list[FinancialEntry]:
        with self._readonly() as conn:
            if project_id is None:
                rows = conn.execute(
                    "SELECT * FROM financial_ledger ORDER BY created_at ASC, entry_id ASC"
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM financial_ledger
                    WHERE project_id = ?
                    ORDER BY created_at ASC, entry_id ASC
                    """,
                    (project_id,),
                ).fetchall()
            return [_row_to_financial(r) for r in rows]

    def apply_retention(
        self,
        project_id: str,
        *,
        older_than: str | datetime,
    ) -> RetentionReport:
        cutoff = format_ts(older_than) if isinstance(older_than, datetime) else older_than
        pruned_artifacts = self.artifacts.prune(project_id, older_than=cutoff)
        with self._transaction() as conn:
            cur = conn.execute(
                """
                DELETE FROM notifications
                WHERE project_id = ? AND status = 'acknowledged' AND created_at < ?
                """,
                (project_id, cutoff),
            )
            pruned_notifs = int(cur.rowcount)
            fin_row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM financial_ledger WHERE project_id = ?",
                (project_id,),
            ).fetchone()
            preserved_fin = int(fin_row["cnt"])
        return RetentionReport(
            project_id=project_id,
            pruned_notifications=pruned_notifs,
            pruned_artifacts=tuple(pruned_artifacts),
            preserved_financial_entries=preserved_fin,
        )

    def export_project(self, project_id: str, dest_dir: Path | str) -> ExportReport:
        out_dir = Path(dest_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        tables_by_project = (
            "projects",
            "project_revisions",
            "project_roots",
            "project_repositories",
            "artifacts",
            "actions",
            "tasks",
            "attempts",
            "candidates",
            "evidence",
            "decisions",
            "checkpoints",
            "timeline_events",
            "notifications",
            "client_cursors",
            "financial_ledger",
            "snapshots",
        )
        bundle_tables: dict[str, list[dict[str, Any]]] = {}
        with self._readonly() as conn:
            for table in tables_by_project:
                rows = conn.execute(
                    f"SELECT * FROM {table} WHERE project_id = ?",
                    (project_id,),
                ).fetchall()
                serialized: list[dict[str, Any]] = []
                for row in rows:
                    item: dict[str, Any] = {}
                    for key in row.keys():
                        val = row[key]
                        if isinstance(val, bytes):
                            item[key] = {"__bytes_hex__": val.hex()}
                        else:
                            item[key] = val
                    serialized.append(item)
                bundle_tables[table] = serialized

        exported_blobs = self.artifacts.export_blobs(project_id, out_dir / "blobs")
        payload = {
            "format_version": 1,
            "project_id": project_id,
            "exported_at": format_ts(),
            "tables": bundle_tables,
            "blobs": sorted(exported_blobs),
        }
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        digest = hashlib.sha256(canonical).hexdigest()
        envelope = {"bundle_digest": digest, "bundle": payload}
        (out_dir / "export.json").write_text(
            json.dumps(envelope, indent=2, sort_keys=True),
            encoding="utf-8",
        )
        return ExportReport(
            project_id=project_id,
            export_dir=out_dir,
            bundle_digest=digest,
            exported_blobs=tuple(sorted(exported_blobs)),
            financial_entries=len(bundle_tables["financial_ledger"]),
        )

    @classmethod
    def restore_project(
        cls,
        export_dir: Path | str,
        target_db_path: Path | str,
        *,
        target_blob_dir: Path | str | None = None,
    ) -> RestoreReport:
        src_dir = Path(export_dir)
        export_file = src_dir / "export.json"
        if not export_file.exists():
            raise RestoreError(f"Missing export.json in {src_dir}")
        envelope = json.loads(export_file.read_text(encoding="utf-8"))
        bundle = envelope["bundle"]
        canonical = json.dumps(bundle, sort_keys=True, separators=(",", ":")).encode("utf-8")
        actual_digest = hashlib.sha256(canonical).hexdigest()
        if actual_digest != envelope["bundle_digest"]:
            raise RestoreError("Export bundle digest mismatch")

        if resolve_db_path(target_db_path).exists():
            raise RestoreError("Restore only into a fresh database")
        store = ArtifactStore(target_db_path, blob_dir=target_blob_dir)
        journal = cls(target_db_path, artifact_store=store)
        restored_blobs = store.restore_blobs(src_dir / "blobs")

        if sorted(restored_blobs) != sorted(bundle["blobs"]):
            raise RestoreError("Backup blob inventory mismatch")
        insert_order = (
            "projects",
            "project_revisions",
            "project_roots",
            "project_repositories",
            "artifacts",
            "actions",
            "tasks",
            "attempts",
            "candidates",
            "evidence",
            "decisions",
            "checkpoints",
            "timeline_events",
            "notifications",
            "client_cursors",
            "financial_ledger",
            "snapshots",
        )
        tables = bundle["tables"]
        with journal._transaction() as conn:
            for table in insert_order:
                for row_dict in tables.get(table, []):
                    columns = list(row_dict.keys())
                    allowed = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
                    if set(columns) != allowed or row_dict.get("project_id") != bundle["project_id"]:
                        raise RestoreError("Invalid columns or cross-project record")
                    values: list[Any] = []
                    for col in columns:
                        val = row_dict[col]
                        if isinstance(val, dict) and "__bytes_hex__" in val:
                            values.append(bytes.fromhex(val["__bytes_hex__"]))
                        else:
                            values.append(val)
                    placeholders = ", ".join("?" for _ in columns)
                    col_sql = ", ".join(columns)
                    conn.execute(
                        f"INSERT INTO {table} ({col_sql}) VALUES ({placeholders})",
                        values,
                    )
        return RestoreReport(
            project_id=str(bundle["project_id"]),
            restored_events=len(tables.get("timeline_events", [])),
            restored_blobs=tuple(sorted(restored_blobs)),
            restored_financial_entries=len(tables.get("financial_ledger", [])),
        )
