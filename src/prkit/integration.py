from __future__ import annotations

import json
import shutil
import sqlite3
import tempfile
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from prkit.scheduler import canonical_json, immediate_tx, open_db, sha256_hex


class IntegrationError(Exception):
    """Base exception for patch integration and promotion errors."""


class HumanEditConflictError(IntegrationError):
    """Raised when promoting would overwrite local human edits."""


class StaleBaseError(IntegrationError):
    """Raised when a patch or integration run targets an outdated base version."""


class StaleInputError(IntegrationError):
    """Raised when required input versions have changed since patch creation."""


class OwnershipError(IntegrationError):
    """Raised when a patch modifies files outside its owner's authority."""


class MissingEvidenceError(IntegrationError):
    """Raised when required verification evidence is missing or stale."""


@dataclass(frozen=True)
class FileEdit:
    path: str
    op: str  # "write", "delete", "replace_lines"
    content: str | None = None
    start_line: int | None = None  # 1-indexed inclusive
    end_line: int | None = None  # 1-indexed inclusive
    expected_old: str | None = None

    def __post_init__(self) -> None:
        if self.op not in ("write", "delete", "replace_lines"):
            raise ValueError(f"Unsupported edit op {self.op!r}")
        if self.op == "replace_lines":
            if self.start_line is None or self.end_line is None:
                raise ValueError("replace_lines requires start_line and end_line")
            if self.start_line < 1 or self.end_line < self.start_line:
                raise ValueError("Invalid line range for replace_lines")
        if self.op == "write" and self.content is None:
            raise ValueError("write requires content")

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "op": self.op,
            "content": self.content,
            "start_line": self.start_line,
            "end_line": self.end_line,
            "expected_old": self.expected_old,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> FileEdit:
        return cls(
            path=str(data["path"]),
            op=str(data["op"]),
            content=data.get("content"),
            start_line=data.get("start_line"),
            end_line=data.get("end_line"),
            expected_old=data.get("expected_old"),
        )


@dataclass(frozen=True)
class IntegrationResult:
    run_id: str
    target: str
    base_version: str
    status: str  # "passed", "failed", "conflict", "rejected"
    patch_ids: list[str]
    merged_hash: str | None
    merged_files: dict[str, str]
    isolated_dir: str | None
    conflicts: list[dict[str, Any]] = field(default_factory=list)
    failure_reason: str | None = None
    test_result: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class PromotionResult:
    promoted: bool
    target: str
    run_id: str
    new_base_version: str | None
    reason: str
    preserved_patches: list[str] = field(default_factory=list)


def hash_files(files: dict[str, str]) -> str:
    return sha256_hex(canonical_json(files))


