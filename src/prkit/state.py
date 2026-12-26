"""Private SQLite state store with transactional round claims, leases, budgets, and audit logs.

Key invariants:
- Initial review claims are keyed by (host, installation_id, repo_id, pr_number, 'initial').
  Head and base SHAs are stored as columns—never part of the initial uniqueness key—so
  synchronize/reopen events reuse the initial round instead of triggering duplicate billing.
- Explicit follow-ups use a caller-supplied unique request_id; duplicate delivery resumes
  the same round.
- Per-PR token and USD budgets are tracked across all roles, retries, and follow-ups.
- Findings, immutable round snapshots, and disposition audit trails are persisted locally.
"""
from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator

from prkit import SCHEMA_VERSION
from prkit.errors import BudgetExceededError, ConfigError, PendingError

DB_SCHEMA_VERSION = 3

SCHEMA_SQL = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS rounds (
    host TEXT NOT NULL,
    installation_id INTEGER NOT NULL,
    repo_id INTEGER NOT NULL,
    pr_number INTEGER NOT NULL,
    request_id TEXT NOT NULL,
    state TEXT NOT NULL,
    head_sha TEXT NOT NULL,
    base_sha TEXT NOT NULL,
    role_filter TEXT NOT NULL DEFAULT '',
    focus TEXT NOT NULL DEFAULT '',
    marker TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL DEFAULT '',
    omitted_json TEXT NOT NULL DEFAULT '[]',
    missing_files INTEGER NOT NULL DEFAULT 0,
    error_code TEXT NOT NULL DEFAULT '',
    lease_owner TEXT NOT NULL DEFAULT '',
    lease_expires_at REAL NOT NULL DEFAULT 0,
    started_at REAL NOT NULL,
    finished_at REAL,
    PRIMARY KEY (host, installation_id, repo_id, pr_number, request_id)
);

