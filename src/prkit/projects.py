from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import json
import os
from pathlib import Path
import sqlite3
from typing import Any, Iterator, Mapping, Sequence
import uuid

from prkit.migrations import (
    BASE_MIGRATIONS,
    Migration,
    apply_migrations,
    format_ts,
    open_database,
    resolve_db_path,
)


class ProjectNotFoundError(KeyError):
    """Raised when a requested project ID does not exist."""


@dataclass(frozen=True)
class RootBinding:
    root_id: str
    project_id: str
    root_path: str
    label: str
    approved: bool
    bound_at: str
    unbound_at: str | None = None


@dataclass(frozen=True)
class RepositoryBinding:
    binding_id: str
    project_id: str
    repo_id: str
    display_name: str
    remote_url: str
    bound_at: str
    updated_at: str
    unbound_at: str | None = None


@dataclass(frozen=True)
class ProjectRevision:
    project_id: str
    revision: int
    original_wording: str
    features: tuple[str, ...]
    constraints: tuple[str, ...]
    suggestions: tuple[str, ...]
    examples: tuple[str, ...]
    exclusions: tuple[str, ...]
    source: str
    stopping_point: str
    summary: str
    metadata: dict[str, Any]
    created_at: str

    @property
    def request(self) -> str:
        return self.original_wording


@dataclass(frozen=True)
class ProjectRecord:
    project_id: str
    slug: str
    status: str
    current_revision: int
    latest: ProjectRevision
    roots: tuple[RootBinding, ...]
    repositories: tuple[RepositoryBinding, ...]
    created_at: str
    updated_at: str


def _normalize_root_path(root: Path | str) -> str:
    raw = os.path.expanduser(str(root))
    resolved = Path(os.path.abspath(raw))
    try:
        resolved = resolved.resolve(strict=False)
    except OSError:
        pass
    return str(resolved)


def _to_str_tuple(items: Sequence[str] | None) -> tuple[str, ...]:
    if not items:
        return ()
    return tuple(str(item) for item in items)


def _row_to_revision(row: sqlite3.Row) -> ProjectRevision:
    return ProjectRevision(
        project_id=str(row["project_id"]),
        revision=int(row["revision"]),
        original_wording=str(row["original_wording"]),
        features=tuple(json.loads(row["features_json"])),
        constraints=tuple(json.loads(row["constraints_json"])),
        suggestions=tuple(json.loads(row["suggestions_json"])),
        examples=tuple(json.loads(row["examples_json"])),
        exclusions=tuple(json.loads(row["exclusions_json"])),
        source=str(row["source"]),
        stopping_point=str(row["stopping_point"]),
        summary=str(row["summary"]),
        metadata=dict(json.loads(row["metadata_json"])),
        created_at=str(row["created_at"]),
    )


def _row_to_root(row: sqlite3.Row) -> RootBinding:
    return RootBinding(
        root_id=str(row["root_id"]),
        project_id=str(row["project_id"]),
        root_path=str(row["root_path"]),
        label=str(row["label"]),
        approved=bool(row["approved"]),
        bound_at=str(row["bound_at"]),
        unbound_at=None if row["unbound_at"] is None else str(row["unbound_at"]),
    )


def _row_to_repo(row: sqlite3.Row) -> RepositoryBinding:
    return RepositoryBinding(
        binding_id=str(row["binding_id"]),
        project_id=str(row["project_id"]),
        repo_id=str(row["repo_id"]),
        display_name=str(row["display_name"]),
        remote_url=str(row["remote_url"]),
        bound_at=str(row["bound_at"]),
        updated_at=str(row["updated_at"]),
        unbound_at=None if row["unbound_at"] is None else str(row["unbound_at"]),
    )