def ensure_integration_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS integration_targets (
            target TEXT PRIMARY KEY,
            current_base_version TEXT NOT NULL,
            lock_holder TEXT,
            lock_token TEXT,
            lock_expires_at REAL,
            updated_at REAL NOT NULL
        );

        CREATE TABLE IF NOT EXISTS integration_bases (
            target TEXT NOT NULL,
            base_version TEXT NOT NULL,
            files_json TEXT NOT NULL,
            content_hash TEXT NOT NULL,
            created_at REAL NOT NULL,
            PRIMARY KEY (target, base_version)
        );

        CREATE TABLE IF NOT EXISTS integration_ownership (
            target TEXT NOT NULL,
            path_prefix TEXT NOT NULL,
            owner TEXT NOT NULL,
            PRIMARY KEY (target, path_prefix)
        );

        CREATE TABLE IF NOT EXISTS integration_inputs (
            target TEXT NOT NULL,
            input_key TEXT NOT NULL,
            version TEXT NOT NULL,
            updated_at REAL NOT NULL,
            PRIMARY KEY (target, input_key)
        );

        CREATE TABLE IF NOT EXISTS integration_human_edits (
            target TEXT NOT NULL,
            file_path TEXT NOT NULL,
            content_hash TEXT NOT NULL,
            author TEXT NOT NULL,
            recorded_at REAL NOT NULL,
            PRIMARY KEY (target, file_path)
        );

        CREATE TABLE IF NOT EXISTS integration_patches (
            patch_id TEXT PRIMARY KEY,
            target TEXT NOT NULL,
            owner TEXT NOT NULL,
            base_version TEXT NOT NULL,
            status TEXT NOT NULL CHECK (
                status IN ('private', 'integrated', 'promoted', 'failed_combo', 'conflicted', 'preserved_loser', 'superseded')
            ),
            edits_json TEXT NOT NULL,
            input_versions_json TEXT NOT NULL,
            evidence_json TEXT NOT NULL,
            parent_patch_id TEXT,
            patch_hash TEXT NOT NULL,
            notes TEXT NOT NULL,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL
        );

        CREATE TABLE IF NOT EXISTS integration_runs (
            run_id TEXT PRIMARY KEY,
            target TEXT NOT NULL,
            combination_key TEXT NOT NULL,
            base_version TEXT NOT NULL,
            patch_ids_json TEXT NOT NULL,
            merged_files_json TEXT NOT NULL,
            merged_hash TEXT,
            status TEXT NOT NULL CHECK (status IN ('passed', 'failed', 'conflict', 'rejected', 'promoted')),
            is_isolated INTEGER NOT NULL DEFAULT 0,
            isolated_dir TEXT,
            test_result_json TEXT NOT NULL,
            failure_reason TEXT,
            created_at REAL NOT NULL,
            promoted_at REAL
        );

        CREATE TABLE IF NOT EXISTS integration_conflicts (
            conflict_id TEXT PRIMARY KEY,
            target TEXT NOT NULL,
            file_path TEXT NOT NULL,
            patch_a_id TEXT NOT NULL,
            patch_b_id TEXT NOT NULL,
            assigned_owner TEXT NOT NULL,
            proposal_a_json TEXT NOT NULL,
            proposal_b_json TEXT NOT NULL,
            reason TEXT NOT NULL,
            status TEXT NOT NULL CHECK (status IN ('open', 'resolved')),
            resolution_patch_id TEXT,
            created_at REAL NOT NULL,
            resolved_at REAL
        );
        """
    )


def _edits_overlap(a: FileEdit, b: FileEdit) -> str | None:
    if a.path != b.path:
        return None
    if a.op == "write" or b.op == "write" or a.op == "delete" or b.op == "delete":
        if a.op == b.op and a.content == b.content:
            return None
        return f"conflicting_{a.op}_vs_{b.op}"
    assert a.start_line is not None and a.end_line is not None
    assert b.start_line is not None and b.end_line is not None
    if max(a.start_line, b.start_line) <= min(a.end_line, b.end_line):
        if a.start_line == b.start_line and a.end_line == b.end_line and a.content == b.content:
            return None
        return f"overlapping_lines_{a.start_line}-{a.end_line}_vs_{b.start_line}-{b.end_line}"
    return None


def _apply_file_edits(base_files: dict[str, str], edits: list[FileEdit]) -> dict[str, str]:
    merged = dict(base_files)
    by_path: dict[str, list[FileEdit]] = {}
    for e in edits:
        by_path.setdefault(e.path, []).append(e)

    for path, path_edits in by_path.items():
        writes = [e for e in path_edits if e.op == "write"]
        deletes = [e for e in path_edits if e.op == "delete"]
        replaces = [e for e in path_edits if e.op == "replace_lines"]
        if deletes and not writes:
            merged.pop(path, None)
            continue
        if writes:
            merged[path] = writes[-1].content or ""
        if replaces:
            original = merged.get(path, "")
            lines = original.splitlines(keepends=True)
            # Apply descending so earlier line indices remain valid.
            for rep in sorted(replaces, key=lambda x: (x.start_line or 0, x.end_line or 0), reverse=True):
                start_idx = (rep.start_line or 1) - 1
                end_idx = rep.end_line or (rep.start_line or 1)
                if start_idx > len(lines):
                    raise IntegrationError(
                        f"Edit line range {rep.start_line}-{rep.end_line} out of bounds for {path!r}"
                    )
                if rep.expected_old is not None:
                    actual_old = "".join(lines[start_idx:end_idx])
                    if actual_old != rep.expected_old:
                        raise IntegrationError(
                            f"Context mismatch on {path!r} lines {rep.start_line}-{rep.end_line}"
                        )
                new_text = rep.content or ""
                replacement_lines = new_text.splitlines(keepends=True)
                lines[start_idx:end_idx] = replacement_lines
            merged[path] = "".join(lines)
    return merged


class IntegrationManager:
    """Combines private patches on fresh bases, records tested combinations, and serializes promotions."""

    def __init__(
        self,
        db: str | Path | sqlite3.Connection,
        *,
        required_evidence: list[str] | None = None,
        isolate_root: str | Path | None = None,
        time_fn: Any | None = None,
    ) -> None:
        self.conn, self._owns_conn = open_db(db)
        self._required_evidence = list(required_evidence or [])
        self._isolate_root = Path(isolate_root) if isolate_root else None
        self._time_fn = time_fn or time.time
        ensure_integration_schema(self.conn)

    def close(self) -> None:
        if self._owns_conn:
            self.conn.close()

    def __enter__(self) -> IntegrationManager:
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()

    def _now(self) -> float:
        return float(self._time_fn())

    def init_target(self, target: str, base_version: str, files: dict[str, str]) -> str:
        digest = hash_files(files)
        now = self._now()
        with immediate_tx(self.conn):
            self.conn.execute(
                """
                INSERT INTO integration_bases (target, base_version, files_json, content_hash, created_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(target, base_version) DO UPDATE SET
                    files_json = excluded.files_json,
                    content_hash = excluded.content_hash
                """,
                (target, base_version, canonical_json(files), digest, now),
            )
            self.conn.execute(
                """
                INSERT INTO integration_targets (target, current_base_version, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(target) DO UPDATE SET current_base_version = excluded.current_base_version, updated_at = excluded.updated_at
                """,
                (target, base_version, now),
            )
        return digest

    def set_ownership(self, target: str, path_prefix: str, owner: str) -> None:
        with immediate_tx(self.conn):
            self.conn.execute(
                """
                INSERT INTO integration_ownership (target, path_prefix, owner)
                VALUES (?, ?, ?)
                ON CONFLICT(target, path_prefix) DO UPDATE SET owner = excluded.owner
                """,
                (target, path_prefix, owner),
            )

    def set_input_version(self, target: str, input_key: str, version: str) -> None:
        with immediate_tx(self.conn):
            self.conn.execute(
                """
                INSERT INTO integration_inputs (target, input_key, version, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(target, input_key) DO UPDATE SET version = excluded.version, updated_at = excluded.updated_at
                """,
                (target, input_key, version, self._now()),
            )

    def record_human_edit(self, target: str, file_path: str, content: str, *, author: str = "human") -> None:
        with immediate_tx(self.conn):
            self.conn.execute(
                """
                INSERT INTO integration_human_edits (target, file_path, content_hash, author, recorded_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(target, file_path) DO UPDATE SET
                    content_hash = excluded.content_hash,
                    author = excluded.author,
                    recorded_at = excluded.recorded_at
                """,
                (target, file_path, sha256_hex(content), author, self._now()),
            )

    def clear_human_edit(self, target: str, file_path: str) -> None:
        with immediate_tx(self.conn):
            self.conn.execute(
                "DELETE FROM integration_human_edits WHERE target = ? AND file_path = ?",
                (target, file_path),
            )

    def submit_patch(
        self,
        *,
        target: str,
        owner: str,
        base_version: str,
        edits: list[FileEdit],
        input_versions: dict[str, str] | None = None,
        evidence: dict[str, bool] | None = None,
        parent_patch_id: str | None = None,
        notes: str = "",
        patch_id: str | None = None,
    ) -> str:
        pid = patch_id or f"patch_{uuid.uuid4().hex[:12]}"
        edits_raw = [e.to_dict() for e in edits]
        p_hash = sha256_hex(canonical_json({"target": target, "base": base_version, "edits": edits_raw}))
        now = self._now()
        with immediate_tx(self.conn):
            self.conn.execute(
                """
                INSERT INTO integration_patches (
                    patch_id, target, owner, base_version, status, edits_json,
                    input_versions_json, evidence_json, parent_patch_id, patch_hash,
                    notes, created_at, updated_at
                ) VALUES (?, ?, ?, ?, 'private', ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    pid,
                    target,
                    owner,
                    base_version,
                    canonical_json(edits_raw),
                    canonical_json(input_versions or {}),
                    canonical_json(evidence or {}),
                    parent_patch_id,
                    p_hash,
                    notes,
                    now,
                    now,
                ),
            )
            if parent_patch_id:
                self.conn.execute(
                    "UPDATE integration_patches SET status = 'superseded', updated_at = ? "
                    "WHERE patch_id = ? AND status IN ('private', 'failed_combo')",
                    (now, parent_patch_id),
                )
        return pid

    def get_patch(self, patch_id: str) -> dict[str, Any]:
        row = self.conn.execute("SELECT * FROM integration_patches WHERE patch_id = ?", (patch_id,)).fetchone()
        if row is None:
            raise IntegrationError(f"Unknown patch {patch_id!r}")
        data = dict(row)
        data["edits"] = json.loads(data.pop("edits_json"))
        data["input_versions"] = json.loads(data.pop("input_versions_json"))
        data["evidence"] = json.loads(data.pop("evidence_json"))
        return data

    def get_base(self, target: str, base_version: str | None = None) -> tuple[str, dict[str, str]]:
        if base_version is None:
            trow = self.conn.execute(
                "SELECT current_base_version FROM integration_targets WHERE target = ?",
                (target,),
            ).fetchone()
            if trow is None:
                raise IntegrationError(f"Unknown target {target!r}")
            base_version = str(trow["current_base_version"])
        brow = self.conn.execute(
            "SELECT files_json FROM integration_bases WHERE target = ? AND base_version = ?",
            (target, base_version),
        ).fetchone()
        if brow is None:
            raise IntegrationError(f"Unknown base {base_version!r} for target {target!r}")
        return base_version, json.loads(brow["files_json"])

    def _owner_for_path(self, target: str, file_path: str) -> str | None:
        rows = self.conn.execute(
            "SELECT path_prefix, owner FROM integration_ownership WHERE target = ? ORDER BY LENGTH(path_prefix) DESC, path_prefix ASC",
            (target,),
        ).fetchall()
        for r in rows:
            if file_path.startswith(r["path_prefix"]):
                return str(r["owner"])
        return None

    def _check_ownership_unlocked(self, target: str, patch_row: sqlite3.Row) -> str | None:
        edits = [FileEdit.from_dict(d) for d in json.loads(patch_row["edits_json"])]
        for e in edits:
            expected_owner = self._owner_for_path(target, e.path)
            if expected_owner is not None and expected_owner != patch_row["owner"]:
                return (
                    f"Patch {patch_row['patch_id']!r} by {patch_row['owner']!r} modifies "
                    f"{e.path!r} owned by {expected_owner!r}"
                )
        return None

    def _check_inputs_unlocked(self, target: str, patch_row: sqlite3.Row) -> str | None:
        req: dict[str, str] = json.loads(patch_row["input_versions_json"])
        if not req:
            return None
        current = {
            r["input_key"]: str(r["version"])
            for r in self.conn.execute(
                "SELECT input_key, version FROM integration_inputs WHERE target = ?",
                (target,),
            ).fetchall()
        }
        for key, expected in req.items():
            actual = current.get(key)
            if actual != expected:
                return f"Input {key!r} changed from {expected!r} to {actual!r}"
        return None

    def _materialize_dir(self, prefix: str, files: dict[str, str]) -> Path:
        from prkit.patches import is_safe_finding_path
        if any(not is_safe_finding_path(rel) or ":" in rel or
               any(part.endswith((" ", ".")) for part in rel.split("/")) for rel in files):
            raise IntegrationError("Unsafe candidate path")
        if len({rel.casefold() for rel in files}) != len(files):
            raise IntegrationError("Colliding candidate paths")
        root = self._isolate_root
        if root is not None:
            root.mkdir(parents=True, exist_ok=True)
            out = Path(tempfile.mkdtemp(prefix=f"{prefix}_", dir=str(root)))
        else:
            out = Path(tempfile.mkdtemp(prefix=f"{prefix}_"))
        for rel, content in files.items():
            dest = out / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(content, encoding="utf-8")
        return out

    def integrate(
        self,
        target: str,
        patch_ids: list[str],
        *,
        test_fn: Callable[[dict[str, str], Path], dict[str, Any]] | None = None,
        conflict_owner: str | None = None,
        keep_isolated_on_fail: bool = True,
        base_version: str | None = None,
    ) -> IntegrationResult:
        """Combine private patches on a fresh base copy and run integration checks."""
        if not patch_ids:
            raise ValueError("patch_ids must be non-empty")
        now = self._now()
        run_id = f"run_{uuid.uuid4().hex[:12]}"

        with immediate_tx(self.conn):
            fresh_base_ver, base_files = self.get_base(target, base_version)
            patch_rows = []
            for pid in patch_ids:
                row = self.conn.execute("SELECT * FROM integration_patches WHERE patch_id = ?", (pid,)).fetchone()
                if row is None:
                    raise IntegrationError(f"Unknown patch {pid!r}")
                if row["target"] != target:
                    raise IntegrationError(f"Patch {pid!r} belongs to target {row['target']!r}, not {target!r}")
                patch_rows.append(row)

            combo_key = sha256_hex(
                canonical_json({"target": target, "base": fresh_base_ver, "patches": sorted(patch_ids)})
            )

            # Check ownership and changed inputs upfront.
            for row in patch_rows:
                if row["base_version"] != fresh_base_ver:
                    reason = f"stale_base:{row['patch_id']}:{row['base_version']}!={fresh_base_ver}"
                    self.conn.execute(
                        "UPDATE integration_patches SET status = 'preserved_loser', updated_at = ? WHERE patch_id = ?",
                        (now, row["patch_id"]),
                    )
                    self.conn.execute(
                        """
                        INSERT INTO integration_runs (
                            run_id, target, combination_key, base_version, patch_ids_json,
                            merged_files_json, merged_hash, status, is_isolated, isolated_dir,
                            test_result_json, failure_reason, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, NULL, 'rejected', 0, NULL, '{}', ?, ?)
                        """,
                        (run_id, target, combo_key, fresh_base_ver, canonical_json(patch_ids), "{}", reason, now),
                    )
                    return IntegrationResult(
                        run_id=run_id,
                        target=target,
                        base_version=fresh_base_ver,
                        status="rejected",
                        patch_ids=list(patch_ids),
                        merged_hash=None,
                        merged_files={},
                        isolated_dir=None,
                        failure_reason=reason,
                    )

                inp_err = self._check_inputs_unlocked(target, row)
                if inp_err:
                    self.conn.execute(
                        """
                        INSERT INTO integration_runs (
                            run_id, target, combination_key, base_version, patch_ids_json,
                            merged_files_json, merged_hash, status, is_isolated, isolated_dir,
                            test_result_json, failure_reason, created_at
                        ) VALUES (?, ?, ?, ?, ?, '{}', NULL, 'rejected', 0, NULL, '{}', ?, ?)
                        """,
                        (run_id, target, combo_key, fresh_base_ver, canonical_json(patch_ids), inp_err, now),
                    )
                    return IntegrationResult(
                        run_id=run_id,
                        target=target,
                        base_version=fresh_base_ver,
                        status="rejected",
                        patch_ids=list(patch_ids),
                        merged_hash=None,
                        merged_files={},
                        isolated_dir=None,
                        failure_reason=f"changed_input:{inp_err}",
                    )

            # Pairwise conflict detection preserving both proposals for one owner.
            parsed: list[tuple[sqlite3.Row, list[FileEdit]]] = [
                (row, [FileEdit.from_dict(d) for d in json.loads(row["edits_json"])]) for row in patch_rows
            ]
            conflicts: list[dict[str, Any]] = []
            for i in range(len(parsed)):
                row_a, edits_a = parsed[i]
                for j in range(i + 1, len(parsed)):
                    row_b, edits_b = parsed[j]
                    for ea in edits_a:
                        for eb in edits_b:
                            overlap = _edits_overlap(ea, eb)
                            if overlap is None:
                                continue
                            assigned = (
                                conflict_owner
                                or self._owner_for_path(target, ea.path)
                                or min(str(row_a["owner"]), str(row_b["owner"]))
                            )
                            cid = f"conf_{uuid.uuid4().hex[:12]}"
                            self.conn.execute(
                                """
                                INSERT INTO integration_conflicts (
                                    conflict_id, target, file_path, patch_a_id, patch_b_id,
                                    assigned_owner, proposal_a_json, proposal_b_json, reason,
                                    status, created_at
                                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', ?)
                                """,
                                (
                                    cid,
                                    target,
                                    ea.path,
                                    row_a["patch_id"],
                                    row_b["patch_id"],
                                    assigned,
                                    canonical_json(ea.to_dict()),
                                    canonical_json(eb.to_dict()),
                                    overlap,
                                    now,
                                ),
                            )
                            conflicts.append(
                                {
                                    "conflict_id": cid,
                                    "file_path": ea.path,
                                    "patch_a_id": row_a["patch_id"],
                                    "patch_b_id": row_b["patch_id"],
                                    "assigned_owner": assigned,
                                    "proposal_a": ea.to_dict(),
                                    "proposal_b": eb.to_dict(),
                                    "reason": overlap,
                                }
                            )

            if conflicts:
                for row in patch_rows:
                    self.conn.execute(
                        "UPDATE integration_patches SET status = 'conflicted', updated_at = ? WHERE patch_id = ?",
                        (now, row["patch_id"]),
                    )
                self.conn.execute(
                    """
                    INSERT INTO integration_runs (
                        run_id, target, combination_key, base_version, patch_ids_json,
                        merged_files_json, merged_hash, status, is_isolated, isolated_dir,
                        test_result_json, failure_reason, created_at
                    ) VALUES (?, ?, ?, ?, ?, '{}', NULL, 'conflict', 1, NULL, '{}', ?, ?)
                    """,
                    (
                        run_id,
                        target,
                        combo_key,
                        fresh_base_ver,
                        canonical_json(patch_ids),
                        f"{len(conflicts)}_ambiguous_conflicts",
                        now,
                    ),
                )
                return IntegrationResult(
                    run_id=run_id,
                    target=target,
                    base_version=fresh_base_ver,
                    status="conflict",
                    patch_ids=list(patch_ids),
                    merged_hash=None,
                    merged_files={},
                    isolated_dir=None,
                    conflicts=conflicts,
                    failure_reason="ambiguous_conflict",
                )

            for row in patch_rows:
                own_err = self._check_ownership_unlocked(target, row)
                if own_err:
                    self.conn.execute(
                        """
                        INSERT INTO integration_runs (
                            run_id, target, combination_key, base_version, patch_ids_json,
                            merged_files_json, merged_hash, status, is_isolated, isolated_dir,
                            test_result_json, failure_reason, created_at
                        ) VALUES (?, ?, ?, ?, ?, '{}', NULL, 'rejected', 0, NULL, '{}', ?, ?)
                        """,
                        (run_id, target, combo_key, fresh_base_ver, canonical_json(patch_ids), own_err, now),
                    )
                    return IntegrationResult(
                        run_id=run_id,
                        target=target,
                        base_version=fresh_base_ver,
                        status="rejected",
                        patch_ids=list(patch_ids),
                        merged_hash=None,
                        merged_files={},
                        isolated_dir=None,
                        failure_reason=f"ownership_violation:{own_err}",
                    )

            all_edits = [e for _, edits in parsed for e in edits]
            try:
                merged_files = _apply_file_edits(base_files, all_edits)
            except IntegrationError as exc:
                reason = f"apply_failed:{exc}"
                for row in patch_rows:
                    self.conn.execute(
                        "UPDATE integration_patches SET status = 'failed_combo', updated_at = ? WHERE patch_id = ?",
                        (now, row["patch_id"]),
                    )
                self.conn.execute(
                    """
                    INSERT INTO integration_runs (
                        run_id, target, combination_key, base_version, patch_ids_json,
                        merged_files_json, merged_hash, status, is_isolated, isolated_dir,
                        test_result_json, failure_reason, created_at
                    ) VALUES (?, ?, ?, ?, ?, '{}', NULL, 'failed', 1, NULL, '{}', ?, ?)
                    """,
                    (run_id, target, combo_key, fresh_base_ver, canonical_json(patch_ids), reason, now),
                )
                return IntegrationResult(
                    run_id=run_id,
                    target=target,
                    base_version=fresh_base_ver,
                    status="failed",
                    patch_ids=list(patch_ids),
                    merged_hash=None,
                    merged_files={},
                    isolated_dir=None,
                    failure_reason=reason,
                )

            merged_hash = hash_files(merged_files)

        # Run test callback outside the DB transaction so concurrent readers/promoters aren't blocked.
        isolated_path = self._materialize_dir(f"integ_{run_id}", merged_files)
        test_result: dict[str, Any] = {"passed": True}
        passed = True
        failure_reason: str | None = None
        cleanup_dir = True
        try:
            if test_fn is not None:
                test_result = dict(test_fn(dict(merged_files), isolated_path))
                passed = bool(test_result.get("passed", False))
                if not passed:
                    failure_reason = str(test_result.get("error") or "integration_test_failed")
        except Exception as exc:
            passed = False
            failure_reason = f"{type(exc).__name__}: {exc}"
            test_result = {"passed": False, "error": failure_reason}

        status = "passed" if passed else "failed"
        is_isolated = 0 if passed else 1
        recorded_iso_dir: str | None = None
        if not passed and keep_isolated_on_fail:
            recorded_iso_dir = str(isolated_path)
            cleanup_dir = False

        if cleanup_dir:
            shutil.rmtree(isolated_path, ignore_errors=True)

        with immediate_tx(self.conn):
            self.conn.execute(
                """
                INSERT INTO integration_runs (
                    run_id, target, combination_key, base_version, patch_ids_json,
                    merged_files_json, merged_hash, status, is_isolated, isolated_dir,
                    test_result_json, failure_reason, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    target,
                    combo_key,
                    fresh_base_ver,
                    canonical_json(patch_ids),
                    canonical_json(merged_files),
                    merged_hash,
                    status,
                    is_isolated,
                    recorded_iso_dir,
                    canonical_json(test_result),
                    failure_reason,
                    now,
                ),
            )
            new_patch_status = "integrated" if passed else "failed_combo"
            for pid in patch_ids:
                self.conn.execute(
                    "UPDATE integration_patches SET status = ?, updated_at = ? WHERE patch_id = ?",
                    (new_patch_status, now, pid),
                )

        return IntegrationResult(
            run_id=run_id,
            target=target,
            base_version=fresh_base_ver,
            status=status,
            patch_ids=list(patch_ids),
            merged_hash=merged_hash,
            merged_files=merged_files,
            isolated_dir=recorded_iso_dir,
            failure_reason=failure_reason,
            test_result=test_result,
        )

    def promote(
        self,
        run_id: str,
        *,
        new_base_version: str | None = None,
        evidence: dict[str, bool] | None = None,
        required_evidence: list[str] | None = None,
        workspace_dir: str | Path | None = None,
        lock_owner: str = "integrator",
    ) -> PromotionResult:
        """Atomically promote a passed integration run, serialized per target."""
        now = self._now()
        req_ev = self._required_evidence if required_evidence is None else required_evidence
        ws_path = Path(workspace_dir) if workspace_dir is not None else None

        with immediate_tx(self.conn):
            run = self.conn.execute("SELECT * FROM integration_runs WHERE run_id = ?", (run_id,)).fetchone()
            if run is None:
                raise IntegrationError(f"Unknown integration run {run_id!r}")
            target = str(run["target"])
            patch_ids: list[str] = json.loads(run["patch_ids_json"])
            merged_files: dict[str, str] = json.loads(run["merged_files_json"])

            if run["status"] != "passed":
                for pid in patch_ids:
                    self.conn.execute(
                        "UPDATE integration_patches SET status = 'preserved_loser', updated_at = ? "
                        "WHERE patch_id = ? AND status != 'promoted'",
                        (now, pid),
                    )
                return PromotionResult(
                    promoted=False,
                    target=target,
                    run_id=run_id,
                    new_base_version=None,
                    reason=f"run_not_passed:{run['status']}",
                    preserved_patches=patch_ids,
                )

            trow = self.conn.execute(
                "SELECT * FROM integration_targets WHERE target = ?",
                (target,),
            ).fetchone()
            if trow is None:
                raise IntegrationError(f"Unknown target {target!r}")

            if trow["current_base_version"] != run["base_version"]:
                for pid in patch_ids:
                    self.conn.execute(
                        "UPDATE integration_patches SET status = 'preserved_loser', updated_at = ? WHERE patch_id = ?",
                        (now, pid),
                    )
                self.conn.execute(
                    "UPDATE integration_runs SET status = 'rejected', failure_reason = 'changed_base' WHERE run_id = ?",
                    (run_id,),
                )
                return PromotionResult(
                    promoted=False,
                    target=target,
                    run_id=run_id,
                    new_base_version=None,
                    reason="changed_base",
                    preserved_patches=patch_ids,
                )

            lock_exp = trow["lock_expires_at"]
            if trow["lock_holder"] is not None and trow["lock_holder"] != lock_owner and lock_exp is not None and now < float(lock_exp):
                return PromotionResult(
                    promoted=False,
                    target=target,
                    run_id=run_id,
                    new_base_version=None,
                    reason=f"promotion_locked:{trow['lock_holder']}",
                    preserved_patches=patch_ids,
                )

            base_files = json.loads(
                self.conn.execute(
                    "SELECT files_json FROM integration_bases WHERE target = ? AND base_version = ?",
                    (target, run["base_version"]),
                ).fetchone()["files_json"]
            )

            # Recheck ownership, changed inputs, and evidence for every patch.
            combined_evidence: dict[str, bool] = {}
            for pid in patch_ids:
                prow = self.conn.execute("SELECT * FROM integration_patches WHERE patch_id = ?", (pid,)).fetchone()
                own_err = self._check_ownership_unlocked(target, prow)
                if own_err:
                    return PromotionResult(
                        promoted=False,
                        target=target,
                        run_id=run_id,
                        new_base_version=None,
                        reason=f"ownership_violation:{own_err}",
                        preserved_patches=patch_ids,
                    )
                inp_err = self._check_inputs_unlocked(target, prow)
                if inp_err:
                    self.conn.execute(
                        "UPDATE integration_patches SET status = 'preserved_loser', updated_at = ? WHERE patch_id = ?",
                        (now, pid),
                    )
                    return PromotionResult(
                        promoted=False,
                        target=target,
                        run_id=run_id,
                        new_base_version=None,
                        reason=f"changed_input:{inp_err}",
                        preserved_patches=patch_ids,
                    )
                pev = json.loads(prow["evidence_json"])
                for k, v in pev.items():
                    combined_evidence[k] = bool(v)
            if evidence:
                for k, v in evidence.items():
                    combined_evidence[k] = bool(v)

            missing = [k for k in req_ev if not combined_evidence.get(k, False)]
            if missing:
                return PromotionResult(
                    promoted=False,
                    target=target,
                    run_id=run_id,
                    new_base_version=None,
                    reason=f"missing_evidence:{','.join(sorted(missing))}",
                    preserved_patches=patch_ids,
                )

            # Protect local human edits (both registered and on-disk workspace).
            changed_paths = [
                p for p in set(base_files) | set(merged_files) if base_files.get(p) != merged_files.get(p)
            ]
            human_rows = {
                r["file_path"]: str(r["content_hash"])
                for r in self.conn.execute(
                    "SELECT file_path, content_hash FROM integration_human_edits WHERE target = ?",
                    (target,),
                ).fetchall()
            }
            for p in changed_paths:
                if p in human_rows:
                    return PromotionResult(
                        promoted=False,
                        target=target,
                        run_id=run_id,
                        new_base_version=None,
                        reason=f"human_edit_protected:{p}",
                        preserved_patches=patch_ids,
                    )
            if ws_path is not None:
                # Promotion only advances the versioned private tree. Export is create-only.
                return PromotionResult(promoted=False, target=target, run_id=run_id,
                                       new_base_version=None, reason="human_edit_protected:use_new_directory",
                                       preserved_patches=patch_ids)

            next_ver = new_base_version or f"{run['base_version']}+{run_id[-6:]}"
            merged_hash = hash_files(merged_files)
            self.conn.execute(
                """
                INSERT INTO integration_bases (target, base_version, files_json, content_hash, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (target, next_ver, canonical_json(merged_files), merged_hash, now),
            )
            cur = self.conn.execute(
                """
                UPDATE integration_targets
                SET current_base_version = ?, lock_holder = NULL, lock_token = NULL, lock_expires_at = NULL, updated_at = ?
                WHERE target = ? AND current_base_version = ?
                """,
                (next_ver, now, target, run["base_version"]),
            )
            if cur.rowcount != 1:
                for pid in patch_ids:
                    self.conn.execute(
                        "UPDATE integration_patches SET status = 'preserved_loser', updated_at = ? WHERE patch_id = ?",
                        (now, pid),
                    )
                return PromotionResult(
                    promoted=False,
                    target=target,
                    run_id=run_id,
                    new_base_version=None,
                    reason="changed_base",
                    preserved_patches=patch_ids,
                )

            self.conn.execute(
                "UPDATE integration_runs SET status = 'promoted', promoted_at = ? WHERE run_id = ?",
                (now, run_id),
            )
            for pid in patch_ids:
                self.conn.execute(
                    "UPDATE integration_patches SET status = 'promoted', updated_at = ? WHERE patch_id = ?",
                    (now, pid),
                )

            return PromotionResult(
                promoted=True,
                target=target,
                run_id=run_id,
                new_base_version=next_ver,
                reason="promoted",
                preserved_patches=[],
            )

    def list_conflicts(self, target: str | None = None, *, include_resolved: bool = False) -> list[dict[str, Any]]:
        clauses = []
        params: list[Any] = []
        if target is not None:
            clauses.append("target = ?")
            params.append(target)
        if not include_resolved:
            clauses.append("status = 'open'")
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = self.conn.execute(
            f"SELECT * FROM integration_conflicts {where} ORDER BY created_at, conflict_id",
            params,
        ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["proposal_a"] = json.loads(d.pop("proposal_a_json"))
            d["proposal_b"] = json.loads(d.pop("proposal_b_json"))
            out.append(d)
        return out

    def resolve_conflict(self, conflict_id: str, *, resolution_patch_id: str) -> None:
        with immediate_tx(self.conn):
            cur = self.conn.execute(
                """
                UPDATE integration_conflicts
                SET status = 'resolved', resolution_patch_id = ?, resolved_at = ?
                WHERE conflict_id = ?
                """,
                (resolution_patch_id, self._now(), conflict_id),
            )
            if cur.rowcount != 1:
                raise IntegrationError(f"Unknown conflict {conflict_id!r}")

    def list_preserved_patches(self, target: str) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM integration_patches WHERE target = ? AND status IN ('preserved_loser', 'conflicted', 'failed_combo') ORDER BY created_at",
            (target,),
        ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["edits"] = json.loads(d.pop("edits_json"))
            d["input_versions"] = json.loads(d.pop("input_versions_json"))
            d["evidence"] = json.loads(d.pop("evidence_json"))
            out.append(d)
        return out

    def get_run(self, run_id: str) -> dict[str, Any]:
        row = self.conn.execute("SELECT * FROM integration_runs WHERE run_id = ?", (run_id,)).fetchone()
        if row is None:
            raise IntegrationError(f"Unknown run {run_id!r}")
        d = dict(row)
        d["patch_ids"] = json.loads(d.pop("patch_ids_json"))
        d["merged_files"] = json.loads(d.pop("merged_files_json"))
        d["test_result"] = json.loads(d.pop("test_result_json"))
        return d