CREATE TABLE IF NOT EXISTS role_runs (
    host TEXT NOT NULL,
    installation_id INTEGER NOT NULL,
    repo_id INTEGER NOT NULL,
    pr_number INTEGER NOT NULL,
    request_id TEXT NOT NULL,
    role TEXT NOT NULL,
    state TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    route_label TEXT NOT NULL DEFAULT '',
    provider TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    generation_id TEXT NOT NULL DEFAULT '',
    prompt_tokens INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0,
    cost_usd REAL,
    diagnosis TEXT NOT NULL DEFAULT '',
    error_category TEXT NOT NULL DEFAULT '',
    cache_stamp TEXT NOT NULL DEFAULT '',
    billing_uncertain INTEGER NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL,
    PRIMARY KEY (host, installation_id, repo_id, pr_number, request_id, role),
    FOREIGN KEY (host, installation_id, repo_id, pr_number, request_id)
        REFERENCES rounds (host, installation_id, repo_id, pr_number, request_id)
        ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS findings (
    host TEXT NOT NULL,
    installation_id INTEGER NOT NULL,
    repo_id INTEGER NOT NULL,
    pr_number INTEGER NOT NULL,
    request_id TEXT NOT NULL,
    finding_id TEXT NOT NULL,
    role TEXT NOT NULL,
    severity TEXT NOT NULL,
    path TEXT NOT NULL,
    line INTEGER NOT NULL,
    evidence TEXT NOT NULL,
    reproduction TEXT NOT NULL DEFAULT '',
    consequence TEXT NOT NULL DEFAULT '',
    proposed_fix TEXT NOT NULL DEFAULT '',
    patch_sha256 TEXT NOT NULL DEFAULT '',
    patch_files_json TEXT NOT NULL DEFAULT '[]',
    patch_outputs_json TEXT NOT NULL DEFAULT '{}',
    test_id TEXT NOT NULL DEFAULT '',
    validation_status TEXT NOT NULL DEFAULT 'unverified',
    validation_json TEXT NOT NULL DEFAULT '{}',
    decision TEXT NOT NULL DEFAULT 'pending',
    resolution TEXT NOT NULL DEFAULT 'open',
    decision_reason TEXT NOT NULL DEFAULT '',
    decision_actor TEXT NOT NULL DEFAULT '',
    decision_at REAL,
    resolution_evidence TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (host, installation_id, repo_id, pr_number, request_id, finding_id),
    FOREIGN KEY (host, installation_id, repo_id, pr_number, request_id)
        REFERENCES rounds (host, installation_id, repo_id, pr_number, request_id)
        ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at REAL NOT NULL,
    host TEXT NOT NULL,
    installation_id INTEGER NOT NULL,
    repo_id INTEGER NOT NULL,
    pr_number INTEGER NOT NULL,
    request_id TEXT NOT NULL,
    finding_id TEXT NOT NULL DEFAULT '',
    action TEXT NOT NULL,
    actor TEXT NOT NULL,
    detail_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS poller_cursors (
    host TEXT NOT NULL,
    installation_id INTEGER NOT NULL,
    repo_id INTEGER NOT NULL,
    etag TEXT NOT NULL DEFAULT '',
    last_polled_at REAL NOT NULL DEFAULT 0,
    last_pr_updated_at TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (host, installation_id, repo_id)
);

CREATE TABLE IF NOT EXISTS webhook_deliveries (
    delivery_id TEXT PRIMARY KEY,
    received_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS provider_cooldowns (
    route_name TEXT PRIMARY KEY,
    until_ts REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS audit_runs (
    audit_id TEXT PRIMARY KEY,
    repo_key TEXT NOT NULL,
    repo_path TEXT NOT NULL,
    commit_sha TEXT NOT NULL,
    audit_date TEXT NOT NULL,
    state TEXT NOT NULL,
    report_path TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL DEFAULT '',
    files_scanned INTEGER NOT NULL DEFAULT 0,
    files_omitted INTEGER NOT NULL DEFAULT 0,
    error_code TEXT NOT NULL DEFAULT '',
    started_at REAL NOT NULL,
    finished_at REAL
);

CREATE TABLE IF NOT EXISTS audit_agent_runs (
    audit_id TEXT NOT NULL,
    agent TEXT NOT NULL,
    state TEXT NOT NULL,
    effort TEXT NOT NULL DEFAULT '',
    route_label TEXT NOT NULL DEFAULT '',
    provider TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    files_assigned INTEGER NOT NULL DEFAULT 0,
    attempts INTEGER NOT NULL DEFAULT 0,
    prompt_tokens INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0,
    cost_usd REAL,
    diagnosis TEXT NOT NULL DEFAULT '',
    error_category TEXT NOT NULL DEFAULT '',
    updated_at REAL NOT NULL,
    PRIMARY KEY (audit_id, agent),
    FOREIGN KEY (audit_id) REFERENCES audit_runs (audit_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS audit_findings (
    audit_id TEXT NOT NULL,
    finding_id TEXT NOT NULL,
    agent TEXT NOT NULL,
    category TEXT NOT NULL DEFAULT 'quality',
    severity TEXT NOT NULL,
    path TEXT NOT NULL,
    line INTEGER NOT NULL,
    evidence TEXT NOT NULL,
    reproduction TEXT NOT NULL DEFAULT '',
    consequence TEXT NOT NULL DEFAULT '',
    proposed_fix TEXT NOT NULL DEFAULT '',
    patch_sha256 TEXT NOT NULL DEFAULT '',
    patch_files_json TEXT NOT NULL DEFAULT '[]',
    patch_outputs_json TEXT NOT NULL DEFAULT '{}',
    test_id TEXT NOT NULL DEFAULT '',
    validation_status TEXT NOT NULL DEFAULT 'unverified',
    validation_json TEXT NOT NULL DEFAULT '{}',
    decision TEXT NOT NULL DEFAULT 'pending',
    resolution TEXT NOT NULL DEFAULT 'open',
    decision_reason TEXT NOT NULL DEFAULT '',
    decision_actor TEXT NOT NULL DEFAULT '',
    decision_at REAL,
    resolution_evidence TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (audit_id, finding_id),
    FOREIGN KEY (audit_id) REFERENCES audit_runs (audit_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS audit_dispositions_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at REAL NOT NULL,
    audit_id TEXT NOT NULL,
    finding_id TEXT NOT NULL DEFAULT '',
    action TEXT NOT NULL,
    actor TEXT NOT NULL,
    detail_json TEXT NOT NULL DEFAULT '{}'
);
"""


@dataclass(frozen=True)
class RepoScope:
    host: str
    installation_id: int
    repo_id: int


class StateStore:
    """Transactional SQLite persistence for PRKit."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    @contextlib.contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA foreign_keys=ON")
            yield conn
        finally:
            conn.close()

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.executescript(SCHEMA_SQL)
            conn.execute("BEGIN IMMEDIATE")
            try:
                ver = int(conn.execute("PRAGMA user_version").fetchone()[0])
                if ver < 2:
                    # Migration v1 -> v2: add actor_type tracking to findings & audit_findings
                    for tbl in ("findings", "audit_findings"):
                        cols = {r[1] for r in conn.execute(f"PRAGMA table_info({tbl})").fetchall()}
                        if "actor_type" not in cols:
                            conn.execute(f"ALTER TABLE {tbl} ADD COLUMN actor_type TEXT NOT NULL DEFAULT ''")
                if ver < 3:
                    for tbl in ("role_runs", "audit_agent_runs"):
                        cols = {r[1] for r in conn.execute(f"PRAGMA table_info({tbl})").fetchall()}
                        if "error_detail" not in cols:
                            conn.execute(f"ALTER TABLE {tbl} ADD COLUMN error_detail TEXT NOT NULL DEFAULT ''")
                        if "cached_prompt_tokens" not in cols:
                            conn.execute(f"ALTER TABLE {tbl} ADD COLUMN cached_prompt_tokens INTEGER NOT NULL DEFAULT 0")
                        if "cache_creation_input_tokens" not in cols:
                            conn.execute(f"ALTER TABLE {tbl} ADD COLUMN cache_creation_input_tokens INTEGER NOT NULL DEFAULT 0")
                    cd_cols = {r[1] for r in conn.execute("PRAGMA table_info(provider_cooldowns)").fetchall()}
                    if "reason" not in cd_cols:
                        conn.execute("ALTER TABLE provider_cooldowns ADD COLUMN reason TEXT NOT NULL DEFAULT ''")
                    conn.execute(f"PRAGMA user_version = {DB_SCHEMA_VERSION}")
                conn.commit()
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
        if sys.platform != "win32" and self.db_path.exists():
            try:
                os.chmod(self.db_path, 0o600)
            except OSError:
                pass

    def claim_round(
        self,
        scope: RepoScope,
        *,
        pr_number: int,
        request_id: str,
        head_sha: str,
        base_sha: str,
        role_filter: str = "",
        focus: str = "",
        marker: str = "",
        lease_owner: str = "local",
        lease_ttl: float = 900.0,
        allow_resume: bool = False,
    ) -> tuple[bool, dict[str, Any]]:
        """Atomically claim a review round.

        Returns (acquired_new_or_resumed_lease, round_dict).
        If the round is already complete, returns (False, round_dict).
        If the round is actively leased by another worker, raises PendingError.
        """
        now = time.time()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    """
                    SELECT * FROM rounds
                    WHERE host=? AND installation_id=? AND repo_id=? AND pr_number=? AND request_id=?
                    """,
                    (scope.host, scope.installation_id, scope.repo_id, pr_number, request_id),
                ).fetchone()
                if row is None:
                    conn.execute(
                        """
                        INSERT INTO rounds (
                            host, installation_id, repo_id, pr_number, request_id,
                            state, head_sha, base_sha, role_filter, focus, marker,
                            lease_owner, lease_expires_at, started_at
                        ) VALUES (?, ?, ?, ?, ?, 'reviewing', ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            scope.host,
                            scope.installation_id,
                            scope.repo_id,
                            pr_number,
                            request_id,
                            head_sha,
                            base_sha,
                            role_filter,
                            focus,
                            marker,
                            lease_owner,
                            now + lease_ttl,
                            now,
                        ),
                    )
                    new_row = conn.execute(
                        """
                        SELECT * FROM rounds
                        WHERE host=? AND installation_id=? AND repo_id=? AND pr_number=? AND request_id=?
                        """,
                        (scope.host, scope.installation_id, scope.repo_id, pr_number, request_id),
                    ).fetchone()
                    conn.execute("COMMIT")
                    return True, dict(new_row)

                existing = dict(row)
                if existing["state"] == "complete":
                    conn.execute("COMMIT")
                    return False, existing

                if existing["state"] == "reviewing" and existing["lease_expires_at"] > now:
                    conn.execute("COMMIT")
                    raise PendingError(f"PR #{pr_number} round {request_id!r} is already in progress")

                if not allow_resume and existing["state"] == "incomplete":
                    conn.execute("COMMIT")
                    return False, existing

                # Recover expired lease or resume incomplete round
                conn.execute(
                    """
                    UPDATE rounds
                    SET state='reviewing', lease_owner=?, lease_expires_at=?, error_code=''
                    WHERE host=? AND installation_id=? AND repo_id=? AND pr_number=? AND request_id=?
                    """,
                    (
                        lease_owner,
                        now + lease_ttl,
                        scope.host,
                        scope.installation_id,
                        scope.repo_id,
                        pr_number,
                        request_id,
                    ),
                )
                updated = conn.execute(
                    """
                    SELECT * FROM rounds
                    WHERE host=? AND installation_id=? AND repo_id=? AND pr_number=? AND request_id=?
                    """,
                    (scope.host, scope.installation_id, scope.repo_id, pr_number, request_id),
                ).fetchone()
                conn.execute("COMMIT")
                return True, dict(updated)
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

    def update_round(
        self,
        scope: RepoScope,
        pr_number: int,
        request_id: str,
        **fields: Any,
    ) -> None:
        allowed = {
            "state",
            "summary",
            "omitted_json",
            "missing_files",
            "error_code",
            "lease_expires_at",
            "finished_at",
            "marker",
        }
        bad = set(fields) - allowed
        if bad:
            raise ConfigError(f"Invalid round fields: {sorted(bad)}")
        if not fields:
            return
        cols = ", ".join(f"{k}=?" for k in fields)
        vals = list(fields.values()) + [
            scope.host,
            scope.installation_id,
            scope.repo_id,
            pr_number,
            request_id,
        ]
        with self._connect() as conn:
            conn.execute(
                f"""
                UPDATE rounds SET {cols}
                WHERE host=? AND installation_id=? AND repo_id=? AND pr_number=? AND request_id=?
                """,
                vals,
            )

    def get_round(self, scope: RepoScope, pr_number: int, request_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT * FROM rounds
                WHERE host=? AND installation_id=? AND repo_id=? AND pr_number=? AND request_id=?
                """,
                (scope.host, scope.installation_id, scope.repo_id, pr_number, request_id),
            ).fetchone()
            return dict(row) if row else None

    def list_rounds(self, scope: RepoScope, pr_number: int) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM rounds
                WHERE host=? AND installation_id=? AND repo_id=? AND pr_number=?
                ORDER BY started_at ASC
                """,
                (scope.host, scope.installation_id, scope.repo_id, pr_number),
            ).fetchall()
            return [dict(r) for r in rows]

    def upsert_role_run(
        self,
        scope: RepoScope,
        pr_number: int,
        request_id: str,
        role: str,
        *,
        state: str,
        attempts: int = 1,
        route_label: str = "",
        provider: str = "",
        model: str = "",
        generation_id: str = "",
        prompt_tokens: int = 0,
        cached_prompt_tokens: int = 0,
        cache_creation_input_tokens: int = 0,
        error_detail: str = "",
        completion_tokens: int = 0,
        cost_usd: float | None = None,
        diagnosis: str = "",
        error_category: str = "",
        cache_stamp: str = "",
        billing_uncertain: bool = False,
    ) -> None:
        now = time.time()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO role_runs (
                    host, installation_id, repo_id, pr_number, request_id, role,
                    state, attempts, route_label, provider, model, generation_id,
                    prompt_tokens, cached_prompt_tokens, cache_creation_input_tokens, error_detail, completion_tokens, cost_usd, diagnosis,
                    error_category, cache_stamp, billing_uncertain, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(host, installation_id, repo_id, pr_number, request_id, role) DO UPDATE SET
                    state=excluded.state,
                    attempts=excluded.attempts,
                    route_label=excluded.route_label,
                    provider=excluded.provider,
                    model=excluded.model,
                    generation_id=excluded.generation_id,
                    prompt_tokens=excluded.prompt_tokens,
                    cached_prompt_tokens=excluded.cached_prompt_tokens,
                    cache_creation_input_tokens=excluded.cache_creation_input_tokens,
                    error_detail=excluded.error_detail,
                    completion_tokens=excluded.completion_tokens,
                    cost_usd=excluded.cost_usd,
                    diagnosis=excluded.diagnosis,
                    error_category=excluded.error_category,
                    cache_stamp=excluded.cache_stamp,
                    billing_uncertain=excluded.billing_uncertain,
                    updated_at=excluded.updated_at
                """,
                (
                    scope.host,
                    scope.installation_id,
                    scope.repo_id,
                    pr_number,
                    request_id,
                    role,
                    state,
                    attempts,
                    route_label,
                    provider,
                    model,
                    generation_id,
                    prompt_tokens, cached_prompt_tokens, cache_creation_input_tokens, error_detail,
                    completion_tokens,
                    cost_usd,
                    diagnosis,
                    error_category,
                    cache_stamp,
                    int(billing_uncertain),
                    now,
                ),
            )

    def list_role_runs(self, scope: RepoScope, pr_number: int, request_id: str) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM role_runs
                WHERE host=? AND installation_id=? AND repo_id=? AND pr_number=? AND request_id=?
                ORDER BY role ASC
                """,
                (scope.host, scope.installation_id, scope.repo_id, pr_number, request_id),
            ).fetchall()
            return [dict(r) for r in rows]

    def pr_usage_totals(self, scope: RepoScope, pr_number: int) -> dict[str, Any]:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT
                    COALESCE(SUM(cached_prompt_tokens), 0) AS cached_prompt_tokens,
                    COALESCE(SUM(prompt_tokens), 0) AS prompt_tokens,
                    COALESCE(SUM(completion_tokens), 0) AS completion_tokens,
                    COALESCE(SUM(COALESCE(cost_usd, 0.0)), 0.0) AS cost_usd,
                    SUM(CASE WHEN billing_uncertain = 1 THEN 1 ELSE 0 END) AS uncertain_count
                FROM role_runs
                WHERE host=? AND installation_id=? AND repo_id=? AND pr_number=?
                """,
                (scope.host, scope.installation_id, scope.repo_id, pr_number),
            ).fetchone()
            return {
                **cache_stats(dict(row)),
                "prompt_tokens": int(row["prompt_tokens"] or 0),
                "completion_tokens": int(row["completion_tokens"] or 0),
                "total_tokens": int((row["prompt_tokens"] or 0) + (row["completion_tokens"] or 0)),
                "cost_usd": float(row["cost_usd"] or 0.0),
                "uncertain_count": int(row["uncertain_count"] or 0),
            }

    def check_budget(
        self,
        scope: RepoScope,
        pr_number: int,
        *,
        max_usd: float,
        max_tokens: int,
    ) -> dict[str, Any]:
        usage = self.pr_usage_totals(scope, pr_number)
        if usage["uncertain_count"] > 0:
            raise BudgetExceededError(
                f"PR #{pr_number} has {usage['uncertain_count']} role run(s) with uncertain timeout billing; reconcile before retrying"
            )
        if max_usd == 0.0:
            raise BudgetExceededError(f"PR #{pr_number} spend budget is $0.00; refusing paid review")
        if max_usd > 0 and usage["cost_usd"] >= max_usd:
            raise BudgetExceededError(
                f"PR #{pr_number} spend (${usage['cost_usd']:.4f}) reached budget limit (${max_usd:.2f})"
            )
        if max_tokens > 0 and usage["total_tokens"] >= max_tokens:
            raise BudgetExceededError(
                f"PR #{pr_number} token usage ({usage['total_tokens']}) reached limit ({max_tokens})"
            )
        return usage

    def save_finding(
        self,
        scope: RepoScope,
        pr_number: int,
        request_id: str,
        finding: dict[str, Any],
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO findings (
                    host, installation_id, repo_id, pr_number, request_id,
                    finding_id, role, severity, path, line, evidence,
                    reproduction, consequence, proposed_fix,
                    patch_sha256, patch_files_json, patch_outputs_json,
                    test_id, validation_status, validation_json,
                    decision, resolution
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', 'open')
                ON CONFLICT(host, installation_id, repo_id, pr_number, request_id, finding_id) DO UPDATE SET
                    evidence=excluded.evidence,
                    reproduction=excluded.reproduction,
                    consequence=excluded.consequence,
                    proposed_fix=excluded.proposed_fix,
                    patch_sha256=excluded.patch_sha256,
                    patch_files_json=excluded.patch_files_json,
                    patch_outputs_json=excluded.patch_outputs_json,
                    test_id=excluded.test_id,
                    validation_status=excluded.validation_status,
                    validation_json=excluded.validation_json
                """,
                (
                    scope.host,
                    scope.installation_id,
                    scope.repo_id,
                    pr_number,
                    request_id,
                    finding["id"],
                    finding["role"],
                    finding.get("severity", "medium"),
                    finding["path"],
                    int(finding["line"]),
                    finding["evidence"],
                    finding.get("reproduction", ""),
                    finding.get("consequence", ""),
                    finding.get("proposed_fix", ""),
                    finding.get("patch_sha256", ""),
                    json.dumps(finding.get("patch_files", [])),
                    json.dumps(finding.get("patch_outputs", {})),
                    finding.get("test_id", ""),
                    finding.get("validation", "unverified"),
                    json.dumps(finding.get("validation_detail", {})),
                ),
            )

    def list_findings(
        self,
        scope: RepoScope,
        pr_number: int,
        *,
        request_id: str | None = None,
    ) -> list[dict[str, Any]]:
        query = """
            SELECT f.*, r.head_sha AS reviewed_sha
            FROM findings f
            JOIN rounds r ON
                f.host=r.host AND f.installation_id=r.installation_id
                AND f.repo_id=r.repo_id AND f.pr_number=r.pr_number
                AND f.request_id=r.request_id
            WHERE f.host=? AND f.installation_id=? AND f.repo_id=? AND f.pr_number=?
        """
        params: list[Any] = [scope.host, scope.installation_id, scope.repo_id, pr_number]
        if request_id is not None:
            query += " AND f.request_id=?"
            params.append(request_id)
        query += " ORDER BY r.started_at ASC, f.finding_id ASC"
        with self._connect() as conn:
            rows = conn.execute(query, params).fetchall()
            return [self._hydrate_finding(dict(r)) for r in rows]

    def get_finding(self, scope: RepoScope, pr_number: int, finding_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT f.*, r.head_sha AS reviewed_sha
                FROM findings f
                JOIN rounds r ON
                    f.host=r.host AND f.installation_id=r.installation_id
                    AND f.repo_id=r.repo_id AND f.pr_number=r.pr_number
                    AND f.request_id=r.request_id
                WHERE f.host=? AND f.installation_id=? AND f.repo_id=? AND f.pr_number=? AND f.finding_id=?
                """,
                (scope.host, scope.installation_id, scope.repo_id, pr_number, finding_id),
            ).fetchone()
            return self._hydrate_finding(dict(row)) if row else None

    def record_decision(
        self,
        scope: RepoScope,
        pr_number: int,
        finding_id: str,
        *,
        decision: str,
        resolution: str,
        reason: str,
        actor: str,
        evidence: str = "",
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        now = time.time()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    """
                    SELECT request_id FROM findings
                    WHERE host=? AND installation_id=? AND repo_id=? AND pr_number=? AND finding_id=?
                    """,
                    (scope.host, scope.installation_id, scope.repo_id, pr_number, finding_id),
                ).fetchone()
                if row is None:
                    raise ConfigError(f"Finding {finding_id!r} not found for PR #{pr_number}")
                req_id = row["request_id"]
                conn.execute(
                    """
                    UPDATE findings
                    SET decision=?, resolution=?, decision_reason=?, decision_actor=?,
                        decision_at=?, resolution_evidence=?
                    WHERE host=? AND installation_id=? AND repo_id=? AND pr_number=? AND finding_id=?
                    """,
                    (
                        decision,
                        resolution,
                        reason,
                        actor,
                        now,
                        evidence,
                        scope.host,
                        scope.installation_id,
                        scope.repo_id,
                        pr_number,
                        finding_id,
                    ),
                )
                conn.execute(
                    """
                    INSERT INTO audit_log (
                        created_at, host, installation_id, repo_id, pr_number,
                        request_id, finding_id, action, actor, detail_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        now,
                        scope.host,
                        scope.installation_id,
                        scope.repo_id,
                        pr_number,
                        req_id,
                        finding_id,
                        decision,
                        actor,
                        json.dumps({"reason": reason, "resolution": resolution, "evidence": evidence, **(extra or {})}),
                    ),
                )
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
        found = self.get_finding(scope, pr_number, finding_id)
        assert found is not None
        return found

    def list_audit_log(self, scope: RepoScope, pr_number: int) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM audit_log
                WHERE host=? AND installation_id=? AND repo_id=? AND pr_number=?
                ORDER BY id ASC
                """,
                (scope.host, scope.installation_id, scope.repo_id, pr_number),
            ).fetchall()
            out = []
            for r in rows:
                item = dict(r)
                item["detail"] = json.loads(item.pop("detail_json", "{}"))
                out.append(item)
            return out

    def get_cooldown(self, route_name: str) -> float:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT until_ts FROM provider_cooldowns WHERE route_name=?", (route_name,)
            ).fetchone()
            return float(row["until_ts"]) if row else 0.0

    def endpoint_warnings(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            return [dict(row) for row in conn.execute(
                "SELECT * FROM provider_cooldowns WHERE reason='endpoint_not_found' AND until_ts>?",
                (time.time(),),
            )]

    def set_cooldown(self, route_name: str, until_ts: float, reason: str = "") -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO provider_cooldowns (route_name, until_ts, reason) VALUES (?, ?, ?)
                ON CONFLICT(route_name) DO UPDATE SET until_ts=excluded.until_ts, reason=excluded.reason
                """,
                (route_name, until_ts, reason),
            )

    def get_cursor(self, scope: RepoScope) -> dict[str, Any]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM poller_cursors WHERE host=? AND installation_id=? AND repo_id=?",
                (scope.host, scope.installation_id, scope.repo_id),
            ).fetchone()
            if row:
                return dict(row)
            return {"host": scope.host, "installation_id": scope.installation_id, "repo_id": scope.repo_id, "etag": "", "last_polled_at": 0.0, "last_pr_updated_at": ""}

    def set_cursor(self, scope: RepoScope, *, etag: str = "", last_pr_updated_at: str = "") -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO poller_cursors (host, installation_id, repo_id, etag, last_polled_at, last_pr_updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(host, installation_id, repo_id) DO UPDATE SET
                    etag=excluded.etag,
                    last_polled_at=excluded.last_polled_at,
                    last_pr_updated_at=excluded.last_pr_updated_at
                """,
                (scope.host, scope.installation_id, scope.repo_id, etag, time.time(), last_pr_updated_at),
            )

    def record_webhook_delivery(self, delivery_id: str) -> bool:
        """Return True if delivery_id is new; False if it is a replay."""
        with self._connect() as conn:
            try:
                conn.execute(
                    "INSERT INTO webhook_deliveries (delivery_id, received_at) VALUES (?, ?)",
                    (delivery_id, time.time()),
                )
                return True
            except sqlite3.IntegrityError:
                return False

    def create_audit_run(
        self,
        *,
        audit_id: str,
        repo_key: str,
        repo_path: str,
        commit_sha: str,
        audit_date: str,
    ) -> dict[str, Any]:
        now = time.time()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO audit_runs (
                    audit_id, repo_key, repo_path, commit_sha, audit_date,
                    state, started_at
                ) VALUES (?, ?, ?, ?, ?, 'running', ?)
                """,
                (audit_id, repo_key, repo_path, commit_sha, audit_date, now),
            )
            row = conn.execute("SELECT * FROM audit_runs WHERE audit_id=?", (audit_id,)).fetchone()
            return dict(row)

    def update_audit_run(self, audit_id: str, **fields: Any) -> None:
        allowed = {
            "state",
            "report_path",
            "summary",
            "files_scanned",
            "files_omitted",
            "error_code",
            "finished_at",
        }
        bad = set(fields) - allowed
        if bad:
            raise ConfigError(f"Invalid audit_run fields: {sorted(bad)}")
        if not fields:
            return
        cols = ", ".join(f"{k}=?" for k in fields)
        vals = list(fields.values()) + [audit_id]
        with self._connect() as conn:
            conn.execute(f"UPDATE audit_runs SET {cols} WHERE audit_id=?", vals)

    def get_audit_run(self, audit_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM audit_runs WHERE audit_id=?", (audit_id,)).fetchone()
            return dict(row) if row else None

    def list_audit_runs(
        self,
        *,
        repo_key: str | None = None,
        repo_path: str | None = None,
        limit: int = 30,
    ) -> list[dict[str, Any]]:
        with self._connect() as conn:
            if repo_key and repo_path:
                rows = conn.execute(
                    "SELECT * FROM audit_runs WHERE repo_key=? OR repo_path=? ORDER BY started_at DESC LIMIT ?",
                    (repo_key, repo_path, limit),
                ).fetchall()
            elif repo_key:
                rows = conn.execute(
                    "SELECT * FROM audit_runs WHERE repo_key=? ORDER BY started_at DESC LIMIT ?",
                    (repo_key, limit),
                ).fetchall()
            elif repo_path:
                rows = conn.execute(
                    "SELECT * FROM audit_runs WHERE repo_path=? ORDER BY started_at DESC LIMIT ?",
                    (repo_path, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM audit_runs ORDER BY started_at DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            return [dict(r) for r in rows]

    def latest_audit_run(
        self,
        *,
        repo_key: str | None = None,
        repo_path: str | None = None,
    ) -> dict[str, Any] | None:
        runs = self.list_audit_runs(repo_key=repo_key, repo_path=repo_path, limit=1)
        return runs[0] if runs else None

    def delete_round_records(self, scope: RepoScope, pr_number: int, request_id: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "DELETE FROM rounds WHERE host=? AND installation_id=? AND repo_id=? AND pr_number=? AND request_id=?",
                (scope.host, scope.installation_id, scope.repo_id, pr_number, request_id),
            )

    def delete_audit_run(self, audit_id: str) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM audit_runs WHERE audit_id=?", (audit_id,))

    def upsert_audit_agent_run(
        self,
        audit_id: str,
        agent: str,
        *,
        state: str,
        effort: str = "",
        route_label: str = "",
        provider: str = "",
        model: str = "",
        files_assigned: int = 0,
        attempts: int = 1,
        prompt_tokens: int = 0,
        cached_prompt_tokens: int = 0,
        cache_creation_input_tokens: int = 0,
        error_detail: str = "",
        completion_tokens: int = 0,
        cost_usd: float | None = None,
        diagnosis: str = "",
        error_category: str = "",
    ) -> None:
        now = time.time()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO audit_agent_runs (
                    audit_id, agent, state, effort, route_label, provider, model,
                    files_assigned, attempts, prompt_tokens, cached_prompt_tokens, cache_creation_input_tokens, error_detail, completion_tokens,
                    cost_usd, diagnosis, error_category, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(audit_id, agent) DO UPDATE SET
                    state=excluded.state,
                    effort=excluded.effort,
                    route_label=excluded.route_label,
                    provider=excluded.provider,
                    model=excluded.model,
                    files_assigned=excluded.files_assigned,
                    attempts=excluded.attempts,
                    prompt_tokens=excluded.prompt_tokens,
                    cached_prompt_tokens=excluded.cached_prompt_tokens,
                    cache_creation_input_tokens=excluded.cache_creation_input_tokens,
                    error_detail=excluded.error_detail,
                    completion_tokens=excluded.completion_tokens,
                    cost_usd=excluded.cost_usd,
                    diagnosis=excluded.diagnosis,
                    error_category=excluded.error_category,
                    updated_at=excluded.updated_at
                """,
                (
                    audit_id,
                    agent,
                    state,
                    effort,
                    route_label,
                    provider,
                    model,
                    files_assigned,
                    attempts,
                    prompt_tokens, cached_prompt_tokens, cache_creation_input_tokens, error_detail,
                    completion_tokens,
                    cost_usd,
                    diagnosis,
                    error_category,
                    now,
                ),
            )

    def list_audit_agent_runs(self, audit_id: str) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM audit_agent_runs WHERE audit_id=? ORDER BY agent ASC",
                (audit_id,),
            ).fetchall()
            return [dict(r) for r in rows]

    def audit_usage_totals(self, audit_id: str) -> dict[str, Any]:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT
                    COALESCE(SUM(cached_prompt_tokens), 0) AS cached_prompt_tokens,
                    COALESCE(SUM(prompt_tokens), 0) AS prompt_tokens,
                    COALESCE(SUM(completion_tokens), 0) AS completion_tokens,
                    COALESCE(SUM(COALESCE(cost_usd, 0.0)), 0.0) AS cost_usd
                FROM audit_agent_runs
                WHERE audit_id=?
                """,
                (audit_id,),
            ).fetchone()
            return {
                **cache_stats(dict(row)),
                "prompt_tokens": int(row["prompt_tokens"] or 0),
                "completion_tokens": int(row["completion_tokens"] or 0),
                "total_tokens": int((row["prompt_tokens"] or 0) + (row["completion_tokens"] or 0)),
                "cost_usd": float(row["cost_usd"] or 0.0),
            }

    def save_audit_finding(self, audit_id: str, finding: dict[str, Any]) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO audit_findings (
                    audit_id, finding_id, agent, category, severity, path, line,
                    evidence, reproduction, consequence, proposed_fix,
                    patch_sha256, patch_files_json, patch_outputs_json,
                    test_id, validation_status, validation_json,
                    decision, resolution
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', 'open')
                ON CONFLICT(audit_id, finding_id) DO UPDATE SET
                    category=excluded.category,
                    severity=excluded.severity,
                    evidence=excluded.evidence,
                    reproduction=excluded.reproduction,
                    consequence=excluded.consequence,
                    proposed_fix=excluded.proposed_fix,
                    patch_sha256=excluded.patch_sha256,
                    patch_files_json=excluded.patch_files_json,
                    patch_outputs_json=excluded.patch_outputs_json,
                    test_id=excluded.test_id,
                    validation_status=excluded.validation_status,
                    validation_json=excluded.validation_json
                """,
                (
                    audit_id,
                    finding["id"],
                    finding["agent"],
                    finding.get("category", "quality"),
                    finding.get("severity", "medium"),
                    finding["path"],
                    int(finding["line"]),
                    finding["evidence"],
                    finding.get("reproduction", ""),
                    finding.get("consequence", ""),
                    finding.get("proposed_fix", ""),
                    finding.get("patch_sha256", ""),
                    json.dumps(finding.get("patch_files", [])),
                    json.dumps(finding.get("patch_outputs", {})),
                    finding.get("test_id", ""),
                    finding.get("validation", "unverified"),
                    json.dumps(finding.get("validation_detail", {})),
                ),
            )

    def list_audit_findings(self, audit_id: str) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT f.*, r.commit_sha AS reviewed_sha
                FROM audit_findings f
                JOIN audit_runs r ON f.audit_id = r.audit_id
                WHERE f.audit_id=?
                ORDER BY f.finding_id ASC
                """,
                (audit_id,),
            ).fetchall()
            return [self._hydrate_audit_finding(dict(r)) for r in rows]

    def get_audit_finding(self, audit_id: str, finding_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT f.*, r.commit_sha AS reviewed_sha
                FROM audit_findings f
                JOIN audit_runs r ON f.audit_id = r.audit_id
                WHERE f.audit_id=? AND f.finding_id=?
                """,
                (audit_id, finding_id),
            ).fetchone()
            return self._hydrate_audit_finding(dict(row)) if row else None

    def record_audit_decision(
        self,
        audit_id: str,
        finding_id: str,
        *,
        decision: str,
        resolution: str,
        reason: str,
        actor: str,
        evidence: str = "",
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        now = time.time()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    "SELECT finding_id FROM audit_findings WHERE audit_id=? AND finding_id=?",
                    (audit_id, finding_id),
                ).fetchone()
                if row is None:
                    raise ConfigError(f"Finding {finding_id!r} not found in audit {audit_id!r}")
                conn.execute(
                    """
                    UPDATE audit_findings
                    SET decision=?, resolution=?, decision_reason=?, decision_actor=?,
                        decision_at=?, resolution_evidence=?
                    WHERE audit_id=? AND finding_id=?
                    """,
                    (
                        decision,
                        resolution,
                        reason,
                        actor,
                        now,
                        evidence,
                        audit_id,
                        finding_id,
                    ),
                )
                conn.execute(
                    """
                    INSERT INTO audit_dispositions_log (
                        created_at, audit_id, finding_id, action, actor, detail_json
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        now,
                        audit_id,
                        finding_id,
                        decision,
                        actor,
                        json.dumps({"reason": reason, "resolution": resolution, "evidence": evidence, **(extra or {})}),
                    ),
                )
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
        found = self.get_audit_finding(audit_id, finding_id)
        assert found is not None
        return found

    @staticmethod
    def _hydrate_audit_finding(row: dict[str, Any]) -> dict[str, Any]:
        return {
            "schema": SCHEMA_VERSION,
            "audit_id": row["audit_id"],
            "id": row["finding_id"],
            "reviewed_sha": row.get("reviewed_sha", ""),
            "agent": row["agent"],
            "role": row["agent"],
            "category": row["category"],
            "severity": row["severity"],
            "path": row["path"],
            "line": row["line"],
            "evidence": row["evidence"],
            "reproduction": row["reproduction"],
            "consequence": row["consequence"],
            "proposed_fix": row["proposed_fix"],
            "patch_sha256": row["patch_sha256"],
            "patch_files": json.loads(row["patch_files_json"] or "[]"),
            "patch_outputs": json.loads(row["patch_outputs_json"] or "{}"),
            "test_id": row["test_id"],
            "validation": row["validation_status"],
            "validation_detail": json.loads(row["validation_json"] or "{}"),
            "decision": row["decision"],
            "resolution": row["resolution"],
            "decision_reason": row["decision_reason"],
            "decision_actor": row["decision_actor"],
            "decision_at": row["decision_at"],
            "resolution_evidence": row["resolution_evidence"],
        }

    @staticmethod
    def _hydrate_finding(row: dict[str, Any]) -> dict[str, Any]:
        return {
            "schema": SCHEMA_VERSION,
            "id": row["finding_id"],
            "round": row["request_id"],
            "reviewed_sha": row.get("reviewed_sha", ""),
            "role": row["role"],
            "severity": row["severity"],
            "path": row["path"],
            "line": row["line"],
            "evidence": row["evidence"],
            "reproduction": row["reproduction"],
            "consequence": row["consequence"],
            "proposed_fix": row["proposed_fix"],
            "patch_sha256": row["patch_sha256"],
            "patch_files": json.loads(row["patch_files_json"] or "[]"),
            "patch_outputs": json.loads(row["patch_outputs_json"] or "{}"),
            "test_id": row["test_id"],
            "validation": row["validation_status"],
            "validation_detail": json.loads(row["validation_json"] or "{}"),
            "decision": row["decision"],
            "resolution": row["resolution"],
            "decision_reason": row["decision_reason"],
            "decision_actor": row["decision_actor"],
            "decision_at": row["decision_at"],
            "resolution_evidence": row["resolution_evidence"],
        }

def cache_stats(row: dict[str, Any]) -> dict[str, Any]:
    cached = int(row.get("cached_prompt_tokens") or 0)
    prompt = int(row.get("prompt_tokens") or 0)
    return {"cached_prompt_tokens": cached, "cache_hit_percent": round(100 * cached / prompt, 2) if prompt else 0.0}
