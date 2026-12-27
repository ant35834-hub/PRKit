from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
from pathlib import Path
import sqlite3
from typing import Callable, Iterable, Sequence


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def format_ts(dt: datetime | None = None) -> str:
    value = utc_now() if dt is None else dt.astimezone(timezone.utc)
    return value.strftime("%Y-%m-%dT%H:%M:%S.%f+00:00")


def parse_ts(raw: str) -> datetime:
    parsed = datetime.fromisoformat(raw)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def resolve_db_path(path: Path | str) -> Path:
    candidate = Path(path)
    if candidate.exists() and candidate.is_dir():
        return candidate / "prkit.db"
    return candidate


class MigrationError(RuntimeError):
    """Raised when applying a schema migration fails and is rolled back."""


@dataclass(frozen=True)
class Migration:
    version: int
    name: str
    statements: tuple[str, ...] = ()
    apply_fn: Callable[[sqlite3.Connection], None] | None = None
    checksum: str = ""

    def __post_init__(self) -> None:
        if self.version <= 0:
            raise ValueError("Migration version must be a positive integer")
        if not self.name.strip():
            raise ValueError("Migration name must be non-empty")
        if not self.checksum:
            hasher = hashlib.sha256()
            hasher.update(f"{self.version}:{self.name}\n".encode("utf-8"))
            for stmt in self.statements:
                hasher.update(stmt.strip().encode("utf-8"))
                hasher.update(b"\n;\n")
            if self.apply_fn is not None:
                hasher.update(
                    f"fn:{self.apply_fn.__module__}.{self.apply_fn.__qualname__}".encode("utf-8")
                )
            object.__setattr__(self, "checksum", hasher.hexdigest())