class Projects:
    """Durable project identity, structured specification and revision store."""

    def __init__(
        self,
        path: Path,
        *,
        migrations: Sequence[Migration] = BASE_MIGRATIONS,
    ) -> None:
        self.path = Path(path)
        self.db_path = resolve_db_path(self.path)
        apply_migrations(self.db_path, migrations=migrations)

    def __enter__(self) -> Projects:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()

    def close(self) -> None:
        return None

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

    def create(
        self,
        request: str,
        *,
        features: Sequence[str] = (),
        constraints: Sequence[str] = (),
        suggestions: Sequence[str] = (),
        examples: Sequence[str] = (),
        exclusions: Sequence[str] = (),
        source: str = "user",
        stopping_point: str = "implement",
        summary: str = "",
        slug: str = "",
        roots: Sequence[Path | str | Mapping[str, Any]] = (),
        repositories: Sequence[str | Mapping[str, Any]] = (),
        metadata: Mapping[str, Any] | None = None,
    ) -> str:
        if not isinstance(request, str) or not request.strip():
            raise ValueError("Project request must be a non-empty string")
        if not source.strip():
            raise ValueError("Project source must be non-empty")
        if not stopping_point.strip():
            raise ValueError("Project stopping_point must be non-empty")

        project_id = f"prj_{uuid.uuid4().hex}"
        now = format_ts()
        meta_dict = dict(metadata) if metadata is not None else {}

        with self._transaction() as conn:
            conn.execute(
                """
                INSERT INTO projects (
                    project_id, slug, status, current_revision, created_at, updated_at
                )
                VALUES (?, ?, 'active', 1, ?, ?)
                """,
                (project_id, slug, now, now),
            )
            conn.execute(
                """
                INSERT INTO project_revisions (
                    project_id, revision, original_wording,
                    features_json, constraints_json, suggestions_json,
                    examples_json, exclusions_json,
                    source, stopping_point, summary, metadata_json, created_at
                )
                VALUES (?, 1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    project_id,
                    request,
                    json.dumps(list(_to_str_tuple(features))),
                    json.dumps(list(_to_str_tuple(constraints))),
                    json.dumps(list(_to_str_tuple(suggestions))),
                    json.dumps(list(_to_str_tuple(examples))),
                    json.dumps(list(_to_str_tuple(exclusions))),
                    source,
                    stopping_point,
                    summary,
                    json.dumps(meta_dict, sort_keys=True),
                    now,
                ),
            )
            for root_item in roots:
                if isinstance(root_item, Mapping):
                    root_path = _normalize_root_path(root_item["path"])
                    label = str(root_item.get("label", ""))
                    approved = bool(root_item.get("approved", True))
                else:
                    root_path = _normalize_root_path(root_item)
                    label = ""
                    approved = True
                conn.execute(
                    """
                    INSERT INTO project_roots (
                        root_id, project_id, root_path, label, approved, bound_at, unbound_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, NULL)
                    """,
                    (
                        f"root_{uuid.uuid4().hex}",
                        project_id,
                        root_path,
                        label,
                        1 if approved else 0,
                        now,
                    ),
                )
            for repo_item in repositories:
                if isinstance(repo_item, Mapping):
                    repo_id = str(repo_item["repo_id"]).strip()
                    display_name = str(repo_item.get("display_name", ""))
                    remote_url = str(repo_item.get("remote_url", ""))
                else:
                    repo_id = str(repo_item).strip()
                    display_name = ""
                    remote_url = ""
                if not repo_id:
                    raise ValueError("Repository ID must be non-empty")
                conn.execute(
                    """
                    INSERT INTO project_repositories (
                        binding_id, project_id, repo_id, display_name,
                        remote_url, bound_at, updated_at, unbound_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, NULL)
                    """,
                    (
                        f"repo_{uuid.uuid4().hex}",
                        project_id,
                        repo_id,
                        display_name,
                        remote_url,
                        now,
                        now,
                    ),
                )
        return project_id

    def history(self, project: str) -> list[ProjectRevision]:
        with self._readonly() as conn:
            exists = conn.execute(
                "SELECT 1 FROM projects WHERE project_id = ?",
                (project,),
            ).fetchone()
            if exists is None:
                raise ProjectNotFoundError(f"Unknown project: {project}")
            rows = conn.execute(
                """
                SELECT * FROM project_revisions
                WHERE project_id = ?
                ORDER BY revision ASC
                """,
                (project,),
            ).fetchall()
            return [_row_to_revision(row) for row in rows]

    def revise(
        self,
        project: str,
        request: str,
        *,
        features: Sequence[str] | None = None,
        constraints: Sequence[str] | None = None,
        suggestions: Sequence[str] | None = None,
        examples: Sequence[str] | None = None,
        exclusions: Sequence[str] | None = None,
        source: str | None = None,
        stopping_point: str | None = None,
        summary: str = "",
        metadata: Mapping[str, Any] | None = None,
    ) -> ProjectRevision:
        if not isinstance(request, str) or not request.strip():
            raise ValueError("Revised request must be a non-empty string")

        now = format_ts()
        with self._transaction() as conn:
            proj_row = conn.execute(
                "SELECT current_revision FROM projects WHERE project_id = ?",
                (project,),
            ).fetchone()
            if proj_row is None:
                raise ProjectNotFoundError(f"Unknown project: {project}")
            prev_rev_num = int(proj_row["current_revision"])
            prev_row = conn.execute(
                """
                SELECT * FROM project_revisions
                WHERE project_id = ? AND revision = ?
                """,
                (project, prev_rev_num),
            ).fetchone()
            if prev_row is None:
                raise ProjectNotFoundError(f"Missing revision {prev_rev_num} for {project}")
            prev = _row_to_revision(prev_row)

            next_rev = prev_rev_num + 1
            new_features = prev.features if features is None else _to_str_tuple(features)
            new_constraints = prev.constraints if constraints is None else _to_str_tuple(constraints)
            new_suggestions = prev.suggestions if suggestions is None else _to_str_tuple(suggestions)
            new_examples = prev.examples if examples is None else _to_str_tuple(examples)
            new_exclusions = prev.exclusions if exclusions is None else _to_str_tuple(exclusions)
            new_source = prev.source if source is None else source
            new_stopping = prev.stopping_point if stopping_point is None else stopping_point
            new_meta = dict(prev.metadata) if metadata is None else dict(metadata)

            conn.execute(
                """
                INSERT INTO project_revisions (
                    project_id, revision, original_wording,
                    features_json, constraints_json, suggestions_json,
                    examples_json, exclusions_json,
                    source, stopping_point, summary, metadata_json, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    project,
                    next_rev,
                    request,
                    json.dumps(list(new_features)),
                    json.dumps(list(new_constraints)),
                    json.dumps(list(new_suggestions)),
                    json.dumps(list(new_examples)),
                    json.dumps(list(new_exclusions)),
                    new_source,
                    new_stopping,
                    summary,
                    json.dumps(new_meta, sort_keys=True),
                    now,
                ),
            )
            conn.execute(
                """
                UPDATE projects
                SET current_revision = ?, updated_at = ?
                WHERE project_id = ?
                """,
                (next_rev, now, project),
            )
            return ProjectRevision(
                project_id=project,
                revision=next_rev,
                original_wording=request,
                features=new_features,
                constraints=new_constraints,
                suggestions=new_suggestions,
                examples=new_examples,
                exclusions=new_exclusions,
                source=new_source,
                stopping_point=new_stopping,
                summary=summary,
                metadata=new_meta,
                created_at=now,
            )

    def get(self, project: str) -> ProjectRecord:
        with self._readonly() as conn:
            return self._load_project(conn, project)

    def _load_project(self, conn: sqlite3.Connection, project: str) -> ProjectRecord:
        row = conn.execute(
            "SELECT * FROM projects WHERE project_id = ?",
            (project,),
        ).fetchone()
        if row is None:
            raise ProjectNotFoundError(f"Unknown project: {project}")
        rev_row = conn.execute(
            """
            SELECT * FROM project_revisions
            WHERE project_id = ? AND revision = ?
            """,
            (project, int(row["current_revision"])),
        ).fetchone()
        root_rows = conn.execute(
            """
            SELECT * FROM project_roots
            WHERE project_id = ? AND unbound_at IS NULL
            ORDER BY bound_at ASC, root_id ASC
            """,
            (project,),
        ).fetchall()
        repo_rows = conn.execute(
            """
            SELECT * FROM project_repositories
            WHERE project_id = ? AND unbound_at IS NULL
            ORDER BY bound_at ASC, binding_id ASC
            """,
            (project,),
        ).fetchall()
        return ProjectRecord(
            project_id=str(row["project_id"]),
            slug=str(row["slug"]),
            status=str(row["status"]),
            current_revision=int(row["current_revision"]),
            latest=_row_to_revision(rev_row),
            roots=tuple(_row_to_root(r) for r in root_rows),
            repositories=tuple(_row_to_repo(r) for r in repo_rows),
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
        )

    def list_projects(self) -> list[ProjectRecord]:
        with self._readonly() as conn:
            rows = conn.execute(
                "SELECT project_id FROM projects ORDER BY created_at ASC, project_id ASC"
            ).fetchall()
            return [self._load_project(conn, str(r["project_id"])) for r in rows]

    def bind_root(
        self,
        project: str,
        root: Path | str,
        *,
        label: str = "",
        approved: bool = True,
    ) -> RootBinding:
        norm = _normalize_root_path(root)
        now = format_ts()
        root_id = f"root_{uuid.uuid4().hex}"
        with self._transaction() as conn:
            exists = conn.execute(
                "SELECT 1 FROM projects WHERE project_id = ?",
                (project,),
            ).fetchone()
            if exists is None:
                raise ProjectNotFoundError(f"Unknown project: {project}")
            conn.execute(
                """
                INSERT INTO project_roots (
                    root_id, project_id, root_path, label, approved, bound_at, unbound_at
                )
                VALUES (?, ?, ?, ?, ?, ?, NULL)
                """,
                (root_id, project, norm, label, 1 if approved else 0, now),
            )
            conn.execute(
                "UPDATE projects SET updated_at = ? WHERE project_id = ?",
                (now, project),
            )
        return RootBinding(
            root_id=root_id,
            project_id=project,
            root_path=norm,
            label=label,
            approved=approved,
            bound_at=now,
            unbound_at=None,
        )

    def unbind_root(self, project: str, root: Path | str) -> bool:
        norm = _normalize_root_path(root)
        now = format_ts()
        with self._transaction() as conn:
            cur = conn.execute(
                """
                UPDATE project_roots
                SET unbound_at = ?
                WHERE project_id = ? AND root_path = ? AND unbound_at IS NULL
                """,
                (now, project, norm),
            )
            if cur.rowcount > 0:
                conn.execute(
                    "UPDATE projects SET updated_at = ? WHERE project_id = ?",
                    (now, project),
                )
                return True
            return False

    def bind_repository(
        self,
        project: str,
        repo_id: str,
        *,
        display_name: str = "",
        remote_url: str = "",
    ) -> RepositoryBinding:
        clean_id = repo_id.strip()
        if not clean_id:
            raise ValueError("repo_id must be non-empty")
        now = format_ts()
        binding_id = f"repo_{uuid.uuid4().hex}"
        with self._transaction() as conn:
            exists = conn.execute(
                "SELECT 1 FROM projects WHERE project_id = ?",
                (project,),
            ).fetchone()
            if exists is None:
                raise ProjectNotFoundError(f"Unknown project: {project}")
            conn.execute(
                """
                INSERT INTO project_repositories (
                    binding_id, project_id, repo_id, display_name,
                    remote_url, bound_at, updated_at, unbound_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, NULL)
                """,
                (binding_id, project, clean_id, display_name, remote_url, now, now),
            )
            conn.execute(
                "UPDATE projects SET updated_at = ? WHERE project_id = ?",
                (now, project),
            )
        return RepositoryBinding(
            binding_id=binding_id,
            project_id=project,
            repo_id=clean_id,
            display_name=display_name,
            remote_url=remote_url,
            bound_at=now,
            updated_at=now,
            unbound_at=None,
        )

    def rename_repository(
        self,
        project: str,
        repo_id: str,
        *,
        display_name: str,
        remote_url: str | None = None,
    ) -> RepositoryBinding:
        now = format_ts()
        with self._transaction() as conn:
            row = conn.execute(
                """
                SELECT * FROM project_repositories
                WHERE project_id = ? AND repo_id = ? AND unbound_at IS NULL
                """,
                (project, repo_id),
            ).fetchone()
            if row is None:
                raise KeyError(f"Repository {repo_id!r} is not bound to project {project!r}")
            next_url = str(row["remote_url"]) if remote_url is None else remote_url
            conn.execute(
                """
                UPDATE project_repositories
                SET display_name = ?, remote_url = ?, updated_at = ?
                WHERE binding_id = ?
                """,
                (display_name, next_url, now, str(row["binding_id"])),
            )
            conn.execute(
                "UPDATE projects SET updated_at = ? WHERE project_id = ?",
                (now, project),
            )
            updated = conn.execute(
                "SELECT * FROM project_repositories WHERE binding_id = ?",
                (str(row["binding_id"]),),
            ).fetchone()
            return _row_to_repo(updated)

    def find_by_root(self, root: Path | str) -> list[ProjectRecord]:
        norm = _normalize_root_path(root)
        with self._readonly() as conn:
            rows = conn.execute(
                """
                SELECT DISTINCT project_id FROM project_roots
                WHERE root_path = ? AND unbound_at IS NULL
                ORDER BY project_id ASC
                """,
                (norm,),
            ).fetchall()
            return [self._load_project(conn, str(r["project_id"])) for r in rows]

    def find_by_repository(self, repo_id: str) -> list[ProjectRecord]:
        with self._readonly() as conn:
            rows = conn.execute(
                """
                SELECT DISTINCT project_id FROM project_repositories
                WHERE repo_id = ? AND unbound_at IS NULL
                ORDER BY project_id ASC
                """,
                (repo_id,),
            ).fetchall()
            return [self._load_project(conn, str(r["project_id"])) for r in rows]
