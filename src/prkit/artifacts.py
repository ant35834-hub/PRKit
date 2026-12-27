from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import tempfile
from typing import Any, BinaryIO, Iterator, Mapping
import uuid

from prkit.migrations import (
    BASE_MIGRATIONS,
    apply_migrations,
    format_ts,
    open_database,
    resolve_db_path,
)

REDACTED_TOKEN = "[REDACTED]"

_REDACTION_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
        ),
        REDACTED_TOKEN,
    ),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), REDACTED_TOKEN),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9_]{20,}\b"), REDACTED_TOKEN),
    (re.compile(r"\bsk-(?:live-|test-|proj-)?[A-Za-z0-9_-]{16,}\b"), REDACTED_TOKEN),
    (
        re.compile(r"(?i)(Authorization\s*:\s*Bearer\s+)[^\s\"']+"),
        r"\1" + REDACTED_TOKEN,
    ),
    (
        re.compile(
            r"(?i)(\b(?:api[_-]?key|secret[_-]?key|access[_-]?token|refresh[_-]?token|"
            r"client[_-]?secret|password|passwd|private[_-]?key|auth[_-]?token)"
            r"\s*[:=]\s*['\"]?)([^\s'\",;}{\n\r]+)"
        ),
        r"\1" + REDACTED_TOKEN,
    ),
)


class ArtifactError(Exception):
    """Base error for artifact storage operations."""


class ArtifactAccessError(ArtifactError, PermissionError):
    """Raised when a project attempts to access another project's artifact."""


class ArtifactNotFoundError(ArtifactError, FileNotFoundError):
    """Raised when an artifact record does not exist."""


class ArtifactIntegrityError(ArtifactError):
    """Raised when a stored artifact blob is missing or corrupted."""


@dataclass(frozen=True)
class ArtifactRecord:
    artifact_id: str
    project_id: str
    digest: str
    raw_digest: str
    size_bytes: int
    content_type: str
    kind: str
    redacted: bool
    redaction_count: int
    metadata: dict[str, Any]
    created_at: str
    deleted_at: str | None = None


@dataclass(frozen=True)
class IntegrityResult:
    artifact_id: str
    project_id: str
    ok: bool
    status: str
    expected_digest: str
    actual_digest: str | None
    detail: str


def redact_text(text: str) -> tuple[str, int]:
    total = 0
    current = text
    for pattern, replacement in _REDACTION_PATTERNS:
        current, count = pattern.subn(replacement, current)
        total += count
    return current, total


def redact_bytes(data: bytes) -> tuple[bytes, int]:
    try:
        decoded = data.decode("utf-8")
    except UnicodeDecodeError:
        return data, 0
    redacted_text, count = redact_text(decoded)
    if count == 0:
        return data, 0
    return redacted_text.encode("utf-8"), count


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _row_to_artifact(row: sqlite3.Row) -> ArtifactRecord:
    return ArtifactRecord(
        artifact_id=str(row["artifact_id"]),
        project_id=str(row["project_id"]),
        digest=str(row["digest"]),
        raw_digest=str(row["raw_digest"]),
        size_bytes=int(row["size_bytes"]),
        content_type=str(row["content_type"]),
        kind=str(row["kind"]),
        redacted=bool(row["redacted"]),
        redaction_count=int(row["redaction_count"]),
        metadata=dict(json.loads(row["metadata_json"])),
        created_at=str(row["created_at"]),
        deleted_at=None if row["deleted_at"] is None else str(row["deleted_at"]),
    )