BASE_MIGRATIONS: tuple[Migration, ...] = (
    Migration(
        version=1,
        name="001_projects_identity",
        statements=(
            """
            CREATE TABLE IF NOT EXISTS projects (
                project_id TEXT PRIMARY KEY,
                slug TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'active',
                current_revision INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS project_revisions (
                project_id TEXT NOT NULL REFERENCES projects(project_id) ON DELETE RESTRICT,
                revision INTEGER NOT NULL,
                original_wording TEXT NOT NULL,
                features_json TEXT NOT NULL,
                constraints_json TEXT NOT NULL,
                suggestions_json TEXT NOT NULL,
                examples_json TEXT NOT NULL,
                exclusions_json TEXT NOT NULL,
                source TEXT NOT NULL,
                stopping_point TEXT NOT NULL,
                summary TEXT NOT NULL DEFAULT '',
                metadata_json TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL,
                PRIMARY KEY (project_id, revision)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS project_roots (
                root_id TEXT PRIMARY KEY,
                project_id TEXT NOT NULL REFERENCES projects(project_id) ON DELETE RESTRICT,
                root_path TEXT NOT NULL,
                label TEXT NOT NULL DEFAULT '',
                approved INTEGER NOT NULL DEFAULT 1,
                bound_at TEXT NOT NULL,
                unbound_at TEXT
            )
            """,
            """
            CREATE UNIQUE INDEX IF NOT EXISTS idx_project_roots_active
            ON project_roots(project_id, root_path)
            WHERE unbound_at IS NULL
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_project_roots_path
            ON project_roots(root_path)
            WHERE unbound_at IS NULL
            """,
            """
            CREATE TABLE IF NOT EXISTS project_repositories (
                binding_id TEXT PRIMARY KEY,
                project_id TEXT NOT NULL REFERENCES projects(project_id) ON DELETE RESTRICT,
                repo_id TEXT NOT NULL,
                display_name TEXT NOT NULL DEFAULT '',
                remote_url TEXT NOT NULL DEFAULT '',
                bound_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                unbound_at TEXT
            )
            """,
            """
            CREATE UNIQUE INDEX IF NOT EXISTS idx_project_repos_active
            ON project_repositories(project_id, repo_id)
            WHERE unbound_at IS NULL
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_project_repos_repo_id
            ON project_repositories(repo_id)
            WHERE unbound_at IS NULL
            """,
        ),
    ),
    Migration(
        version=2,
        name="002_work_journal_and_artifacts",
        statements=(
            """
            CREATE TABLE IF NOT EXISTS artifacts (
                artifact_id TEXT PRIMARY KEY,
                project_id TEXT NOT NULL REFERENCES projects(project_id) ON DELETE RESTRICT,
                digest TEXT NOT NULL,
                raw_digest TEXT NOT NULL,
                size_bytes INTEGER NOT NULL,
                content_type TEXT NOT NULL,
                kind TEXT NOT NULL,
                redacted INTEGER NOT NULL DEFAULT 1,
                redaction_count INTEGER NOT NULL DEFAULT 0,
                metadata_json TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL,
                deleted_at TEXT
            )
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_artifacts_project_digest
            ON artifacts(project_id, digest)
            """,
            """
            CREATE TABLE IF NOT EXISTS actions (
                action_id TEXT PRIMARY KEY,
                project_id TEXT NOT NULL REFERENCES projects(project_id) ON DELETE RESTRICT,
                kind TEXT NOT NULL,
                status TEXT NOT NULL,
                version INTEGER NOT NULL DEFAULT 1,
                payload_json TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS tasks (
                task_id TEXT PRIMARY KEY,
                action_id TEXT NOT NULL REFERENCES actions(action_id) ON DELETE RESTRICT,
                project_id TEXT NOT NULL REFERENCES projects(project_id) ON DELETE RESTRICT,
                title TEXT NOT NULL,
                status TEXT NOT NULL,
                version INTEGER NOT NULL DEFAULT 1,
                payload_json TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS attempts (
                attempt_id TEXT PRIMARY KEY,
                task_id TEXT NOT NULL REFERENCES tasks(task_id) ON DELETE RESTRICT,
                project_id TEXT NOT NULL REFERENCES projects(project_id) ON DELETE RESTRICT,
                worker_id TEXT NOT NULL,
                status TEXT NOT NULL,
                version INTEGER NOT NULL DEFAULT 1,
                lease_expires_at TEXT NOT NULL,
                started_at TEXT NOT NULL,
                finished_at TEXT,
                result_json TEXT NOT NULL DEFAULT '{}'
            )
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_attempts_status_expiry
            ON attempts(status, lease_expires_at)
            """,
            """
            CREATE TABLE IF NOT EXISTS candidates (
                candidate_id TEXT PRIMARY KEY,
                project_id TEXT NOT NULL REFERENCES projects(project_id) ON DELETE RESTRICT,
                action_id TEXT REFERENCES actions(action_id) ON DELETE RESTRICT,
                task_id TEXT REFERENCES tasks(task_id) ON DELETE RESTRICT,
                attempt_id TEXT REFERENCES attempts(attempt_id) ON DELETE RESTRICT,
                status TEXT NOT NULL,
                version INTEGER NOT NULL DEFAULT 1,
                summary TEXT NOT NULL DEFAULT '',
                artifact_id TEXT REFERENCES artifacts(artifact_id) ON DELETE RESTRICT,
                payload_json TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS evidence (
                evidence_id TEXT PRIMARY KEY,
                project_id TEXT NOT NULL REFERENCES projects(project_id) ON DELETE RESTRICT,
                action_id TEXT REFERENCES actions(action_id) ON DELETE RESTRICT,
                task_id TEXT REFERENCES tasks(task_id) ON DELETE RESTRICT,
                candidate_id TEXT REFERENCES candidates(candidate_id) ON DELETE RESTRICT,
                kind TEXT NOT NULL,
                artifact_id TEXT REFERENCES artifacts(artifact_id) ON DELETE RESTRICT,
                expected_digest TEXT NOT NULL,
                inline_payload BLOB,
                version INTEGER NOT NULL DEFAULT 1,
                metadata_json TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS decisions (
                decision_id TEXT PRIMARY KEY,
                project_id TEXT NOT NULL REFERENCES projects(project_id) ON DELETE RESTRICT,
                action_id TEXT REFERENCES actions(action_id) ON DELETE RESTRICT,
                candidate_id TEXT REFERENCES candidates(candidate_id) ON DELETE RESTRICT,
                outcome TEXT NOT NULL,
                rationale TEXT NOT NULL DEFAULT '',
                actor TEXT NOT NULL DEFAULT 'owner',
                version INTEGER NOT NULL DEFAULT 1,
                metadata_json TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS checkpoints (
                checkpoint_id TEXT PRIMARY KEY,
                project_id TEXT NOT NULL REFERENCES projects(project_id) ON DELETE RESTRICT,
                action_id TEXT REFERENCES actions(action_id) ON DELETE RESTRICT,
                label TEXT NOT NULL,
                state_json TEXT NOT NULL,
                version INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS timeline_events (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                event_id TEXT NOT NULL UNIQUE,
                project_id TEXT NOT NULL REFERENCES projects(project_id) ON DELETE RESTRICT,
                entity_type TEXT NOT NULL,
                entity_id TEXT NOT NULL,
                entity_version INTEGER NOT NULL,
                event_type TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_timeline_project_seq
            ON timeline_events(project_id, seq)
            """,
            """
            CREATE TABLE IF NOT EXISTS notifications (
                notification_id TEXT PRIMARY KEY,
                event_seq INTEGER NOT NULL REFERENCES timeline_events(seq) ON DELETE RESTRICT,
                event_id TEXT NOT NULL UNIQUE,
                project_id TEXT NOT NULL REFERENCES projects(project_id) ON DELETE RESTRICT,
                channel TEXT NOT NULL DEFAULT 'default',
                payload_json TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                delivery_attempts INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                delivered_at TEXT,
                acknowledged_at TEXT
            )
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_notifications_status
            ON notifications(status, event_seq)
            """,
            """
            CREATE TABLE IF NOT EXISTS client_cursors (
                client_id TEXT NOT NULL,
                project_id TEXT NOT NULL DEFAULT '*',
                last_seq INTEGER NOT NULL DEFAULT 0,
                last_event_id TEXT,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (client_id, project_id)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS financial_ledger (
                entry_id TEXT PRIMARY KEY,
                project_id TEXT NOT NULL REFERENCES projects(project_id) ON DELETE RESTRICT,
                action_id TEXT,
                attempt_id TEXT,
                category TEXT NOT NULL,
                amount_micros INTEGER NOT NULL,
                currency TEXT NOT NULL DEFAULT 'USD',
                description TEXT NOT NULL DEFAULT '',
                metadata_json TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL
            )
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_financial_project
            ON financial_ledger(project_id, created_at)
            """,
        ),
    ),
    Migration(
        version=3,
        name="003_input_snapshots",
        statements=(
            """
            CREATE TABLE IF NOT EXISTS snapshots (
                snapshot_id TEXT PRIMARY KEY,
                project_id TEXT NOT NULL REFERENCES projects(project_id) ON DELETE RESTRICT,
                source_kind TEXT NOT NULL,
                root_path TEXT,
                manifest_digest TEXT NOT NULL,
                manifest_json TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_snapshots_project
            ON snapshots(project_id, created_at)
            """,
        ),
    ),
)


def open_database(path: Path | str) -> sqlite3.Connection:
    db_path = resolve_db_path(path)
    if str(db_path) != ":memory:":
        db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), isolation_level=None, timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    if str(db_path) != ":memory:":
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = FULL")
    return conn


def ensure_migration_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS prkit_schema_migrations (
            version INTEGER PRIMARY KEY,
            name TEXT NOT NULL,
            checksum TEXT NOT NULL,
            applied_at TEXT NOT NULL
        )
        """
    )


def applied_migrations(conn: sqlite3.Connection) -> dict[int, tuple[str, str]]:
    ensure_migration_table(conn)
    rows = conn.execute(
        "SELECT version, name, checksum FROM prkit_schema_migrations ORDER BY version ASC"
    ).fetchall()
    return {int(row["version"]): (str(row["name"]), str(row["checksum"])) for row in rows}


def current_schema_version(path: Path | str) -> int:
    conn = open_database(path)
    try:
        applied = applied_migrations(conn)
        return max(applied.keys(), default=0)
    finally:
        conn.close()


def apply_migrations(
    conn_or_path: sqlite3.Connection | Path | str,
    migrations: Sequence[Migration] | Iterable[Migration] = BASE_MIGRATIONS,
) -> list[int]:
    owns_conn = not isinstance(conn_or_path, sqlite3.Connection)
    conn = open_database(conn_or_path) if owns_conn else conn_or_path
    try:
        ensure_migration_table(conn)
        existing = applied_migrations(conn)
        ordered = sorted(migrations, key=lambda m: m.version)
        seen_versions: set[int] = set()
        for migration in ordered:
            if migration.version in seen_versions:
                raise MigrationError(f"Duplicate migration version: {migration.version}")
            seen_versions.add(migration.version)

        newly_applied: list[int] = []
        for migration in ordered:
            if migration.version in existing:
                recorded_name, recorded_checksum = existing[migration.version]
                if recorded_checksum != migration.checksum:
                    raise MigrationError(
                        f"Checksum mismatch for migration {migration.version} "
                        f"({recorded_name}): expected {recorded_checksum}, got {migration.checksum}"
                    )
                continue

            conn.execute("BEGIN IMMEDIATE")
            try:
                for stmt in migration.statements:
                    stripped = stmt.strip()
                    if stripped:
                        conn.execute(stripped)
                if migration.apply_fn is not None:
                    migration.apply_fn(conn)
                conn.execute(
                    """
                    INSERT INTO prkit_schema_migrations (version, name, checksum, applied_at)
                    VALUES (?, ?, ?, ?)
                    """,
                    (migration.version, migration.name, migration.checksum, format_ts()),
                )
                conn.execute("COMMIT")
                newly_applied.append(migration.version)
            except Exception as exc:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise MigrationError(
                    f"Migration {migration.version} ({migration.name}) failed and was rolled back: {exc}"
                ) from exc
        return newly_applied
    finally:
        if owns_conn:
            conn.close()