class ArtifactStore:
    """Content-addressed, redacted, project-scoped artifact store."""

    def __init__(self, path: Path | str, blob_dir: Path | str | None = None) -> None:
        self.db_path = resolve_db_path(path)
        if blob_dir is None:
            self.blob_dir = self.db_path.parent / "blobs"
        else:
            self.blob_dir = Path(blob_dir)
        self.blob_dir.mkdir(parents=True, exist_ok=True)
        apply_migrations(self.db_path, migrations=BASE_MIGRATIONS)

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

    def blob_path(self, digest: str) -> Path:
        if len(digest) != 64 or any(ch not in "0123456789abcdef" for ch in digest):
            raise ValueError(f"Invalid SHA-256 digest: {digest!r}")
        return self.blob_dir / digest[:2] / digest[2:4] / digest

    def _write_blob_atomic(self, digest: str, data: bytes) -> Path:
        target = self.blob_path(digest)
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            return target
        fd, tmp_name = tempfile.mkstemp(prefix=".tmp_", dir=str(target.parent))
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, target)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise
        return target

    def put(
        self,
        project_id: str,
        data: bytes | str,
        *,
        content_type: str = "application/octet-stream",
        kind: str = "attachment",
        redact: bool = True,
        metadata: Mapping[str, Any] | None = None,
    ) -> ArtifactRecord:
        raw_bytes = data.encode("utf-8") if isinstance(data, str) else bytes(data)
        raw_digest = _sha256_bytes(raw_bytes)
        if redact:
            stored_bytes, redaction_count = redact_bytes(raw_bytes)
        else:
            stored_bytes, redaction_count = raw_bytes, 0
        digest = _sha256_bytes(stored_bytes)
        self._write_blob_atomic(digest, stored_bytes)

        artifact_id = f"art_{uuid.uuid4().hex}"
        now = format_ts()
        meta_dict = dict(metadata) if metadata is not None else {}

        with self._transaction() as conn:
            conn.execute(
                """
                INSERT INTO artifacts (
                    artifact_id, project_id, digest, raw_digest, size_bytes,
                    content_type, kind, redacted, redaction_count,
                    metadata_json, created_at, deleted_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)
                """,
                (
                    artifact_id,
                    project_id,
                    digest,
                    raw_digest,
                    len(stored_bytes),
                    content_type,
                    kind,
                    1 if redact else 0,
                    redaction_count,
                    json.dumps(meta_dict, sort_keys=True),
                    now,
                ),
            )
        return ArtifactRecord(
            artifact_id=artifact_id,
            project_id=project_id,
            digest=digest,
            raw_digest=raw_digest,
            size_bytes=len(stored_bytes),
            content_type=content_type,
            kind=kind,
            redacted=redact,
            redaction_count=redaction_count,
            metadata=meta_dict,
            created_at=now,
            deleted_at=None,
        )

    def put_stream(
        self,
        project_id: str,
        stream: BinaryIO,
        *,
        content_type: str = "application/octet-stream",
        kind: str = "attachment",
        redact: bool = True,
        metadata: Mapping[str, Any] | None = None,
    ) -> ArtifactRecord:
        chunks: list[bytes] = []
        while True:
            chunk = stream.read(65536)
            if not chunk:
                break
            chunks.append(chunk)
        return self.put(
            project_id,
            b"".join(chunks),
            content_type=content_type,
            kind=kind,
            redact=redact,
            metadata=metadata,
        )

    def get_record(self, project_id: str, artifact_id: str) -> ArtifactRecord:
        with self._readonly() as conn:
            row = conn.execute(
                "SELECT * FROM artifacts WHERE artifact_id = ?",
                (artifact_id,),
            ).fetchone()
            if row is None:
                raise ArtifactNotFoundError(f"Artifact not found: {artifact_id}")
            record = _row_to_artifact(row)
            if record.project_id != project_id:
                raise ArtifactAccessError(
                    f"Project {project_id!r} cannot access artifact {artifact_id!r}"
                )
            return record

    def verify(self, project_id: str, artifact_id: str) -> IntegrityResult:
        record = self.get_record(project_id, artifact_id)
        if record.deleted_at is not None:
            return IntegrityResult(
                artifact_id=artifact_id,
                project_id=project_id,
                ok=False,
                status="deleted",
                expected_digest=record.digest,
                actual_digest=None,
                detail="Artifact was removed by retention policy",
            )
        path = self.blob_path(record.digest)
        if not path.exists():
            return IntegrityResult(
                artifact_id=artifact_id,
                project_id=project_id,
                ok=False,
                status="missing",
                expected_digest=record.digest,
                actual_digest=None,
                detail=f"Blob missing on disk at {path}",
            )
        actual = _sha256_bytes(path.read_bytes())
        if actual != record.digest:
            return IntegrityResult(
                artifact_id=artifact_id,
                project_id=project_id,
                ok=False,
                status="corrupted",
                expected_digest=record.digest,
                actual_digest=actual,
                detail=f"Digest mismatch: expected {record.digest}, got {actual}",
            )
        return IntegrityResult(
            artifact_id=artifact_id,
            project_id=project_id,
            ok=True,
            status="ok",
            expected_digest=record.digest,
            actual_digest=actual,
            detail="ok",
        )

    def get(
        self,
        project_id: str,
        artifact_id: str,
        *,
        verify: bool = True,
    ) -> tuple[ArtifactRecord, bytes]:
        record = self.get_record(project_id, artifact_id)
        if record.deleted_at is not None:
            raise ArtifactIntegrityError(f"Artifact {artifact_id} has been pruned")
        path = self.blob_path(record.digest)
        if not path.exists():
            raise ArtifactIntegrityError(
                f"Blob missing for artifact {artifact_id} (digest {record.digest})"
            )
        data = path.read_bytes()
        if verify:
            actual = _sha256_bytes(data)
            if actual != record.digest:
                raise ArtifactIntegrityError(
                    f"Blob corrupted for artifact {artifact_id}: "
                    f"expected {record.digest}, got {actual}"
                )
        return record, data

    def get_by_digest(
        self,
        project_id: str,
        digest: str,
        *,
        verify: bool = True,
    ) -> bytes:
        with self._readonly() as conn:
            row = conn.execute(
                """
                SELECT * FROM artifacts
                WHERE project_id = ? AND digest = ? AND deleted_at IS NULL
                LIMIT 1
                """,
                (project_id, digest),
            ).fetchone()
            if row is None:
                raise ArtifactAccessError(
                    f"Project {project_id!r} has no authorized artifact with digest {digest}"
                )
            record = _row_to_artifact(row)
        _, data = self.get(project_id, record.artifact_id, verify=verify)
        return data

    def list_artifacts(
        self,
        project_id: str,
        *,
        include_deleted: bool = False,
    ) -> list[ArtifactRecord]:
        with self._readonly() as conn:
            if include_deleted:
                rows = conn.execute(
                    """
                    SELECT * FROM artifacts
                    WHERE project_id = ?
                    ORDER BY created_at ASC, artifact_id ASC
                    """,
                    (project_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM artifacts
                    WHERE project_id = ? AND deleted_at IS NULL
                    ORDER BY created_at ASC, artifact_id ASC
                    """,
                    (project_id,),
                ).fetchall()
            return [_row_to_artifact(row) for row in rows]

    def prune(
        self,
        project_id: str,
        *,
        older_than: str,
    ) -> list[str]:
        now = format_ts()
        pruned_ids: list[str] = []
        candidate_digests: set[str] = set()
        with self._transaction() as conn:
            rows = conn.execute(
                """
                SELECT artifact_id, digest FROM artifacts
                WHERE project_id = ? AND deleted_at IS NULL AND created_at < ?
                """,
                (project_id, older_than),
            ).fetchall()
            for row in rows:
                pruned_ids.append(str(row["artifact_id"]))
                candidate_digests.add(str(row["digest"]))
            if pruned_ids:
                conn.executemany(
                    "UPDATE artifacts SET deleted_at = ? WHERE artifact_id = ?",
                    [(now, aid) for aid in pruned_ids],
                )
            unreferenced: list[str] = []
            for digest in candidate_digests:
                ref_row = conn.execute(
                    """
                    SELECT COUNT(*) AS cnt FROM artifacts
                    WHERE digest = ? AND deleted_at IS NULL
                    """,
                    (digest,),
                ).fetchone()
                if int(ref_row["cnt"]) == 0:
                    unreferenced.append(digest)
        for digest in unreferenced:
            path = self.blob_path(digest)
            if path.exists():
                try:
                    path.unlink()
                except OSError:
                    pass
        return pruned_ids

    def export_blobs(self, project_id: str, dest_blob_dir: Path) -> list[str]:
        dest_blob_dir.mkdir(parents=True, exist_ok=True)
        exported: list[str] = []
        records = self.list_artifacts(project_id, include_deleted=False)
        seen: set[str] = set()
        for record in records:
            if record.digest in seen:
                continue
            src = self.blob_path(record.digest)
            if not src.exists():
                continue
            target = dest_blob_dir / record.digest[:2] / record.digest[2:4] / record.digest
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, target)
            seen.add(record.digest)
            exported.append(record.digest)
        return exported

    def restore_blobs(self, src_blob_dir: Path) -> list[str]:
        restored: list[str] = []
        if not src_blob_dir.exists():
            return restored
        for path in src_blob_dir.rglob("*"):
            if not path.is_file():
                continue
            digest = path.name
            if len(digest) != 64:
                continue
            data = path.read_bytes()
            actual = _sha256_bytes(data)
            if actual != digest:
                raise ArtifactIntegrityError(
                    f"Corrupted blob in backup for digest {digest}: actual {actual}"
                )
            self._write_blob_atomic(digest, data)
            restored.append(digest)
        return restored
